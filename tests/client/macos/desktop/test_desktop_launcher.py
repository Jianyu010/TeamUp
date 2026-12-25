import asyncio
import base64
import hashlib
import hmac
import json
import os
import runpy
import secrets
import signal
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urlsplit

import pytest
from teamup_client._local import LocalError, require_socket_path
from teamup_client.ipc import ClientError, call

from tests._env import PROCESS_START_TIMEOUT, minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

LAUNCHER = Path(__file__).resolve().parents[4] / "client/macos/desktop/launch.py"


class LoginServer(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        assert urlsplit(self.path).path == "/v1/auth/capabilities"
        self.reply({"admin": False})

    def do_POST(self):
        credentials = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/auth/login"
        if "renewal_secret" in credentials:
            assert len(credentials.pop("renewal_secret")) == 43
        assert credentials == {"username": "alice", "password": "desktop test password"}
        token = secrets.token_urlsafe(32)
        self.reply({"access_token": token, "expires_at": 1900000000})

    def reply(self, document):
        payload = json.dumps(document).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def login_server():
    with TemporaryDirectory(prefix="tu-ssh-", dir="/tmp") as temp:
        private = Path(temp) / "private"
        private.mkdir(mode=0o700)
        socket_path = private / "ssh.sock"
        with ThreadingUnixStreamServer(str(socket_path), LoginServer) as server:
            socket_path.chmod(0o600)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                yield "http://127.0.0.1:1", socket_path
            finally:
                server.shutdown()
                thread.join()


@pytest.mark.parametrize("alternate_spelling", [False, True])
def test_desktop_launcher_attaches_to_headless_client(login_server, alternate_spelling):
    server_url, server_socket = login_server
    account = secrets.token_urlsafe(32)
    agent = secrets.token_urlsafe(32)
    digest = hmac.digest(account.encode(), b"teamup-owner-v1", "sha256")
    owner = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    client = Path(sys.executable).with_name("teamup-client")
    with TemporaryDirectory(prefix="tu-headless-", dir="/tmp") as temp:
        root = Path(temp).resolve()
        profile = root / "client.json"
        other = root / "other.json"
        client_socket = root / "client.sock"
        for path in (profile, other):
            path.write_text(json.dumps({
                "server_url": server_url,
                "server_socket": str(server_socket),
                "socket_path": str(client_socket),
                "account_token": account,
                "bindings": [],
                "installs": [{"binding_key": agent, "harness_instance_id": "test"}],
            }))
            path.chmod(0o600)
        headless_profile = profile.with_name("Client.json") if alternate_spelling else profile
        if not headless_profile.exists():
            pytest.skip("The test volume is case-sensitive")

        def launch(path, state):
            return subprocess.run(
                [sys.executable, "-I", str(LAUNCHER), "--client", str(client),
                 "--config", str(path), "--state-dir", str(state)],
                env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}), capture_output=True, text=True, timeout=30, check=False,
            )

        with subprocess.Popen(
            [str(client), "serve", "--config", str(headless_profile)],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        ) as headless:
            try:
                deadline = monotonic() + PROCESS_START_TIMEOUT
                while not client_socket.is_socket() and headless.poll() is None and monotonic() < deadline:
                    sleep(0.05)
                if headless.poll() is not None:
                    pytest.fail(f"Headless Client exited: {headless.stderr.read().decode()}")
                assert client_socket.is_socket(), "The headless Client did not open its socket in time"
                original = client_socket.stat()
                params = {"profile": str(profile)}
                assert asyncio.run(call(client_socket, owner, "sessions", {})) == {"sessions": []}
                with pytest.raises(ClientError) as denied:
                    asyncio.run(call(client_socket, agent, "console_open", params))
                assert denied.value.code == "unauthorized"
                with pytest.raises(ClientError, match="uses a different profile") as mismatch:
                    asyncio.run(call(client_socket, owner, "console_open", {"profile": str(other)}))
                assert mismatch.value.code == "invalid_request"
                wrong = launch(other, root / "wrong-state")
                assert wrong.returncode == 1
                assert wrong.stdout == ""

                with ThreadPoolExecutor(max_workers=2) as workers:
                    first_launch = workers.submit(launch, profile, root / "state-a")
                    second_launch = workers.submit(launch, profile, root / "state-b")
                    first, second = first_launch.result(), second_launch.result()
                assert first.returncode == second.returncode == 0, (first.stderr, second.stderr)
                assert first.stdout == second.stdout
                address, private_socket = first.stdout.strip().splitlines()
                assert Path(private_socket).is_socket()
                url = urlsplit(address)
                connection = HTTPConnection(url.hostname, url.port, timeout=3)
                try:
                    connection.request(
                        "GET", "/api/login", headers={"Authorization": f"Bearer {url.fragment}"},
                    )
                    response = connection.getresponse()
                    assert response.status == 200
                    assert json.loads(response.read()) == {"state": "ready"}
                finally:
                    connection.close()
                assert asyncio.run(call(client_socket, owner, "sessions", {})) == {"sessions": []}
                assert headless.poll() is None
                assert os.path.samestat(original, client_socket.stat())
                assert not list(root.glob("state-*/*/client.pid"))
            finally:
                headless.terminate()
                headless.wait(timeout=5)
        assert not Path(private_socket).exists()


