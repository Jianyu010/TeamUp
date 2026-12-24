"""The failure class on `POST /api/login` and `GET /api/destination` (#572)."""

import asyncio
import json
import secrets
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx
import pytest
from teamup_client import _console, _upstream
from teamup_client._console import ConsoleSession, serve_console
from teamup_client._console_cache import open_console_cache
from teamup_client._console_data import ConsoleReader
from teamup_client.ipc import ClientError

from tests._env import PROCESS_START_TIMEOUT, isolated_client_config, minimal_env
from tests._source import CLIENT_PYTHONPATH
from tests._tls import Authority, listener

HTTPS = {"transport": "https", "origin": "https://team.example.com:8765"}
LOCAL = {"transport": "http", "origin": "http://127.0.0.1:8765"}
SOCKET = {**LOCAL, "private_socket": True}
SSH = {"transport": "ssh", "host": "team-server", "port": 8765}
CLASSES = ("connection_failed", "certificate_untrusted", "server_unavailable")
CREDENTIALS = {"username": "alice", "password": "a password"}


async def _unreachable(method, path, token, *, query=None):
    raise ClientError("unavailable", "The Server did not answer")


def _console_with(sign_in, destination, scenario):
    async def run():
        async with serve_console(None, sign_in=sign_in, destination=destination) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                await scenario(http)

    asyncio.run(run())


async def _attempt(http):
    answer = await http.post("/api/login", json=CREDENTIALS)
    return answer.status_code, answer.json(), (await http.get("/api/destination")).json()


@pytest.mark.parametrize("destination", [HTTPS, LOCAL])
@pytest.mark.parametrize("failure", CLASSES)
def test_a_failed_sign_in_names_the_class_and_the_destination_keeps_showing_it(destination, failure):
    async def sign_in(username, password, remember_scope):
        raise _upstream.unavailable(failure)

    async def scenario(http):
        assert await _attempt(http) == (
            503, {"state": "unavailable", "failure": failure}, {"destination": destination, "failure": failure},
        )

    _console_with(sign_in, destination, scenario)


@pytest.mark.parametrize("destination", [SSH, SOCKET, None])
def test_a_profile_that_is_not_direct_never_gets_a_class(destination):
    async def sign_in(username, password, remember_scope):
        raise _upstream.unavailable("connection_failed")

    async def scenario(http):
        assert await _attempt(http) == (503, {"state": "unavailable"}, {"destination": destination})

    _console_with(sign_in, destination, scenario)


def test_a_rejection_a_local_failure_and_an_older_error_keep_their_exact_answers():
    outcome = []

    async def sign_in(username, password, remember_scope):
        raise outcome[0]

    async def scenario(http):
        # An error raised without the attribute, as an older code path would.
        outcome[:] = [ClientError("unavailable", "TeamUp Server is unavailable")]
        assert await _attempt(http) == (503, {"state": "unavailable"}, {"destination": HTTPS})
        outcome[:] = [_upstream.unavailable("certificate_untrusted")]
        assert (await _attempt(http))[2] == {"destination": HTTPS, "failure": "certificate_untrusted"}
        # Failures without a class leave the recorded class as it is.
        for local in (_upstream.NoTurn(), OSError("local storage"), _upstream.unavailable("not_a_class")):
            outcome[:] = [local]
            assert await _attempt(http) == (
                503, {"state": "unavailable"}, {"destination": HTTPS, "failure": "certificate_untrusted"},
            )
        # A TeamUp sign-in rejection is a different answer, and it shows the Server was reached.
        outcome[:] = [ClientError("unauthorized", "Server rejected the credentials")]
        assert await _attempt(http) == (401, {"state": "wrong_credentials"}, {"destination": HTTPS})
        outcome[:] = [_upstream.unavailable("connection_failed")]
        assert (await _attempt(http))[1] == {"state": "unavailable", "failure": "connection_failed"}
        outcome[:] = [ClientError("rate_limited", "Too many login attempts")]
        assert await _attempt(http) == (429, {"state": "rate_limited"}, {"destination": HTTPS})

    _console_with(sign_in, HTTPS, scenario)


