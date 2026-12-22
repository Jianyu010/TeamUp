"""Exercise the installed Linux Server, deployment worker and real console pages."""

import json
import os
import platform
import re
import shutil
import socketserver
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests._env import PROCESS_START_TIMEOUT
from tests.scenarios._release_fixtures import release_entry, release_feed
from tests.scenarios._scenario_browser import account_cli, browser_page, client_console
from tests.scenarios._stack import (
    ROOT,
    Api,
    clean_env,
    create_venv,
    free_port,
    new_secret,
    pip_install,
    uv,
    wait_for,
)

BASELINE = "97.23.0"
SUCCESS = "97.23.1"
BROKEN = "97.23.2.dev1"
UPDATES_PATH = "/v1/console/server-updates"
NOTICE_PATH = "/v1/maintenance-notice"
WORKER_STATE = "worker-state"
PERSISTENT_MESSAGE = "persistent rollout marker"
CANDIDATE_MESSAGE = "candidate-only rollout marker"


def run(*args, cwd=ROOT):
    result = subprocess.run(
        args,
        cwd=cwd,
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, (result.stderr or result.stdout)[-1600:]
    return result.stdout


def build_fixture_releases(ws, commit):
    """Use production wheels and bundle CLI for all three synthetic versions."""
    source = ws.path("source")
    shutil.copytree(ROOT / "server", source / "server")
    core = Path("client/shared/core")
    shutil.copytree(ROOT / core, source / core)
    shutil.copytree(
        ROOT / "scripts",
        source / "scripts",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    requirements = ws.path("server-requirements.txt")
    dependencies = ws.path("dependencies")
    run(
        uv(),
        "export",
        "--frozen",
        "--no-dev",
        "--no-emit-workspace",
        "--package",
        "teamup-server",
        "--no-header",
        "-o",
        str(requirements),
    )
    python = Path(sys.executable).resolve()
    run(
        str(python),
        "-m",
        "pip",
        "download",
        "--only-binary=:all:",
        "-r",
        str(requirements),
        "-d",
        str(dependencies),
    )
    artifact_dir = ws.path("artifacts")
    artifact_dir.mkdir()
    architecture = platform.machine()
    wheels = {}
    for version in (BASELINE, SUCCESS, BROKEN):
        (source / "TEAMUP-VERSION").write_text(version + "\n")
        wheelhouse = ws.path(f"wheelhouse-{version}")
        shutil.copytree(dependencies, wheelhouse)
        run(
            uv(), "build", "--wheel", "--out-dir", str(wheelhouse), str(source / core),
            cwd=source,
        )
        directory = ws.path(f"wheel-{version}")
        run(
            uv(),
            "build",
            "--wheel",
            "--out-dir",
            str(directory),
            str(source / "server"),
            cwd=source,
        )
        [wheel] = directory.glob("*.whl")
        wheels[version] = wheel
        if version != BASELINE:
            run(
                sys.executable,
                "-m",
                "scripts.ops.server_update",
                "package",
                "--version",
                version,
                "--commit",
                commit,
                "--architecture",
                architecture,
                "--python",
                "3.12",
                "--server-wheel",
                str(wheel),
                "--wheelhouse",
                str(wheelhouse),
                "--output-dir",
                str(artifact_dir),
            )
    catalog = ws.path("catalog.json")
    entries = []
    for version in (SUCCESS, BROKEN):
        filename = f"teamup-server-{version}-linux-{architecture}.tar.gz"
        entries.append(
            release_entry(
                version,
                commit,
                "linux",
                architecture,
                filename,
                artifact_dir / filename,
            )
        )
    catalog.write_text(
        json.dumps(
            release_feed(stable_server=entries[:1], development_server=entries[1:])
        )
    )
    return wheels[BASELINE], ws.path(f"wheelhouse-{BASELINE}"), artifact_dir, catalog


@contextmanager
def isolated_service(
    ws, install, db, port, worker_socket, *, before_candidate_health_check
):
    """Operate real Server processes on fixed test ports through the runner's service commands."""
    supervisor_socket = ws.path("supervisor.sock")
    failure_port = free_port()
    events = []
    process = None

    class ServiceCommands(socketserver.StreamRequestHandler):
        def handle(self):
            nonlocal process
            action = self.rfile.readline(16).strip()
            if action == b"stop" and process is not None:
                process.stop()
                process = None
                events.append(("stop", None))
            elif action == b"start" and process is None:
                if ws.path(f"{WORKER_STATE}/recovery.pending").exists():
                    self.wfile.write(b"Recovery guard blocks test Server start\n")
                    return
                release = (install / "current").resolve(strict=True)
                version = run(
                    str(release / ".venv/bin/python"),
                    "-I",
                    "-c",
                    "from importlib.metadata import version; print(version('teamup-server'))",
                    cwd=ws.root,
                ).strip()
                bind_port = failure_port if version == BROKEN else port
                process = ws.spawn(
                    f"server-{version}",
                    [
                        str(release / ".venv/bin/teamup-server"),
                        "--db",
                        str(db),
                        "--port",
                        str(bind_port),
                    ],
                    {"TEAMUP_SERVER_UPDATE_SOCKET": str(worker_socket)},
                )
                if version == BROKEN:
                    origin = f"http://127.0.0.1:{bind_port}"
                    wait_for_version(origin, version, process=process, timeout=8)
                    before_candidate_health_check(origin)
                events.append(("start", version))
            else:
                self.wfile.write(b"Invalid test service transition\n")
                return
            self.wfile.write(b"ok\n")

    with socketserver.UnixStreamServer(
        str(supervisor_socket), ServiceCommands
    ) as supervisor:
        thread = threading.Thread(target=supervisor.serve_forever, daemon=True)
        thread.start()
        try:
            command = [
                sys.executable,
                str(Path(__file__).with_name("service_command.py")),
                str(supervisor_socket),
            ]
            run(*command, "start")
            yield command, events
        finally:
            supervisor.shutdown()
            thread.join(timeout=5)


def wait_for_version(origin, expected, *, process=None, timeout=45):
    with httpx.Client(base_url=origin, timeout=1, trust_env=False) as probe:

        def matches():
            try:
                response = probe.get("/v1/version")
                return (
                    response.is_success and response.json().get("version") == expected
                )
            except httpx.TransportError:
                return False

        wait_for(
            matches, process, timeout=timeout, what=f"serving Server version {expected}"
        )


def sign_in_browser(page, username, password, *, admin=False):
    login = page.locator("#loginForm" if admin else "#sign-in")
    login.get_by_label("Username", exact=True).fill(username)
    login.get_by_label("Password", exact=True).fill(password)
    login.get_by_role("button", name="Sign in", exact=True).click()


def submit_update(admin, expect, version):
    release = admin.locator("#serverUpdateTarget option").filter(
        has_text=re.compile(rf"\b{re.escape(version)}\b")
    )
    expect(release).to_have_count(1)
    admin.locator("#serverUpdateTarget").select_option(
        value=release.get_attribute("value")
    )
    admin.locator("#serverUpdateReview").click()
    with admin.expect_response(
        lambda response: (
            response.url.endswith(UPDATES_PATH) and response.request.method == "POST"
        )
    ) as submitted:
        admin.locator("#serverUpdateConfirm").click()
    response = submitted.value
    assert response.status == 202
    assert response.request.post_data_json["version"] == version
    return response.json()["job"]["job_id"]


@pytest.mark.scenario(
    "NS-32",
    "Linux Admin update delivers a pre-restart notice and restores a failing release",
)
def test_real_server_restarts_and_rolls_back(ws):
    assert sys.platform == "linux" and sys.version_info[:2] == (3, 12), (
        "requires native Linux with Python 3.12"
    )
    commit = os.environ["TEAMUP_SHA"]
    baseline, wheelhouse, artifacts, catalog = build_fixture_releases(ws, commit)
    install = ws.path("install")
    installed = install / "releases" / BASELINE
    installed.mkdir(parents=True)
    venv = installed / ".venv"
    create_venv(venv)
    pip_install(venv, [baseline], "--no-index", "--find-links", str(wheelhouse))
    (install / "current").symlink_to(installed)
    db = ws.path("installed.db")
    port = free_port()
    server = SimpleNamespace(
        db=db, bin_dir=venv / "bin", url=f"http://127.0.0.1:{port}", tls=None
    )
    operator_password, observer_password = new_secret(), new_secret()
    account_cli(server, "create", "operator", password=operator_password)
    account_cli(server, "grant-console", "operator")
    account_cli(server, "grant-server-deploy", "operator")
    account_cli(server, "create", "observer", password=observer_password)

    def write_through_candidate(origin):
        # Keep the start command open until the running candidate confirms its write.
        with closing(Api(origin, trust_env=False)) as candidate:
            candidate.send(member, room, CANDIDATE_MESSAGE)
            assert any(
                row["text"] == CANDIDATE_MESSAGE
                for row in candidate.history(member, room)
            )

    worker_socket = ws.path("update.sock")
    with isolated_service(
        ws,
        install,
        db,
        port,
        worker_socket,
        before_candidate_health_check=write_through_candidate,
    ) as (command, events):
        configuration = ws.path("worker.json")
        configuration.write_text(
            json.dumps(
                {
                    "socket": str(worker_socket),
                    "state_dir": str(ws.path(WORKER_STATE)),
                    "install_root": str(install),
                    "database": str(db),
                    "health_url": server.url + "/v1/version",
                    "python": str(Path(sys.executable).resolve()),
                    "uv": uv(),
                    "catalog": str(catalog),
                    "artifact_dir": str(artifacts),
                    "stop_command": [*command, "stop"],
                    "start_command": [*command, "start"],
                    "notice_command": [str(venv / "bin/teamup-server")],
                    "notice_lead_seconds": 15,
                    "health_timeout_seconds": 8,
                }
            )
        )
        worker = ws.spawn(
            "update-worker",
            [
                sys.executable,
                "-m",
                "scripts.ops.server_update",
                "serve",
                "--config",
                str(configuration),
            ],
        )
        wait_for(
            worker_socket.is_socket, worker, PROCESS_START_TIMEOUT, "real deployment worker"
        )

        observer_server = SimpleNamespace(
            url=server.url, tls=None, bin_dir=Path(sys.executable).parent
        )
        with (
            closing(Api(server.url, trust_env=False)) as api,
            client_console(ws, observer_server, "observer") as (_, _, local_url),
        ):
            wait_for_version(api.base, BASELINE)
            token = api.call(
                "POST",
                "/v1/auth/login",
                json={"username": "observer", "password": observer_password},
            )["access_token"]
            operator_token = api.call(
                "POST",
                "/v1/auth/login",
                json={
                    "username": "operator",
                    "password": operator_password,
                    "purpose": "console",
                },
            )["access_token"]
            member = api.enroll(token, "Nightly verifier")
            room = api.create_room(member, "Nightly disposable room")
            api.read_and_ack_board(member, room)
            api.send(member, room, PERSISTENT_MESSAGE)
            with browser_page(
                server.url,
                local_url.split("/#")[0],
                redact=(operator_password, observer_password),
            ) as (admin, expect):
                observer = admin.context.new_page()
                observer.goto(local_url)
                sign_in_browser(observer, "observer", observer_password)
                expect(observer.locator("#stage")).to_be_visible()
                admin.goto(server.url + "/console/")
                sign_in_browser(admin, "operator", operator_password, admin=True)
                admin.locator("#maintenanceViewButton").click()
                expect(admin.locator("#serverUpdateVersion")).to_contain_text(BASELINE)
                expect(admin.locator("#serverUpdateNew")).to_be_visible()

                successful_release = None
                for version, outcome, status, banner in (
                    (
                        SUCCESS,
                        "completed",
                        f"Server updated to {SUCCESS}.",
                        "Server maintenance completed",
                    ),
                    (
                        BROKEN,
                        "rolled_back",
                        f"Update to {BROKEN} failed. Server restored to {SUCCESS}.",
                        "Server update rolled back",
                    ),
                ):
                    before = list(events)
                    job_id = submit_update(admin, expect, version)
                    dialog = observer.locator("#maintenance-notice-dialog")
                    expect(dialog).to_be_visible(timeout=30_000)
                    notice = api.call("GET", NOTICE_PATH, token)["notice"]
                    assert notice["id"] == job_id and notice["outcome"] is None
                    assert events == before, (
                        "observer received the notice after the restart started"
                    )
                    observer.locator("#dismiss-maintenance-notice").click()

                    expect(admin.locator("#serverUpdateStatus")).to_contain_text(
                        status, timeout=70_000
                    )
                    expect(admin.locator("#serverUpdateVersion")).to_contain_text(
                        SUCCESS
                    )
                    expect(dialog).to_be_hidden()
                    expect(
                        observer.locator("#maintenance-notice-banner")
                    ).to_contain_text(banner, timeout=20_000)

                    def terminal_notice(job_id=job_id, outcome=outcome):
                        latest = api.call("GET", NOTICE_PATH, token)["notice"]
                        return (
                            latest
                            and latest["id"] == job_id
                            and latest["outcome"] == outcome
                        )

                    wait_for(
                        terminal_notice,
                        worker,
                        timeout=8,
                        what=f"{outcome} notice for the accepted update",
                    )
                    job = api.call(
                        "GET", UPDATES_PATH, operator_token, params={"job_id": job_id}
                    )["job"]
                    assert (
                        job["state"] == outcome and job["observed_version"] == SUCCESS
                    )
                    assert job["failure"] == (
                        "health_failed" if outcome == "rolled_back" else None
                    )
                    assert api.call("GET", "/v1/version")["version"] == SUCCESS
                    active_release = (install / "current").resolve(strict=True)
                    if outcome == "completed":
                        assert active_release != installed
                        successful_release = active_release
                    else:
                        assert active_release == successful_release
                    assert ("start", version) in events[len(before) :]
                    messages = {row["text"] for row in api.history(member, room)}
                    assert PERSISTENT_MESSAGE in messages
                    assert CANDIDATE_MESSAGE not in messages

                assert events == [
                    ("start", BASELINE),
                    ("stop", None),
                    ("start", SUCCESS),
                    ("stop", None),
                    ("start", BROKEN),
                    ("stop", None),
                    ("start", SUCCESS),
                ]