def test_desktop_launcher_reuses_pending_and_active_session(login_server, monkeypatch):
    server_url, server_socket = login_server
    scope = hashlib.sha256(f"{server_url}\0{server_socket}".encode()).hexdigest()
    # Keep the Client's Unix socket path short on macOS.
    with TemporaryDirectory(prefix="tu-desktop-", dir="/tmp") as temp:
        root = Path(temp)
        profile = root / "client.json"
        state = root / "state"
        client_socket = root / "client.sock"
        profile.write_text(
            json.dumps(
                {
                    "server_url": server_url,
                    "server_socket": str(server_socket),
                    "socket_path": str(client_socket),
                    "bindings": [],
                }
            )
        )
        profile.chmod(0o600)
        client = Path(sys.executable).with_name("teamup-client")
        command = [
            sys.executable,
            "-I",
            str(LAUNCHER),
            "--client",
            str(client),
            "--config",
            str(profile),
            "--state-dir",
            str(state),
        ]

        def launch():
            # Node uses a socketpair for execFile stdout on Unix.
            reader, writer = socket.socketpair()
            with reader, writer:
                result = subprocess.run(
                    command,
                    env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
                    stdout=writer,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                    check=False,
                )
                assert result.returncode == 0, result.stderr
                return reader.recv(256).decode().strip()

        try:
            address = launch()
            assert not client_socket.exists()
            assert launch() == address
            url, login_socket = address.splitlines()
            assert Path(login_socket).is_socket()
            assert Path(login_socket).stat().st_mode & 0o077 == 0
            url = urlsplit(url)
            assert url.hostname == "127.0.0.1"
            assert len(url.fragment) == 43
            endpoint = next(state.glob("*/console.url"))
            assert endpoint.stat().st_mode & 0o077 == 0
            launcher = runpy.run_path(str(LAUNCHER))
            ensure_console = launcher["ensure_console"]
            with monkeypatch.context() as failing_probe:
                failing_probe.setitem(
                    ensure_console.__globals__, "console_state", lambda _address: None
                )
                with pytest.raises(launcher["LaunchError"], match="still waiting for sign-in"):
                    ensure_console(profile, client, state)
            assert endpoint.read_text().strip() == address
            assert launch() == address
            connection = HTTPConnection(url.hostname, url.port, timeout=3)
            try:
                connection.request(
                    "GET",
                    "/api/login",
                    headers={
                        "Authorization": f"Bearer {url.fragment}",
                    },
                )
                response = connection.getresponse()
                assert response.status == 200
                assert json.loads(response.read()) == {"state": "sign_in_required"}
            finally:
                connection.close()

            def private_login(credentials=None):
                host = f"127.0.0.1:{url.port}"
                method = "GET" if credentials is None else "POST"
                body = "" if credentials is None else json.dumps(credentials)
                with socket.socket(socket.AF_UNIX) as sign_in:
                    sign_in.settimeout(3)
                    sign_in.connect(login_socket)
                    sign_in.sendall((
                        f"{method} /api/login HTTP/1.1\r\nHost: {host}\r\n"
                        f"Origin: http://{host}\r\nAuthorization: Bearer {url.fragment}\r\n"
                        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                        f"Connection: close\r\n\r\n{body}"
                    ).encode())
                    with sign_in.makefile("rb") as result:
                        headers, document = result.read().split(b"\r\n\r\n", 1)
                return int(headers.split(b" ", 2)[1]), json.loads(document)

            assert private_login() == (200, {
                "state": "sign_in_required", "remember_scope": scope, "offline_supported": True,
            })
            credentials = {"username": "alice", "password": "desktop test password"}
            original = profile.read_bytes()
            assert private_login({**credentials, "remember_scope": "a" * 64}) == (
                409, {"state": "profile_unavailable"}
            )
            assert profile.read_bytes() == original
            assert not client_socket.exists()
            server_socket.chmod(0o766)
            assert private_login({**credentials, "remember_scope": scope}) == (
                503, {"state": "unavailable"}
            )
            server_socket.chmod(0o600)
            shared_parent = server_socket.parent.parent
            shared_parent.chmod(0o777)
            try:
                assert private_login({**credentials, "remember_scope": scope}) == (
                    503, {"state": "unavailable"}
                )
            finally:
                shared_parent.chmod(0o700)
            assert private_login({**credentials, "remember_scope": scope}) == (200, {
                "state": "ready", "authenticated_scope": scope
            })
            assert private_login(credentials) == (200, {"state": "ready"})
            assert client_socket.is_socket()
            assert launch() == address
        finally:
            pidfile = next(state.glob("*/client.pid"), None)
            if pidfile is not None:
                try:
                    os.kill(int(pidfile.read_text()), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = monotonic() + 5
                while client_socket.exists() and monotonic() < deadline:
                    sleep(0.05)


def test_legacy_launch_reports_server_unavailable_with_missing_ssh_forward():
    client = Path(sys.executable).with_name("teamup-client")
    with TemporaryDirectory(prefix="tu-legacy-", dir="/tmp") as temp:
        root = Path(temp).resolve()
        profile = root / "client.json"
        client_socket = root / "client.sock"
        profile.write_text(
            json.dumps(
                {
                    "server_url": "http://127.0.0.1:1",
                    "server_socket": str(root / "absent-ssh.sock"),
                    "socket_path": str(client_socket),
                    "enrollment_key": secrets.token_urlsafe(32),
                    "bindings": [],
                }
            )
        )
        profile.chmod(0o600)
        state = root / "launcher"
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(LAUNCHER),
                "--client",
                str(client),
                "--config",
                str(profile),
                "--state-dir",
                str(state),
            ],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 1
        assert not result.stdout
        assert "The TeamUp Client could not start." in result.stderr
        (log,) = state.glob("*/client.log")
        assert "TeamUp Server is unavailable" in log.read_text()
        assert not client_socket.exists()