def test_a_successful_sign_in_removes_the_class():
    reader = ConsoleReader(lambda: (), _unreachable)
    outcome = [_upstream.unavailable("server_unavailable")]

    async def sign_in(username, password, remember_scope):
        if outcome:
            raise outcome.pop()
        return reader, None

    async def scenario(http):
        assert (await _attempt(http))[2] == {"destination": HTTPS, "failure": "server_unavailable"}
        answer = await http.post("/api/login", json=CREDENTIALS)
        assert (answer.status_code, answer.json()) == (200, {"state": "ready"})
        assert (await http.get("/api/destination")).json() == {"destination": HTTPS}

    _console_with(sign_in, HTTPS, scenario)


def test_a_recorded_class_is_reported_for_five_minutes():
    now = [1000.0]

    async def sign_in(username, password, remember_scope):
        raise _upstream.unavailable("connection_failed")

    async def scenario():
        session = ConsoleSession(None, sign_in, None, destination=HTTPS, clock=lambda: now[0])
        assert session.destination_status() == {"destination": HTTPS}
        assert await session.login("alice", "a password") == {
            "state": "unavailable", "failure": "connection_failed",
        }
        now[0] += 299
        assert session.destination_status() == {"destination": HTTPS, "failure": "connection_failed"}
        now[0] += 1
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_a_class_belongs_to_the_server_it_was_about_and_not_to_an_edited_profile():
    # With no Workspace the form names the profile as it is now (#573). A failure
    # at the old address must not be shown as a failure of the new one (#572).
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]
    edit_during_attempt = []

    async def sign_in(username, password, remember_scope):
        if edit_during_attempt:
            current[0] = edit_during_attempt.pop()
        raise _upstream.unavailable("certificate_untrusted")

    async def scenario():
        session = ConsoleSession(
            None, sign_in, None, destination=lambda: HTTPS, current_destination=lambda: current[0],
        )
        failed = {"state": "unavailable", "failure": "certificate_untrusted"}
        assert await session.login("alice", "a password") == failed
        assert session.destination_status() == {"destination": HTTPS, "failure": "certificate_untrusted"}
        for edited in (other, SSH, None):
            current[0] = edited
            assert session.destination_status() == {"destination": edited}
        current[0] = other
        assert await session.login("alice", "a password") == failed
        assert session.destination_status() == {"destination": other, "failure": "certificate_untrusted"}
        # Edited while the attempt was under way: neither answer names a class.
        edit_during_attempt.append(HTTPS)
        assert await session.login("alice", "a password") == {"state": "unavailable"}
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_the_saved_account_check_is_about_the_profile_the_client_loaded():
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]

    async def verify():
        raise _upstream.unavailable("connection_failed")

    async def scenario():
        session = ConsoleSession(
            None, None, "scope", verify_saved_account=verify,
            destination=lambda: HTTPS, current_destination=lambda: current[0],
        )
        await session._check_saved_account()
        assert session.destination_status() == {"destination": HTTPS, "failure": "connection_failed"}
        current[0] = other
        await session._check_saved_account()
        assert session.destination_status() == {"destination": other}

    asyncio.run(scenario())


class _Reader:
    """A signed-in reader whose account check ends the way the test says."""

    def __init__(self):
        self.outcome = None

    async def verify_console_account(self, *, include_session_status=False):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if self.outcome == "never":
            await asyncio.sleep(3600)

    async def access(self, **_):
        return {"state": "ready"}


