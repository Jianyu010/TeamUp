import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from io import BytesIO
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from scripts.ops.server_update import artifact, worker
from scripts.ops.server_update import host as host_module
from scripts.ops.server_update.host import UpdateConfig
from scripts.ops.snapshot_sqlite import snapshot_database
from tests._env import PROCESS_START_TIMEOUT, minimal_env

VERSION = "1.2.3.dev4"
PREVIOUS_VERSION = "1.2.3.dev3"
COMMIT = "a" * 40
ARCH = "arm64"
PYTHON = "3.12"
WHEEL = f"teamup_server-{VERSION}-py3-none-any.whl"


@pytest.fixture
def configuration(tmp_path):
    return _configuration(tmp_path)


def _configuration(tmp_path):
    root = tmp_path / "install"
    previous = root / "releases" / "prior"
    previous.mkdir(parents=True)
    (root / "current").symlink_to(previous)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    database = tmp_path / "live.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE records (value)")
        connection.execute("INSERT INTO records VALUES ('before')")
    settings = UpdateConfig(
        socket=state_dir / "worker.sock",
        state_dir=state_dir,
        install_root=root,
        database=database,
        health_url="http://127.0.0.1:8888/v1/version",
        python="/usr/bin/python3",
        uv="/usr/bin/uv",
        catalog=str(tmp_path / "feed.json"),
        artifact_dir=tmp_path,
        start_command=("/bin/true",),
        stop_command=("/bin/true",),
        notice_command=("/bin/true",),
    )
    wheel = _fixture_wheel(tmp_path, "teamup-server", VERSION)
    filename = artifact.package(
        VERSION, COMMIT, ARCH, PYTHON, wheel, tmp_path, tmp_path
    )
    entry = {
        "version": VERSION,
        "commit": COMMIT,
        "platform": "linux",
        "architecture": ARCH,
        "url": artifact.asset_url(VERSION, ARCH),
        "sha256": hashlib.sha256(filename.read_bytes()).hexdigest(),
        "size_bytes": filename.stat().st_size,
        "release_notes_url": f"https://github.com/Jianyu010/TeamUp/releases/tag/v{VERSION}",
    }
    feed = {
        "schema_version": 1,
        "channels": {
            "stable": {"client": [], "server": []},
            "development": {"client": [], "server": [entry]},
        },
    }
    (tmp_path / "feed.json").write_text(json.dumps(feed))
    return settings, filename, entry


def test_bundle_round_trip_rejects_digest_version_and_incompatible_python(
    configuration,
):
    settings, filename, entry = configuration
    releases = artifact.read_catalog(settings.catalog, ARCH)
    assert releases == [entry]
    staging = settings.state_dir / "stage"
    staging.mkdir()
    wheel = artifact.verify_and_unpack(entry, settings.artifact_dir, staging, PYTHON)
    assert wheel.read_bytes() == (settings.artifact_dir / WHEEL).read_bytes()
    with pytest.raises(ValueError, match="Python"):
        artifact.verify_and_unpack(entry, settings.artifact_dir, staging, "3.14")
    with pytest.raises(ValueError, match="digest"):
        artifact.verify_and_unpack(
            dict(entry, sha256="0" * 64), settings.artifact_dir, staging, PYTHON
        )
    with pytest.raises(ValueError, match="size"):
        artifact.verify_and_unpack(
            dict(entry, size_bytes=filename.stat().st_size + 1),
            settings.artifact_dir,
            staging,
            PYTHON,
        )


def test_archive_rejects_links(configuration):
    settings, filename, entry = configuration
    with tarfile.open(filename, "w:gz") as tar:
        item = tarfile.TarInfo("manifest.json")
        payload = json.dumps(
            {
                "schema_version": 1,
                "version": VERSION,
                "commit": COMMIT,
                "platform": "linux",
                "architecture": ARCH,
                "python": PYTHON,
                "server_wheel": WHEEL,
            }
        ).encode()
        item.size = len(payload)
        tar.addfile(item, BytesIO(payload))
        item = tarfile.TarInfo(f"wheelhouse/{WHEEL}")
        item.type = tarfile.SYMTYPE
        item.linkname = "/etc/passwd"
        tar.addfile(item)
    entry.update(
        sha256=hashlib.sha256(filename.read_bytes()).hexdigest(),
        size_bytes=filename.stat().st_size,
    )
    staging = settings.state_dir / "stage"
    staging.mkdir()
    with pytest.raises(ValueError, match="archive"):
        artifact.verify_and_unpack(entry, settings.artifact_dir, staging, PYTHON)
    assert not (staging / "wheelhouse" / WHEEL).exists()


def test_durable_idempotent_submission_serializes_other_jobs(configuration):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    service.host.version = lambda: PREVIOUS_VERSION
    identity = {key: entry[key] for key in ("version", "commit", "sha256")}
    request = {
        "operation": "submit",
        "job_id": str(uuid.uuid4()),
        "release": identity,
        "expected_version": PREVIOUS_VERSION,
    }
    assert service.request(dict(request, release=dict(identity, sha256="0" * 64))) == {
        "error": "unknown_target"
    }
    assert service.request(dict(request, expected_version="1.0.0")) == {
        "error": "stale_version"
    }
    barrier = threading.Barrier(8)

    def submit(index):
        barrier.wait()
        return service.request(
            request if index < 4 else dict(request, job_id=str(uuid.uuid4()))
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(submit, range(8)))
    accepted = [reply["job"]["job_id"] for reply in replies if "job" in reply]
    assert len(set(accepted)) == 1
    assert all(reply == {"error": "busy"} for reply in replies if "error" in reply)
    job_id = accepted[0]
    stored = worker.Worker(settings, architecture=ARCH)
    stored.host.version = lambda: None
    settings.artifact_dir.joinpath("feed.json").unlink()
    assert stored.request({"operation": "status"}) == stored.request(
        {"operation": "status", "job_id": job_id}
    )
    assert stored.request(dict(request, job_id=job_id))["job"]["state"] == "queued"
    assert stored.request(dict(request, job_id=job_id, expected_version="1.0.0")) == {
        "error": "job_conflict"
    }