# Runs a launcher in a process whose user has no home: no HOME, no account entry.
WITHOUT_A_HOME = """
import os, pwd, runpy, sys
def unknown(_):
    raise KeyError
pwd.getpwuid = unknown
os.environ.pop("HOME", None)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
UNKNOWN_HOMES = {"~teamup-no-such-user/": ["-I"], "~/": ["-I", "-c", WITHOUT_A_HOME]}


def launch_at(directory, paths, python=("-I",)):
    """Run the launcher in ``directory``, which is also its home."""
    # The launcher hands its answer over a pipe, so capture_output is enough.
    return subprocess.run(
        [sys.executable, *python, str(LAUNCHER),
         *(part for name, value in paths.items() for part in (f"--{name}", str(value)))],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False,
        cwd=directory, env=minimal_env(home=directory),
    )


def test_a_path_with_an_unknown_home_is_refused_and_nothing_is_created(tmp_path):
    # #812: also when the profile is absent, before any first-run answer.
    paths = {"config": tmp_path / "client.json", "client": tmp_path / "client",
             "state-dir": tmp_path / "state"}
    for prefix, python in UNKNOWN_HOMES.items():
        for name in paths:
            result = launch_at(tmp_path, {**paths, name: prefix + "x"}, python)
            assert (result.returncode, result.stdout) == (82, ""), (prefix, name, result.stderr)
            assert result.stderr == (
                "TeamUp could not find the home directory of a path. Use an absolute path.\n"
            )
            assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("prefix", ["~/", ""], ids=["home", "relative"])
def test_a_home_or_relative_path_still_names_the_same_place(tmp_path, prefix):
    # The profile and the state directory are found; only the runtime is missing.
    with short_socket_dir() as sockets:
        profile = tmp_path / "client.json"
        profile.write_text(json.dumps({"socket_path": str(sockets / "client.sock")}))
        profile.chmod(0o600)
        result = launch_at(tmp_path, {
            "config": prefix + "client.json", "client": prefix + "no-client",
            "state-dir": prefix + "state",
        })
    assert (result.returncode, result.stdout) == (83, "")
    assert "runtime is missing" in result.stderr
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["client.json", "state"]


def too_long(directory):
    """A path below ``directory`` one byte over this system's socket limit."""
    limit = 107 if sys.platform.startswith("linux") else 103
    return directory / ("s" * (limit - len(os.fsencode(directory))))