def test_the_account_check_of_a_browser_console_records_and_removes_the_class(monkeypatch):
    monkeypatch.setattr(_console, "ACCOUNT_CHECK_SECONDS", 0.2)
    monkeypatch.setattr(_console, "ACCOUNT_READ_SECONDS", 0)

    async def scenario():
        reader = _Reader()
        session = ConsoleSession(reader, None, None, account_checked=True, destination=HTTPS)
        async with serve_console(reader, session=session) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                async def after(outcome):
                    reader.outcome = outcome
                    await http.get("/api/access")
                    return (await http.get("/api/destination")).json()

                assert await after(None) == {"destination": HTTPS}
                assert await after(_upstream.unavailable("certificate_untrusted")) == {
                    "destination": HTTPS, "failure": "certificate_untrusted",
                }
                # No answer within the check's time limit is a connection failure.
                assert await after("never") == {"destination": HTTPS, "failure": "connection_failed"}
                # A local failure says nothing about the Server.
                assert await after(OSError("local")) == {"destination": HTTPS, "failure": "connection_failed"}
                # A TeamUp refusal and a success both show the Server was reached.
                assert await after(ClientError("session_expired", "expired")) == {"destination": HTTPS}
                assert await after(_upstream.unavailable("server_unavailable")) == {
                    "destination": HTTPS, "failure": "server_unavailable",
                }
                assert await after(None) == {"destination": HTTPS}
                # A check that belongs to an earlier sign-in changes nothing.
                earlier = _Reader()
                earlier.outcome = _upstream.unavailable("connection_failed")
                assert await session._confirm_session(earlier) is False
                assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_the_workspace_of_the_desktop_console_reports_the_class_while_the_server_is_away(tmp_path):
    class Reader(ConsoleReader):
        outcome = None

        async def verify_console_account(self, *, include_session_status=False):
            if self.outcome is not None:
                raise self.outcome
            return "owner"

    async def scenario():
        reader = Reader(lambda: (), _unreachable)

        async def sign_in(username, password, remember_scope):
            return reader, "scope", "cred", "owner"

        with open_console_cache(tmp_path / "client.sock") as cache:
            async with serve_console(
                None, sign_in=sign_in, desktop=True, remember_scope="scope", offline_cache=cache,
                destination=HTTPS,
            ) as endpoint:
                url, login_socket = endpoint.splitlines()
                origin, token = url.split("/#")
                headers = {"Authorization": "Bearer " + token, "Origin": origin}
                async with httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=login_socket), base_url=origin, headers=headers,
                ) as private:
                    assert (await private.post("/api/login", json=CREDENTIALS)).json()["state"] == "ready"
                    reader.outcome = _upstream.unavailable("certificate_untrusted")
                    workspace = (await private.get("/api/workspace")).json()
                    assert workspace.get("connection") != "live"
                    # The Workspace answer itself is unchanged; the class is beside the destination.
                    assert "failure" not in workspace
                    assert (await private.get("/api/destination")).json() == {
                        "destination": HTTPS, "failure": "certificate_untrusted",
                    }

    asyncio.run(scenario())