def test_worker_uses_private_line_oriented_ipc(configuration):
    settings, _, _ = configuration
    service = worker.Worker(settings, architecture=ARCH)
    with (
        TemporaryDirectory(dir="/tmp") as short_path,
        worker.Server(Path(short_path) / "worker.sock", service) as server,
    ):
        socket_path = Path(short_path) / "worker.sock"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            assert socket_path.stat().st_mode & 0o777 == 0o600
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(socket_path))
                client.sendall(b'{"operation":"status"}\n')
                assert json.loads(client.makefile("rb").readline()) == {"job": None}
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("health_passes", [True, False])
def test_jobs_verify_live_version_or_restore_previous_release(
    configuration, monkeypatch, health_passes
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    previous = settings.install_root / "releases" / "prior"
    candidate = settings.install_root / "releases" / "candidate"
    candidate.mkdir()
    current = settings.install_root / "current"
    revision = settings.install_root / "REVISION"
    previous_release = settings.install_root / "previous-release"
    revision.write_text("previous commit\n")
    previous_release.write_text("earlier release\n")
    (candidate / "REVISION").write_text(COMMIT + "\n")
    current_version = PREVIOUS_VERSION
    events = []

    def stage(job):
        events.append("stage")
        return candidate

    def stop():
        nonlocal current_version
        assert service.jobs.load()["notice_lead_approved"] is True
        events.append("stop")
        current_version = None

    def start():
        nonlocal current_version
        events.append("start")
        if current.resolve() == previous:
            assert revision.read_text() == "previous commit\n"
            assert previous_release.read_text() == "earlier release\n"
            current_version = PREVIOUS_VERSION
        else:
            assert revision.read_text() == COMMIT + "\n"
            assert previous_release.read_text() == str(previous) + "\n"
            if health_passes:
                current_version = VERSION

    def check_version(want):
        if current_version != want:
            raise ValueError("wrong live version")

    def announce(job):
        events.append("announce")

    def finish(job, outcome):
        events.append(outcome)

    monkeypatch.setattr(service.host, "stage", stage)
    monkeypatch.setattr(service.host, "stop", stop)
    monkeypatch.setattr(service.host, "start", start)
    monkeypatch.setattr(service.host, "verify", check_version)
    monkeypatch.setattr(service.host, "version", lambda: current_version)
    monkeypatch.setattr(service.host, "announce", announce)
    monkeypatch.setattr(service.host, "finish", finish)
    monkeypatch.setattr(worker, "wait_for_notice", lambda _: None)
    job_id = str(uuid.uuid4())
    assert (
        service.request(
            {
                "operation": "submit",
                "job_id": job_id,
                "expected_version": PREVIOUS_VERSION,
                "release": {key: entry[key] for key in ("version", "sha256", "commit")},
            }
        )["job"]["state"]
        == "queued"
    )
    service.run_pending()
    status = service.request({"operation": "status", "job_id": job_id})["job"]
    assert status["state"] == ("completed" if health_passes else "rolled_back")
    assert status["observed_version"] == (
        VERSION if health_passes else PREVIOUS_VERSION
    )
    assert status["failure"] == (None if health_passes else "health_failed")
    assert events[:4] == ["stage", "announce", "stop", "start"]
    assert events[-1] == status["state"]
    assert current.resolve() == (candidate if health_passes else previous)
    assert (settings.state_dir / job_id / "quiesced.sqlite3").is_file()
    assert (
        settings.state_dir / job_id / "displaced.sqlite3"
    ).exists() is not health_passes
    snapshot_database(settings.database, settings.state_dir / "after.sqlite3")


def test_reconciles_worker_restart_after_database_is_displaced(
    configuration, monkeypatch
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    previous = service.host.current_release()
    candidate = settings.install_root / "releases" / "candidate"
    candidate.mkdir()
    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "state": "restarting",
        "phase": "recovering",
        "restore_database": True,
        "previous_release": str(previous),
        "candidate": str(candidate),
        "release": artifact.identity(entry),
        "previous_version": PREVIOUS_VERSION,
        "observed_version": None,
        "failure": "health_failed",
        "asset": entry,
    }
    job["snapshot_digest"] = service.host.take_recovery_snapshot(job)
    service.host.switch(candidate)
    with sqlite3.connect(settings.database) as connection:
        connection.execute("INSERT INTO records VALUES ('candidate')")
    displaced = settings.state_dir / job_id / "displaced.sqlite3"
    settings.database.rename(displaced)
    service.jobs.save(job)

    restarted = worker.Worker(settings, architecture=ARCH)
    restarted.host.ensure_paths(recovering_database=True)
    running = False

    def start():
        nonlocal running
        running = True

    monkeypatch.setattr(restarted.host, "stop", lambda: None)
    monkeypatch.setattr(restarted.host, "start", start)
    monkeypatch.setattr(restarted.host, "verify", lambda version: None)
    monkeypatch.setattr(
        restarted.host, "version", lambda: PREVIOUS_VERSION if running else None
    )

    restarted.run_pending()

    receipt = restarted.request({"operation": "status", "job_id": job_id})["job"]
    assert receipt["state"] == "rolled_back"
    assert receipt["failure"] == "health_failed"
    assert receipt["observed_version"] == PREVIOUS_VERSION
    assert restarted.host.current_release() == previous
    with sqlite3.connect(settings.database) as connection:
        assert connection.execute("SELECT * FROM records").fetchall() == [("before",)]
    with sqlite3.connect(displaced) as connection:
        assert connection.execute("SELECT * FROM records").fetchall() == [
            ("before",),
            ("candidate",),
        ]


def test_interrupted_stop_reconciles_even_when_previous_server_still_answers(
    configuration, monkeypatch
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    previous = service.host.current_release()
    job_id = str(uuid.uuid4())
    service.jobs.save(
        {
            "job_id": job_id,
            "state": "restarting",
            "phase": "stopping",
            "previous_release": str(previous),
            "candidate": str(settings.install_root / "releases" / "candidate"),
            "release": artifact.identity(entry),
            "previous_version": PREVIOUS_VERSION,
            "observed_version": PREVIOUS_VERSION,
            "failure": None,
            "asset": entry,
        }
    )
    events = []
    monkeypatch.setattr(service.host, "stop", lambda: events.append("stop"))
    monkeypatch.setattr(service.host, "start", lambda: events.append("start"))
    monkeypatch.setattr(service.host, "verify", lambda target: events.append(target))
    monkeypatch.setattr(service.host, "version", lambda: PREVIOUS_VERSION)

    service.run_pending()

    assert events == ["stop", "start", PREVIOUS_VERSION]
    assert service.request({"operation": "status"})["job"]["state"] == "rolled_back"


def test_malformed_loopback_http_counts_as_unhealthy(configuration):
    from dataclasses import replace

    settings, _, _ = configuration
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        def malformed():
            peer, _ = listener.accept()
            with peer:
                peer.recv(4096)
                peer.sendall(b"not an HTTP status line\r\n")

        thread = threading.Thread(target=malformed)
        thread.start()
        try:
            config = replace(settings, health_url=f"http://127.0.0.1:{port}/v1/version")
            assert worker.Worker(config, architecture=ARCH).host.version() is None
        finally:
            thread.join()


def _planned_job(service, settings, entry):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    candidate = settings.install_root / "releases" / "candidate"
    candidate.mkdir()
    return {
        "job_id": str(uuid.uuid4()),
        "state": "planned",
        "starts_at": (now - timedelta(seconds=1)).isoformat(),
        "ends_at": (now + timedelta(minutes=1)).isoformat(),
        "candidate": str(candidate),
        "previous_release": str(service.host.current_release()),
        "release": artifact.identity(entry),
        "previous_version": PREVIOUS_VERSION,
        "observed_version": PREVIOUS_VERSION,
        "failure": None,
        "asset": entry,
    }


def test_unapproved_lead_is_reconciled_after_worker_restart(configuration, monkeypatch):
    settings, _, entry = configuration
    original = worker.Worker(settings, architecture=ARCH)
    job = _planned_job(original, settings, entry)
    # The old worker persisted acknowledgment before checking the remaining lead.
    original.jobs.save(dict(job, announced=True, announcement_attempted=True))
    restarted = worker.Worker(settings, architecture=ARCH)
    calls = []
    monkeypatch.setattr(
        restarted.host,
        "announce",
        lambda job: calls.append(("announce", job["job_id"])),
    )
    monkeypatch.setattr(
        restarted.host,
        "finish",
        lambda job, outcome: calls.append((outcome, job["job_id"])),
    )
    monkeypatch.setattr(restarted.host, "version", lambda: PREVIOUS_VERSION)
    monkeypatch.setattr(
        restarted.host, "stop", lambda: pytest.fail("unsafe early stop")
    )

    restarted.run_pending()

    assert calls == [("announce", job["job_id"]), ("failed", job["job_id"])]
    assert (
        restarted.request({"operation": "status"})["job"]["failure"] == "notice_failed"
    )


def test_ambiguous_announcement_is_finished_under_the_same_job(
    configuration, monkeypatch
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    job = _planned_job(service, settings, entry)
    service.jobs.save(job)
    notices = {}

    def announce(job):
        notices[job["job_id"]] = None
        raise worker.HostFailure("notice_failed")

    def finish(job, outcome):
        notices[job["job_id"]] = outcome

    monkeypatch.setattr(service.host, "announce", announce)
    monkeypatch.setattr(service.host, "finish", finish)
    monkeypatch.setattr(
        service.host, "stop", lambda: pytest.fail("stop before acknowledgment")
    )

    service.run_pending()

    latest = service.jobs.load()
    assert latest["announcement_attempted"] is True
    assert not latest.get("notice_lead_approved", False)
    assert latest["state"] == "failed"
    assert notices == {job["job_id"]: "failed"}


def _fixture_wheel(directory, name, version, *, requires=""):
    from zipfile import ZipFile

    module = name.replace("-", "_")
    prefix = f"{module}-{version}"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{requires}"
    files = {
        f"{module}/__init__.py": f"version = {version!r}\n",
        f"{prefix}.dist-info/METADATA": metadata,
        f"{prefix}.dist-info/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = f"{prefix}.dist-info/RECORD"
    files[record] = "".join(f"{name},,\n" for name in (*files, record))
    path = directory / f"{prefix}-py3-none-any.whl"
    with ZipFile(path, "w") as wheel:
        for member, data in files.items():
            wheel.writestr(member, data)
    return path


@pytest.mark.parametrize("reference", ["resolver_env", "wheel_metadata"])
def test_candidate_only_installs_verified_wheels(configuration, monkeypatch, reference):
    import shutil
    import subprocess
    import sys
    from dataclasses import replace

    settings, old_bundle, entry = configuration
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the offline installer test")
    host = worker.Worker(
        replace(settings, uv=uv, python=sys.executable), architecture=ARCH
    ).host
    verified = old_bundle.parent / "verified"
    verified.mkdir()
    other = old_bundle.parent / "outside-bundle"
    other.mkdir()
    external = _fixture_wheel(other, "teamup-test-dependency", "9.0.0")
    override = other / "override.txt"
    override.write_text(f"teamup-test-dependency @ {external.as_uri()}\n")
    cache = other / "cache"
    cache.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setenv("UV_LINK_MODE", "hardlink")
    if reference == "resolver_env":
        monkeypatch.setenv("UV_OVERRIDE", str(override))
        requires = "teamup-test-dependency>=1"
    else:
        requires = f"teamup-test-dependency @ {external.as_uri()}"
    _fixture_wheel(verified, "teamup-test-dependency", "1.0.0")
    server = _fixture_wheel(
        verified, "teamup-server", VERSION, requires=f"Requires-Dist: {requires}\n"
    )
    old_bundle.unlink()
    runtime = f"{sys.version_info.major}.{sys.version_info.minor}"
    bundle = artifact.package(
        VERSION, COMMIT, ARCH, runtime, server, verified, old_bundle.parent
    )
    entry.update(
        sha256=hashlib.sha256(bundle.read_bytes()).hexdigest(),
        size_bytes=bundle.stat().st_size,
    )
    installed = []

    def check_environment(executable, *_args):
        dependency = subprocess.check_output(
            [
                executable.with_name("python"),
                "-I",
                "-c",
                "import teamup_test_dependency as dep; print(dep.version)",
            ],
            text=True,
        )
        installed.append(dependency.strip())

    monkeypatch.setattr(host, "_smoke", check_environment)

    host.stage({"job_id": str(uuid.uuid4()), "asset": entry})

    assert installed == ["1.0.0"]
    assert not list(cache.iterdir())


def test_recovery_guard_blocks_auto_start_after_worker_dies(configuration, monkeypatch):
    import shutil
    import subprocess
    import sys
    import time
    from dataclasses import asdict, replace

    settings, _, entry = configuration
    settings = replace(settings, stop_command=(sys.executable, "-c", "pass"))
    service = worker.Worker(settings, architecture=ARCH)
    job = _planned_job(service, settings, entry)
    job.update(state="restarting", phase="switching")
    job["snapshot_digest"] = service.host.take_recovery_snapshot(job)
    service.host.switch(Path(job["candidate"]))
    service.jobs.save(job)
    with sqlite3.connect(settings.database) as connection:
        connection.execute("INSERT INTO records VALUES ('candidate')")
    config = settings.state_dir / "test-worker.json"
    config.write_text(json.dumps(asdict(settings), default=str))
    reached = settings.state_dir / "after-restore"
    code = """
import sys
from pathlib import Path
from threading import Event
from scripts.ops.server_update.host import UpdateConfig
from scripts.ops.server_update.worker import Worker

worker = Worker(UpdateConfig.read(Path(sys.argv[1])))
def crash_point(_release):
    Path(sys.argv[2]).touch()
    Event().wait()
worker.host.switch = crash_point
worker.run_pending()
"""
    process = subprocess.Popen([sys.executable, "-c", code, config, reached])
    try:
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while (
            not reached.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.025)
        assert reached.exists(), (
            "worker did not reach restored database before pointer switch"
        )
        assert service.host.current_release() == Path(job["candidate"])
    finally:
        process.kill()
        process.wait(timeout=5)

    guard = settings.state_dir / "recovery.pending"
    auto_start = [shutil.which("test"), "!", "-e", guard]
    assert subprocess.run(auto_start, check=False).returncode == 1
    restarted = worker.Worker(settings, architecture=ARCH)

    def start():
        subprocess.run(auto_start, check=True)
        assert restarted.host.current_release() == Path(job["previous_release"])
        with sqlite3.connect(settings.database) as connection:
            assert connection.execute("SELECT * FROM records").fetchall() == [
                ("before",)
            ]

    monkeypatch.setattr(restarted.host, "start", start)
    monkeypatch.setattr(restarted.host, "verify", lambda _: None)
    restarted.run_pending()

    assert restarted.jobs.load()["state"] == "rolled_back"
    assert not guard.exists()


def test_recovery_ready_resumes_start_without_replacing_data(
    configuration, monkeypatch
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    job = _planned_job(service, settings, entry)
    job.update(
        state="restarting",
        phase="recovery_ready",
        restore_database=True,
        failure="health_failed",
    )
    service.jobs.save(job)
    service.host.arm_recovery_guard(job)
    monkeypatch.setattr(service.host, "stop", lambda: pytest.fail("repeated recovery"))
    monkeypatch.setattr(
        service.host,
        "restore_recovery_snapshot",
        lambda _: pytest.fail("repeated restoration"),
    )

    def start():
        assert not service.host.recovery_guard.exists()

    monkeypatch.setattr(service.host, "start", start)
    monkeypatch.setattr(service.host, "verify", lambda _: None)
    service.run_pending()

    assert service.jobs.load()["state"] == "rolled_back"


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_remote_http_protocol_errors_are_transport_failures(
    configuration, monkeypatch, phase
):
    from dataclasses import replace
    from http.client import BadStatusLine, IncompleteRead

    settings, _, entry = configuration

    class BrokenResponse:
        def open(self, *_args, **_kwargs):
            if phase == "headers":
                raise BadStatusLine("not HTTP")
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _length):
            raise IncompleteRead(b"truncated")

    monkeypatch.setattr(artifact, "build_opener", lambda _: BrokenResponse())
    service = worker.Worker(
        replace(settings, catalog=artifact.FEED_URL), architecture=ARCH
    )
    assert service.request({"operation": "catalog"}) == {"error": "unavailable"}
    with pytest.raises(OSError, match="release.*transport"):
        artifact.verify_and_unpack(entry, None, settings.state_dir, PYTHON)


def test_existing_job_retry_does_not_wait_for_catalog_lock(configuration, monkeypatch):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    monkeypatch.setattr(service.host, "version", lambda: PREVIOUS_VERSION)
    request = {
        "operation": "submit",
        "job_id": str(uuid.uuid4()),
        "release": artifact.identity(entry),
        "expected_version": PREVIOUS_VERSION,
    }
    accepted = service.request(request)["job"]
    stored = service.jobs.load()
    service.jobs.save(dict(stored, state="completed", observed_version=VERSION))
    remote_opened = threading.Event()
    release_remote = threading.Event()

    def slow_catalog():
        remote_opened.set()
        if not release_remote.wait(5):
            raise TimeoutError()
        return []

    monkeypatch.setattr(service, "catalog", slow_catalog)
    with ThreadPoolExecutor(max_workers=2) as pool:
        other = pool.submit(service.request, dict(request, job_id=str(uuid.uuid4())))
        assert remote_opened.wait(2)
        try:
            retry = pool.submit(service.request, request)
            result = retry.result(timeout=0.5)["job"]
            assert result["job_id"] == accepted["job_id"]
            assert result["state"] == "completed"
        finally:
            release_remote.set()
        assert other.result(timeout=2) == {"error": "unknown_target"}


@pytest.mark.parametrize("running", ["1.2.3", "1.2.4.dev1", "1.2.10"])
def test_downgrade_does_not_admit_a_deployment(configuration, monkeypatch, running):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    monkeypatch.setattr(service.host, "version", lambda: running)
    reply = service.request(
        {
            "operation": "submit",
            "job_id": str(uuid.uuid4()),
            "expected_version": running,
            "release": artifact.identity(entry),
        }
    )
    assert reply == {"error": "unknown_target"}
    assert service.jobs.load() is None


def test_staging_keeps_other_installed_releases_for_the_same_artifact(
    configuration, monkeypatch
):
    from types import SimpleNamespace

    settings, _, entry = configuration
    host = worker.Worker(settings, architecture=ARCH).host
    old_name = f"{entry['commit'][:12]}-{entry['sha256'][:12]}"
    retained = host.releases / old_name
    retained.mkdir()
    (retained / "keep").touch()

    def unpack(_entry, _mirror, staging, _runtime):
        wheelhouse = staging / "wheelhouse"
        wheelhouse.mkdir()
        wheel = wheelhouse / WHEEL
        wheel.touch()
        return wheel

    monkeypatch.setattr(artifact, "verify_and_unpack", unpack)
    monkeypatch.setattr(
        host, "_run", lambda *args, **kwargs: SimpleNamespace(stdout=PYTHON)
    )
    monkeypatch.setattr(host, "_smoke", lambda *args: None)
    first = host.stage({"job_id": str(uuid.uuid4()), "asset": entry})
    (first / "first").touch()
    second = host.stage({"job_id": str(uuid.uuid4()), "asset": entry})

    assert (retained / "keep").is_file()
    assert first != second
    assert (first / "first").is_file()


def test_preexisting_queued_downgrade_cannot_reach_staging(configuration, monkeypatch):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    job = _planned_job(service, settings, entry)
    job.update(state="queued", previous_version="1.2.3")
    service.jobs.save(job)
    monkeypatch.setattr(service.host, "version", lambda: "1.2.3")
    monkeypatch.setattr(
        service.host, "stage", lambda _: pytest.fail("downgrade staged")
    )

    service.run_pending()

    assert service.jobs.load()["failure"] == "unknown_target"


@pytest.mark.parametrize("failure", ["missing", "stale", "wrong_metadata", "duplicate"])
def test_package_requires_matching_core_when_declared(tmp_path, failure):
    server = _fixture_wheel(
        tmp_path, "teamup-server", VERSION, requires="Requires-Dist: TeamUp_Core (>=1.0)\n"
    )
    if failure == "stale":
        _fixture_wheel(tmp_path, "teamup-core", PREVIOUS_VERSION)
    if failure == "wrong_metadata":
        from zipfile import ZipFile

        path = _fixture_wheel(tmp_path, "teamup-core", VERSION)
        with ZipFile(path, "w") as core:
            core.writestr(
                f"teamup_core-{VERSION}.dist-info/METADATA",
                f"Name: teamup-core\nVersion: {PREVIOUS_VERSION}\n",
            )
    if failure == "duplicate":
        path = _fixture_wheel(tmp_path, "teamup-core", VERSION)
        path.with_name(path.name.replace("-py3-", "-1-py3-")).write_bytes(path.read_bytes())
    with pytest.raises(ValueError, match="teamup-core"):
        artifact.package(VERSION, COMMIT, ARCH, PYTHON, server, tmp_path, tmp_path)


def test_worker_rechecks_core_even_with_a_verified_digest(configuration):
    settings, filename, entry = configuration
    root = filename.parent
    filename.unlink()
    server = _fixture_wheel(root, "teamup-server", VERSION, requires="Requires-Dist: teamup-core\n")
    core = _fixture_wheel(root, "teamup-core", VERSION)
    artifact.package(VERSION, COMMIT, ARCH, PYTHON, server, root, root)
    with tarfile.open(filename, "r:gz") as archive:
        contents = [(m, archive.extractfile(m).read()) for m in archive]
    for dropped in (False, True):
        with tarfile.open(filename, "w:gz") as archive:
            for member, data in contents:
                if not dropped or member.name != f"wheelhouse/{core.name}":
                    archive.addfile(member, BytesIO(data))
        entry.update(
            sha256=hashlib.sha256(filename.read_bytes()).hexdigest(),
            size_bytes=filename.stat().st_size,
        )
        staging = settings.state_dir / f"stage-{dropped}"
        staging.mkdir()
        if dropped:
            with pytest.raises(ValueError, match="teamup-core"):
                artifact.verify_and_unpack(entry, root, staging, PYTHON)
        else:
            assert artifact.verify_and_unpack(entry, root, staging, PYTHON).name == WHEEL


def test_supported_package_module_entry_point(tmp_path):
    import subprocess
    import sys

    server = _fixture_wheel(tmp_path, "teamup-server", VERSION, requires="Requires-Dist: teamup-core\n")
    _fixture_wheel(tmp_path, "teamup-core", VERSION)
    subprocess.run(
        [
            sys.executable, "-E", "-s", "-m", "scripts.ops.server_update", "package",
            "--version", VERSION, "--commit", COMMIT, "--architecture", ARCH, "--python", PYTHON,
            "--server-wheel", str(server), "--wheelhouse", str(tmp_path),
            "--output-dir", str(tmp_path),
        ],
        cwd=Path(__file__).resolve().parents[4],
        check=True,
        timeout=PROCESS_START_TIMEOUT,
    )
    assert (tmp_path / artifact.asset_name(VERSION, ARCH)).is_file()


# A failed look is not "absent" (#844). Path.exists() and its like read ELOOP as
# "no" on every Python version, and every other error from Python 3.14.
FAILED_LOOKS = ("ELOOP", "EACCES", "EIO")


class Interrupted(BaseException):
    """The worker dies here."""


@pytest.fixture
def every_case(tmp_path, monkeypatch):
    """Run a check for every combination of values, and report each one that fails.

    Each case has its own directory, and its patches are undone after it. These
    are loops, not parameters, because the Windows policy lists every test ID.
    """

    def run(check, *, count, **values):
        ran, failures = 0, []
        for case in product(*values.values()):
            arguments = dict(zip(values, case, strict=True))
            folder = tmp_path / f"case-{ran}"
            folder.mkdir()
            try:
                check(folder, **arguments)
            except (Exception, Interrupted, pytest.fail.Exception):  # noqa: BLE001 - reported below
                name = ", ".join(f"{key}={value!r}" for key, value in arguments.items())
                failures.append((name, traceback.format_exc()))
            finally:
                monkeypatch.undo()
            ran += 1
        if failures:
            names = "; ".join(name for name, _ in failures)
            details = "\n".join(f"--- {name}\n{error}" for name, error in failures)
            pytest.fail(f"{len(failures)} of {ran} cases failed: {names}\n{details}", pytrace=False)
        assert ran == count

    return run


def test_a_guard_that_cannot_be_looked_at_is_not_taken_over(every_case, failed_look):
    def check(folder, error):
        settings, _, _ = _configuration(folder)
        host = worker.Worker(settings, architecture=ARCH).host
        host.recovery_guard.write_text("another job\n")
        failed_look(host.recovery_guard, error)
        for operation in (host.arm_recovery_guard, host.release_recovery_guard):
            with pytest.raises(OSError, match="injected"):
                operation({"job_id": "this job", "previous_release": host.current_release()})
        assert host.recovery_guard.read_text() == "another job\n"

    every_case(check, count=3, error=FAILED_LOOKS)


def test_a_database_link_that_cannot_be_looked_at_is_refused(every_case, failed_look):
    def check(folder, error):
        settings, _, _ = _configuration(folder)
        host = worker.Worker(settings, architecture=ARCH).host
        job = {"previous_release": host.current_release()}
        host.ensure_paths()
        host.check_prepared_recovery(job)
        elsewhere = settings.database.with_name("elsewhere.db")
        settings.database.rename(elsewhere)
        host.ensure_paths(recovering_database=True)
        with pytest.raises(ValueError, match="existing regular file"):
            host.ensure_paths()
        with pytest.raises(ValueError, match="unavailable"):
            host.check_prepared_recovery(job)
        settings.database.symlink_to(elsewhere)
        with pytest.raises(ValueError, match="existing regular file"):
            host.ensure_paths(recovering_database=True)
        with pytest.raises(ValueError, match="unavailable"):
            host.check_prepared_recovery(job)
        failed_look(settings.database, error, calls=("lstat",))
        for operation in (
            lambda: host.ensure_paths(recovering_database=True),
            lambda: host.check_prepared_recovery(job),
        ):
            with pytest.raises(OSError, match="injected"):
                operation()

    every_case(check, count=3, error=FAILED_LOOKS)


DATABASE_FILES = ("", "-wal", "-shm")


@pytest.fixture
def recovery(tmp_path):
    return _recovery(tmp_path)


def _recovery(folder):
    """A candidate's database with real writes in its WAL, and the job to undo it."""
    settings, _, _ = _configuration(folder)
    host = worker.Worker(settings, architecture=ARCH).host
    job = {"job_id": "job"}
    job["snapshot_digest"] = host.take_recovery_snapshot(job)
    crashed = settings.database.with_name("crashed.db")
    writer = sqlite3.connect(settings.database)
    try:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO records VALUES ('candidate')")
        writer.commit()
        # Closing would merge the WAL, so take the files as a crash leaves them.
        for suffix in DATABASE_FILES:
            Path(f"{crashed}{suffix}").write_bytes(
                Path(f"{settings.database}{suffix}").read_bytes()
            )
    finally:
        writer.close()
    for suffix in DATABASE_FILES:
        Path(f"{crashed}{suffix}").replace(f"{settings.database}{suffix}")
    displaced = settings.state_dir / "job" / "displaced.sqlite3"
    return host, job, settings.database, displaced


def _records(database):
    """The rows, read from a copy so that the files stay as they are."""
    with TemporaryDirectory(dir=database.parent) as folder:
        copy = Path(folder) / "copy.db"
        for suffix in (*DATABASE_FILES, "-journal"):
            if Path(f"{database}{suffix}").exists():
                Path(f"{copy}{suffix}").write_bytes(Path(f"{database}{suffix}").read_bytes())
        with sqlite3.connect(copy) as connection:
            rows = connection.execute("SELECT value FROM records").fetchall()
        connection.close()
    return [value for (value,) in rows]


def _files(*databases):
    return {
        path: path.read_bytes()
        for database in databases
        for path in database.parent.glob(f"{database.name}*")
    }


def _assert_restored(live, displaced):
    assert _records(live) == ["before"]
    assert not any(Path(f"{live}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))
    assert _records(displaced) == ["before", "candidate"]


def test_a_failed_look_leaves_the_live_database_together(every_case, monkeypatch, failed_look):
    def check(folder, place, suffix, error):
        host, job, live, displaced = _recovery(folder)
        before = _files(live, displaced)
        blocked = Path(f"{live if place == 'live' else displaced}{suffix}")
        if (place, suffix) == ("displaced", "-journal"):
            # Asked about only when the live one exists.
            Path(f"{live}-journal").touch()
            before = _files(live, displaced)
        failed_look(blocked, error)
        with pytest.raises(OSError, match="injected"):
            host.restore_recovery_snapshot(job)
        monkeypatch.undo()
        assert _files(live, displaced) == before
        assert _records(live) == ["before", "candidate"]
        host.restore_recovery_snapshot(job)
        _assert_restored(live, displaced)

    every_case(
        check,
        count=24,
        place=("live", "displaced"),
        suffix=("-wal", "-shm", "-journal", ""),
        error=FAILED_LOOKS,
    )


def test_a_failed_look_does_not_decide_that_the_restore_was_published(
    every_case, monkeypatch, failed_look
):
    def check(folder, blocked, error):
        host, job, live, displaced = _recovery(folder)
        prepared = displaced.with_name("restore.sqlite3")
        displaced.hardlink_to(live)
        if blocked == "prepared":
            prepared.write_bytes(b"prepared")
        monkeypatch.setattr(host, "_run", lambda *_, **__: pytest.fail("restored again"))
        before = _files(live, displaced, prepared)
        failed_look({"displaced": displaced, "prepared": prepared, "live": live}[blocked], error)
        with pytest.raises(OSError, match="injected"):
            host.restore_recovery_snapshot(job)
        assert _files(live, displaced, prepared) == before

    every_case(check, count=9, blocked=("displaced", "prepared", "live"), error=FAILED_LOOKS)


def _interrupt(monkeypatch, step, *, after):
    """Die at one of the changes that a restore makes; None counts them."""
    count = [0]

    def patched(real):
        def change(*arguments, **options):
            count[0] += 1
            if count[0] == step and not after:
                raise Interrupted
            result = real(*arguments, **options)
            if count[0] == step:
                raise Interrupted
            return result

        return change

    monkeypatch.setattr(host_module.os, "replace", patched(os.replace))
    monkeypatch.setattr(host_module.os, "link", patched(os.link))
    monkeypatch.setattr(host_module.os, "unlink", patched(os.unlink))
    monkeypatch.setattr(host_module, "fsync_directory", patched(host_module.fsync_directory))
    return count


RESTORE_STEPS = 8  # the main file, -wal, -shm, two syncs, publish, two syncs


def test_a_restore_has_the_steps_that_are_interrupted_below(recovery, monkeypatch):
    host, job, live, displaced = recovery
    count = _interrupt(monkeypatch, None, after=False)
    host.restore_recovery_snapshot(job)
    assert count == [RESTORE_STEPS]
    _assert_restored(live, displaced)


def test_a_restore_interrupted_anywhere_is_finished(every_case, monkeypatch):
    def check(folder, step, after):
        host, job, live, displaced = _recovery(folder)
        with monkeypatch.context() as patch:
            _interrupt(patch, step, after=after)
            with pytest.raises(Interrupted):
                host.restore_recovery_snapshot(job)
        host.restore_recovery_snapshot(job)
        _assert_restored(live, displaced)
        host.restore_recovery_snapshot(job)
        _assert_restored(live, displaced)

    every_case(check, count=16, step=range(1, RESTORE_STEPS + 1), after=(False, True))


def _crash(host, job, step, *, after=True):
    """Restore until the given change; a restore with fewer changes finishes."""
    with pytest.MonkeyPatch.context() as patch, suppress(Interrupted):
        _interrupt(patch, step, after=after)
        host.restore_recovery_snapshot(job)


def _assert_nothing_lost(live, displaced):
    """One set has the candidate's writes, and no sidecar is displaced alone."""
    assert any(
        path.exists() and _records(path) == ["before", "candidate"]
        for path in (live, displaced)
    )
    assert displaced.exists() or not list(displaced.parent.glob("displaced.sqlite3-*"))


def test_a_backup_after_an_interrupted_restore_does_not_stop_it(every_case):
    """The snapshot command leaves an empty WAL and a -shm behind."""

    def check(folder, step):
        host, job, live, displaced = _recovery(folder)
        _crash(host, job, step)
        _assert_nothing_lost(live, displaced)
        command = Path(host_module.__file__).parents[1] / "snapshot_sqlite.py"
        subprocess.run(
            [sys.executable, command, live, displaced.with_name("backup.sqlite3")],
            check=True, timeout=PROCESS_START_TIMEOUT, env=minimal_env(),
        )
        if 2 <= step <= 5:
            assert Path(f"{live}-wal").read_bytes() == b""
            assert Path(f"{live}-shm").exists()
        _assert_nothing_lost(live, displaced)
        host.restore_recovery_snapshot(job)
        _assert_restored(live, displaced)

    every_case(check, count=8, step=range(1, RESTORE_STEPS + 1))


def test_a_backup_after_each_of_two_crashes_does_not_stop_a_restore(every_case):
    def check(folder, first, second):
        host, job, live, displaced = _recovery(folder)
        for number, step in enumerate((first, second)):
            _crash(host, job, step)
            _assert_nothing_lost(live, displaced)
            snapshot_database(live, displaced.with_name(f"backup-{number}.sqlite3"))
            _assert_nothing_lost(live, displaced)
        host.restore_recovery_snapshot(job)
        _assert_restored(live, displaced)

    every_case(
        check,
        count=64,
        first=range(1, RESTORE_STEPS + 1),
        second=range(1, RESTORE_STEPS + 1),
    )


def _write_outside(live):
    outside = sqlite3.connect(live)
    outside.execute("PRAGMA wal_autocheckpoint = 0")
    outside.execute("INSERT INTO records VALUES ('outside')")
    outside.commit()
    assert Path(f"{live}-wal").stat().st_size
    return outside


def test_a_database_written_to_during_the_recovery_is_refused(every_case):
    """Another program uses the live database after an interrupted restore."""

    def check(folder, step):
        host, job, live, displaced = _recovery(folder)
        _crash(host, job, step)
        outside = _write_outside(live)
        try:
            before = _files(live, displaced)
            with pytest.raises(ValueError, match="changed during recovery"):
                host.restore_recovery_snapshot(job)
            assert _files(live, displaced) == before
            assert "outside" in _records(live)
        finally:
            outside.close()

    every_case(check, count=4, step=(2, 3, 4, 5))


def test_a_writer_that_closed_cleanly_does_not_change_what_is_restored(every_case):
    def check(folder, step):
        host, job, live, displaced = _recovery(folder)
        _crash(host, job, step)
        _write_outside(live).close()
        host.restore_recovery_snapshot(job)
        assert _records(live) == ["before"]
        if step == 1:  # its writes went into the set that is displaced afterwards
            assert _records(displaced) == ["before", "candidate", "outside"]

    every_case(check, count=5, step=(1, 2, 3, 4, 5))


def test_a_displaced_sidecar_is_never_overwritten(every_case):
    def check(folder, suffix):
        host, job, live, displaced = _recovery(folder)
        _crash(host, job, 5)
        kept = Path(f"{displaced}{suffix}")
        if suffix == "-journal":
            kept.write_bytes(b"displaced")
        content = kept.read_bytes()
        left = Path(f"{live}{suffix}")
        left.write_bytes(b"new content")
        before = _files(live, displaced)
        with pytest.raises(ValueError, match="changed during recovery"):
            host.restore_recovery_snapshot(job)
        assert _files(live, displaced) == before
        left.write_bytes(b"")
        host.restore_recovery_snapshot(job)
        assert kept.read_bytes() == content
        assert _files(live) == {live: live.read_bytes()}
        assert _records(live) == ["before"]

    every_case(check, count=2, suffix=("-wal", "-journal"))


def test_a_published_restore_is_cleaned_but_not_repeated(recovery, monkeypatch):
    host, job, live, displaced = recovery
    host.restore_recovery_snapshot(job)
    monkeypatch.setattr(host, "_run", lambda *_, **__: pytest.fail("restored again"))
    for suffix in ("-wal", "-shm"):
        Path(f"{live}{suffix}").touch()
    host.restore_recovery_snapshot(job)
    _assert_restored(live, displaced)
    for suffix in ("-wal", "-journal"):
        left = Path(f"{live}{suffix}")
        left.write_bytes(b"new content")
        before = _files(live, displaced)
        with pytest.raises(ValueError, match="changed during recovery"):
            host.restore_recovery_snapshot(job)
        assert _files(live, displaced) == before
        left.unlink()


def test_a_linked_database_alone_does_not_count_as_restored(recovery):
    host, job, live, displaced = recovery
    displaced.hardlink_to(live)
    host.restore_recovery_snapshot(job)
    _assert_restored(live, displaced)


def test_a_failed_link_changes_nothing(recovery, monkeypatch):
    host, job, live, displaced = recovery
    before = _files(live, displaced)

    def link(*_):
        raise PermissionError("no hard links here")

    with monkeypatch.context() as patch:
        patch.setattr(host_module.os, "link", link)
        with pytest.raises(PermissionError):
            host.restore_recovery_snapshot(job)
    assert _files(live, displaced) == before
    host.restore_recovery_snapshot(job)
    _assert_restored(live, displaced)


def test_another_main_file_in_place_of_the_live_one_is_refused(recovery):
    host, job, live, displaced = recovery
    displaced.with_name("restore.sqlite3").touch()
    displaced.write_bytes(live.read_bytes())
    for suffix in ("", "-wal", "-shm"):
        if suffix:  # the main files alone must be enough to refuse
            Path(f"{live}{suffix}").unlink()
        before = _files(live, displaced)
        with pytest.raises(ValueError, match="changed during recovery"):
            host.restore_recovery_snapshot(job)
        assert _files(live, displaced) == before


def test_release_metadata_that_cannot_be_looked_at_is_kept(every_case, failed_look):
    def check(folder, blocked, error):
        settings, _, _ = _configuration(folder)
        host = worker.Worker(settings, architecture=ARCH).host
        candidate = host.releases / "candidate"
        candidate.mkdir()
        alias = settings.install_root / "REVISION"
        saved = host.current_release() / "REVISION"
        alias.write_text("alias")
        if blocked == "saved":
            saved.write_text("saved")
        failed_look(alias if blocked == "alias" else saved, error)
        with pytest.raises(OSError, match="injected"):
            host.prepare_release_metadata(
                {"previous_release": host.current_release(), "candidate": candidate}
            )
        with pytest.raises(OSError):
            os.readlink(alias)
        assert alias.read_text() == "alias"
        if blocked == "saved":
            assert saved.read_text() == "saved"

    every_case(check, count=6, blocked=("alias", "saved"), error=FAILED_LOOKS)


def test_staging_keeps_the_current_release_after_one_failed_look(
    every_case, monkeypatch, failed_look
):
    from types import SimpleNamespace

    def check(folder, error):
        settings, _, entry = _configuration(folder)
        host = worker.Worker(settings, architecture=ARCH).host
        job = {"job_id": str(uuid.uuid4()), "asset": entry}
        release = host.releases.resolve() / f"{entry['commit'][:12]}-{job['job_id']}"
        release.mkdir()
        (release / "keep").touch()
        host.switch(release)
        monkeypatch.setattr(artifact, "verify_and_unpack", lambda *_: release / WHEEL)
        monkeypatch.setattr(host, "_run", lambda *_, **__: SimpleNamespace(stdout=PYTHON))
        monkeypatch.setattr(host, "_smoke", lambda *_: None)
        failed_look(release, error, times=1)
        with pytest.raises(OSError, match="injected"):
            host.stage(job)
        assert (release / "keep").is_file()

    every_case(check, count=3, error=FAILED_LOOKS)