def test_the_socket_path_rule_is_the_one_of_the_client():
    launcher = runpy.run_path(str(LAUNCHER))
    path = too_long(Path("/tmp/\u00e9"))
    for size, refused in ((path, True), (Path(str(path)[:-1]), False)):
        for rule, error in ((require_socket_path, LocalError),
                            (launcher["require_socket_path"], launcher["LaunchError"])):
            if refused:
                with pytest.raises(error, match="socket path"):
                    rule(size)
            else:
                rule(size)


def test_a_socket_path_that_is_too_long_is_reported_and_starts_nothing(tmp_path):
    # #858: the exit status names the reason, the output stays private.
    client = tmp_path / "client"
    client.write_text(f"#!/bin/sh\ntouch '{tmp_path}/started'\n")
    client.chmod(0o700)
    profile = tmp_path / "client.json"
    with short_socket_dir() as sockets:
        profile.write_text(json.dumps({"socket_path": str(too_long(sockets))}))
        profile.chmod(0o600)
        result = launch_at(tmp_path, {
            "config": profile, "client": client, "state-dir": tmp_path / "state",
        })
        assert str(sockets) not in result.stderr
        # Also when a socket is there that a shorter spelling could reach.
        (sockets / ("l" * 90)).symlink_to(sockets)
        profile.write_text(json.dumps({"socket_path": str(sockets / ("l" * 90) / "c.sock")}))
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sockets / "c.sock"))
            (sockets / "c.sock").chmod(0o600)
            linked = launch_at(tmp_path, {
                "config": profile, "client": client, "state-dir": tmp_path / "state",
            })
        assert (linked.returncode, linked.stdout) == (81, ""), linked.stderr
    assert (result.returncode, result.stdout) == (81, ""), result.stderr
    assert not (tmp_path / "started").exists()


def test_the_socket_is_reached_through_the_path_as_written(tmp_path, monkeypatch):
    # #858: the Client serves at the short spelling of a directory whose real
    # path is too long for a socket.
    launcher = runpy.run_path(str(LAUNCHER))
    ensure_console = launcher["ensure_console"]
    monkeypatch.setitem(ensure_console.__globals__, "attach_console", lambda *_: "attached")
    client = tmp_path / "client"
    client.touch(mode=0o700)
    with short_socket_dir() as short:
        real = short / ("d" * 90)
        real.mkdir(mode=0o700)
        (short / "link").symlink_to(real)
        written = short / "link" / "client.sock"
        assert len(os.fsencode(real / "client.sock")) > 107
        profile = tmp_path / "client.json"
        profile.write_text(json.dumps({"socket_path": str(written)}))
        profile.chmod(0o600)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(written))
            listener.listen()
            written.chmod(0o600)
            state = tmp_path / "state"
            assert ensure_console(profile, client, state) == "attached"
            # The private state keeps the name of the resolved directory.
            key = hashlib.sha256(os.fsencode(real.resolve() / "client.sock")).hexdigest()[:24]
            assert [entry.name for entry in state.iterdir()] == [key]
            # A socket that others can use is refused through this spelling too.
            written.chmod(0o666)
            with pytest.raises(launcher["LaunchError"], match="not a private Unix socket"):
                ensure_console(profile, client, state)


