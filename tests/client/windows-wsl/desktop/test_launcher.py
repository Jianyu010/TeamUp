import hashlib
import json
import os
import runpy
import secrets
import signal
import socket
import subprocess
import sys
from contextlib import suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urlsplit

import pytest
from teamup_client._local import LocalError, require_socket_path

from tests._env import minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

LAUNCHER = Path(__file__).resolve().parents[4] / "client/windows-wsl/desktop/launch.py"


def test_desktop_launcher_reuses_client_through_private_socketpair():
    with short_socket_dir("tu-win-") as root:
        profile = root / "client.json"
        state = root / "state"
        client_socket = root / "client.sock"
        profile.write_text(
            json.dumps(
                {
                    "server_url": "http://127.0.0.1:1",
                    "enrollment_key": secrets.token_urlsafe(32),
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
                logs = "\n".join(
                    path.read_text() for path in state.glob("*/client.log")
                )
                assert result.returncode == 0, result.stderr + logs
                return reader.recv(256).decode().strip()

        try:
            address = launch()
            assert launch() == address
            url = urlsplit(address)
            assert url.hostname == "127.0.0.1"
            assert len(url.fragment) == 43
            endpoint = next(state.glob("*/console.url"))
            assert endpoint.stat().st_mode & 0o077 == 0
            connection = HTTPConnection(url.hostname, url.port, timeout=3)
            try:
                connection.request(
                    "GET",
                    "/api/workspace",
                    headers={
                        "Authorization": f"Bearer {url.fragment}",
                    },
                )
                response = connection.getresponse()
                assert response.status == 200
                assert json.loads(response.read()) == {
                    "sessions": [],
                    "rooms": [],
                    "retired_sessions": [],
                    "directory_available": False,
                    "expected_actor_supported": True,
                    "capabilities": [
                        "archive",
                        "board",
                        "focused_rooms",
                        "retention",
                        "retirement",
                        "room_settings",
                        "server_version",
                        "tasks",
                    ],
                }
            finally:
                connection.close()
        finally:
            pidfile = next(state.glob("*/client.pid"), None)
            if pidfile is not None and client_socket.exists():
                os.kill(int(pidfile.read_text()), signal.SIGTERM)
                deadline = monotonic() + 5
                while client_socket.exists() and monotonic() < deadline:
                    sleep(0.05)


class LoginServer(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        assert urlsplit(self.path).path == "/v1/auth/capabilities"
        self.reply(200, {"admin": False})

    def do_POST(self):
        credentials = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/auth/login"
        valid = credentials == {
            "username": "alice",
            "password": "desktop test password",
        }
        data = (
            {"access_token": secrets.token_urlsafe(32), "expires_at": 1900000000}
            if valid
            else {"error": {"code": "unauthorized"}}
        )
        self.reply(200 if valid else 401, data)

    def reply(self, status, data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def test_launcher_reuses_pending_sign_in_and_activates_the_same_client(monkeypatch):
    with (
        short_socket_dir("tu-win-login-") as root,
        ThreadingHTTPServer(("127.0.0.1", 0), LoginServer) as server,
    ):
        profile = root / "client.json"
        client_socket = root / "client.sock"
        state = root / "state"
        profile.write_text(
            json.dumps(
                {
                    "server_url": f"http://127.0.0.1:{server.server_port}",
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
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()

        def launch():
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
            pidfile = next(state.glob("*/client.pid"))
            pid = pidfile.read_text()
            assert launch() == address
            assert pidfile.read_text() == pid
            endpoint = urlsplit(address)

            def request(path, credentials=None):
                connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=3)
                try:
                    connection.request(
                        "GET" if credentials is None else "POST",
                        path,
                        body=None if credentials is None else json.dumps(credentials),
                        headers={
                            "Authorization": f"Bearer {endpoint.fragment}",
                            "Origin": f"http://127.0.0.1:{endpoint.port}",
                            "Content-Type": "application/json",
                        },
                    )
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            assert request("/api/login") == (200, {"state": "sign_in_required"})
            assert request("/api/workspace") == (409, {"state": "sign_in_required"})
            original = profile.read_bytes()
            assert request(
                "/api/login", {"username": "alice", "password": "wrong"}
            ) == (401, {"state": "wrong_credentials"})
            assert profile.read_bytes() == original
            assert not client_socket.exists()

            launcher = runpy.run_path(str(LAUNCHER))
            ensure_console = launcher["ensure_console"]
            with monkeypatch.context() as failing_probe:
                failing_probe.setitem(
                    ensure_console.__globals__, "console_state", lambda _: None
                )
                with pytest.raises(
                    launcher["LaunchError"], match="still waiting for sign-in"
                ):
                    ensure_console(profile, client, state)
            assert pidfile.read_text() == pid
            assert launch() == address

            assert request(
                "/api/login", {"username": "alice", "password": "desktop test password"}
            ) == (200, {"state": "ready"})
            assert client_socket.is_socket()
            assert request("/api/workspace")[0] == 200
            assert launch() == address
            assert pidfile.read_text() == pid
        finally:
            pidfile = next(state.glob("*/client.pid"), None)
            if pidfile is not None:
                with suppress(ProcessLookupError):
                    os.kill(int(pidfile.read_text()), signal.SIGTERM)
                deadline = monotonic() + 5
                while client_socket.exists() and monotonic() < deadline:
                    sleep(0.05)
            server.shutdown()
            thread.join()


def test_launcher_returns_to_a_client_whose_repeated_sign_in_lost_its_socket(tmp_path, monkeypatch):
    launcher = runpy.run_path(str(LAUNCHER))
    ensure_console = launcher["ensure_console"]
    profile = tmp_path / "client.json"
    profile.write_text(json.dumps({"socket_path": str(tmp_path / "client.sock")}))
    profile.chmod(0o600)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    key = hashlib.sha256(os.fsencode(launcher["configured_socket"](profile))).hexdigest()[:24]
    directory = state / key
    directory.mkdir(mode=0o700)
    url = "http://127.0.0.1:49152/#" + "a" * 43
    for name, content in (
        ("console.url", url),
        ("endpoint.json", json.dumps({"config": str(profile), "socket": [1, 2], "pid": os.getpid()})),
    ):
        path = directory / name
        path.write_text(content)
        path.chmod(0o600)
    answers = iter(["sign_in_required", None])
    monkeypatch.setitem(ensure_console.__globals__, "console_state", lambda _: next(answers))
    missing = tmp_path / "missing-client"
    assert ensure_console(profile, missing, state) == url
    with pytest.raises(launcher["LaunchError"], match="runtime is missing"):
        ensure_console(profile, missing, state)


def run_launcher(profile, state):
    # Node uses a socketpair for execFile stdout on Unix.
    reader, writer = socket.socketpair()
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(LAUNCHER), "--client", str(profile.parent / "no-client"),
             "--config", str(profile), "--state-dir", str(state)],
            stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.PIPE, text=True, timeout=30,
            env=minimal_env(), check=False,
        )
        writer.close()
        # A stream delivers the output in as many pieces as it likes: read to
        # the end. The launcher has exited and this end is closed, so the end
        # comes unless a process it left behind still holds the socket.
        reader.settimeout(30)
        chunks = []
        while chunk := reader.recv(4096):
            chunks.append(chunk)
        return result, b"".join(chunks).decode()
    finally:
        reader.close()
        with suppress(OSError):
            writer.close()


def test_an_absent_profile_is_reported_as_setup_and_nothing_is_created(tmp_path):
    # First run (#571): the desktop offers to create the profile.
    profile = tmp_path / "config" / "client.json"
    state = tmp_path / "state"
    result, output = run_launcher(profile, state)
    assert result.returncode == 0, result.stderr
    assert json.loads(output) == {"state": "setup_required", "intent": "disconnected"}
    assert list(tmp_path.iterdir()) == []


def test_an_existing_profile_is_never_reported_as_setup(tmp_path):
    profile = tmp_path / "client.json"
    state = tmp_path / "state"
    for content in ("not json", json.dumps({"server_url": "http://127.0.0.1:1"})):
        profile.write_text(content)
        profile.chmod(0o600)
        result, output = run_launcher(profile, state)
        assert result.returncode == 1
        assert output == ""
        assert "unavailable or invalid" in result.stderr
    # A dangling link is something at the path too.
    link = tmp_path / "link.json"
    link.symlink_to(tmp_path / "missing.json")
    result, output = run_launcher(link, state)
    assert (result.returncode, output) == (1, "")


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
        cwd=directory, env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=directory),
    )


def test_a_path_with_an_unknown_home_is_refused_and_nothing_is_created(tmp_path):
    # #812: also when the profile is absent, before any first-run answer.
    paths = {"config": tmp_path / "client.json", "client": tmp_path / "client",
             "state-dir": tmp_path / "state", "ssh-provider": tmp_path / "ssh.py"}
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


def test_the_socket_is_reached_through_the_path_as_written(tmp_path):
    # #858: the Client serves at the short spelling of a directory whose real
    # path is too long for a socket.
    launcher = runpy.run_path(str(LAUNCHER))
    ensure_console = launcher["ensure_console"]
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
            with pytest.raises(launcher["LaunchError"], match="already running"):
                ensure_console(profile, client, state)
            # The private state keeps the name of the resolved directory.
            key = hashlib.sha256(os.fsencode(real.resolve() / "client.sock")).hexdigest()[:24]
            assert [entry.name for entry in state.iterdir()] == [key]
            # A socket that others can use is refused through this spelling too.
            written.chmod(0o666)
            with pytest.raises(launcher["LaunchError"], match="not a private Unix socket"):
                ensure_console(profile, client, state)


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