def _start_console(profile):
    process = subprocess.Popen(
        [sys.executable, "-m", "teamup_client.main", "serve", "--config", str(profile), "--console"],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    assert process.stdout is not None
    deadline = monotonic() + PROCESS_START_TIMEOUT
    url = ""
    while not url.startswith("http://") and monotonic() < deadline and process.poll() is None:
        url = process.stdout.readline().strip()
    assert url.startswith("http://"), "the Client did not print its Console URL"
    origin, token = url.split("/#")
    return process, httpx.Client(
        base_url=origin, headers={"Authorization": "Bearer " + token, "Origin": origin},
        trust_env=False, timeout=30,
    )


def _stop(process):
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def _write_profile(path, data):
    path.write_text(json.dumps(isolated_client_config({"bindings": [], **data})), encoding="utf-8")
    path.chmod(0o600)


@pytest.mark.skipif(sys.platform == "win32", reason="uses a short Unix socket directory under /tmp")
def test_a_running_https_client_tells_the_three_failures_from_a_rejected_password():
    """The real Client against a loopback TLS Server that changes under it."""
    with TemporaryDirectory(prefix="tu-fail-", dir="/tmp") as temp:
        root = Path(temp).resolve()
        trusted, unknown = Authority(root, "trusted"), Authority(root, "unknown")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        origin = f"https://127.0.0.1:{port}"
        destination = {"transport": "https", "origin": origin}
        profile = root / "client.json"
        _write_profile(profile, {
            "server_url": origin, "socket_path": str(root / "client.sock"), "ca_file": str(trusted.ca_file),
        })
        process, console = _start_console(profile)
        try:
            with console:
                def attempt():
                    answer = console.post("/api/login", json=CREDENTIALS)
                    return answer.status_code, answer.json(), console.get("/api/destination").json()

                assert console.get("/api/destination").json() == {"destination": destination}
                # 1. Nothing listens at the address.
                assert attempt() == (
                    503, {"state": "unavailable", "failure": "connection_failed"},
                    {"destination": destination, "failure": "connection_failed"},
                )
                # 2. A listener whose certificate the profile's CA did not sign: nothing is sent.
                with listener(tls=unknown.server_context(), port=port) as (_port, seen):
                    assert attempt() == (
                        503, {"state": "unavailable", "failure": "certificate_untrusted"},
                        {"destination": destination, "failure": "certificate_untrusted"},
                    )
                    assert seen == []
                # 3. A verified listener that is not a TeamUp Server.
                with listener(lambda _h: (502, b"<html>Bad gateway</html>"), tls=trusted.server_context(),
                              port=port):
                    assert attempt() == (
                        503, {"state": "unavailable", "failure": "server_unavailable"},
                        {"destination": destination, "failure": "server_unavailable"},
                    )
                # 4. A verified TeamUp Server that refuses the password.
                with listener(tls=trusted.server_context(), port=port) as (_port, seen):
                    assert attempt() == (401, {"state": "wrong_credentials"}, {"destination": destination})
                    assert [(row["method"], row["path"]) for row in seen] == [("POST", "/v1/auth/login")]
        finally:
            _stop(process)


@pytest.mark.skipif(sys.platform == "win32", reason="uses a short Unix socket directory under /tmp")
def test_signing_in_on_another_profile_sends_nothing_to_or_from_the_first_profile():
    """Request log: the profile a window switches to authorizes itself.

    The second profile stands in for the saved SSH connection: its Client reaches
    its own Server (over a loopback origin here, where a real one uses the SSH
    forward). The first profile holds a saved account token and is not running.
    """
    first_token = secrets.token_urlsafe(32)
    with TemporaryDirectory(prefix="tu-iso-", dir="/tmp") as temp:
        root = Path(temp).resolve()
        authority = Authority(root)
        with (
            listener(tls=authority.server_context()) as (first_port, first_seen),
            listener() as (second_port, second_seen),
        ):
            first = root / "https" / "client.json"
            second = root / "ssh" / "client.json"
            for directory in (first.parent, second.parent):
                directory.mkdir(mode=0o700)
            _write_profile(first, {
                "server_url": f"https://127.0.0.1:{first_port}", "socket_path": str(first.parent / "client.sock"),
                "ca_file": str(authority.ca_file), "account_token": first_token,
            })
            _write_profile(second, {
                "server_url": f"http://127.0.0.1:{second_port}", "socket_path": str(second.parent / "client.sock"),
            })
            before = first.read_bytes()
            process, console = _start_console(second)
            try:
                with console:
                    assert console.get("/api/login").json()["state"] == "sign_in_required"
                    password = "the second profile's own password"
                    answer = console.post("/api/login", json={"username": "bob", "password": password})
                    assert answer.json() == {"state": "wrong_credentials"}
            finally:
                _stop(process)
            assert first_seen == []
            assert [(row["method"], row["path"]) for row in second_seen] == [("POST", "/v1/auth/login")]
            assert json.loads(second_seen[0]["body"]) == {"username": "bob", "password": password}
            assert second_seen[0]["authorization"] is None
            assert first_token not in json.dumps(second_seen)
            assert first.read_bytes() == before
            assert sorted(path.name for path in first.parent.iterdir()) == ["client.json"]