def test_a_managed_profile_behind_a_link_keeps_its_private_state(tmp_path):
    # The directory check needs the resolved path: a link is not a directory.
    with short_socket_dir() as short:
        real = short / "real"
        real.mkdir(mode=0o700)
        (short / "link").symlink_to(real)
        provider = tmp_path / "ssh.py"
        provider.touch()
        profile = tmp_path / "client.json"
        profile.write_text(json.dumps({
            "socket_path": str(short / "link" / "client.sock"), "managed_ssh": {},
        }))
        profile.chmod(0o600)
        result = launch_at(tmp_path, {
            "config": profile, "client": tmp_path / "no-client",
            "state-dir": tmp_path / "state", "ssh-provider": provider,
        })
        assert (result.returncode, result.stdout) == (83, ""), result.stderr
        assert (real / "client.sock.desktop").is_dir()


def test_the_advice_for_a_socket_path_that_is_too_long_works(tmp_path):
    # #858: follows the text of client/shared/desktop/startup.cjs with a real Client.
    provider = LAUNCHER.parents[2] / "shared/desktop/ssh.py"
    managed = {"managed_ssh": {"host": "teamup.invalid", "remote_port": 8765}}
    for number, extra in enumerate(({}, managed)):
        with short_socket_dir() as short:
            profile, state = tmp_path / f"client-{number}.json", tmp_path / f"state-{number}"

            def launch(sockets, *, profile=profile, state=state, extra=extra):
                data = {"server_url": "http://127.0.0.1:1", "bindings": [],
                        "socket_path": str(sockets / "client.sock"), **extra}
                if extra:
                    data["server_socket"] = str(sockets / "server.sock")
                profile.write_text(json.dumps(data))
                profile.chmod(0o600)
                return launch_at(tmp_path, {
                    "config": profile, "client": Path(sys.executable).with_name("teamup-client"),
                    "state-dir": state, "ssh-provider": provider,
                })

            assert launch(short / ("d" * 100)).returncode == 81
            try:
                result = launch(short / "s")
                assert result.returncode == 0, result.stderr
                assert result.stdout.startswith("http://127.0.0.1:")
            finally:
                for entry in (*state.rglob("client.pid"), *short.rglob("client.pid")):
                    pid = int(entry.read_text())
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGTERM)
                        deadline = monotonic() + 15
                        while monotonic() < deadline:
                            os.kill(pid, 0)
                            sleep(0.05)


def test_a_managed_client_opens_and_ends_cleanly_when_its_forward_can_never_work():
    # #858: Settings and stored messages stay in reach; the log says why, once.
    provider = LAUNCHER.parents[2] / "shared/desktop/ssh.py"
    with short_socket_dir() as short:
        profile = short / "client.json"
        profile.write_text(json.dumps({
            "server_url": "http://127.0.0.1:1", "bindings": [], "socket_path": str(short / "client.sock"),
            "server_socket": str(short / ("d" * 100) / "server.sock"),
            "managed_ssh": {"host": "teamup.invalid", "remote_port": 8765},
        }))
        profile.chmod(0o600)
        client = Path(sys.executable).with_name("teamup-client")
        with subprocess.Popen(
            [client, "serve", "--config", profile, "--desktop-console", "--ssh-provider", provider],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=minimal_env(home=short),
        ) as process:
            try:
                assert process.stdout.readline().startswith("http://127.0.0.1:")
                sleep(3)  # More than the delay before a first retry.
            finally:
                process.terminate()
                _, log = process.communicate(timeout=20)
        assert process.returncode == 0, log
        assert log.splitlines() == [log.strip()]
        assert log.startswith("Use a shorter server_socket path")
