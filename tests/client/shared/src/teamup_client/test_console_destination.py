"""`GET /api/destination` on the Local Client Console listeners (#573)."""

import asyncio
import json
import subprocess
import sys
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import httpx
from teamup_client import _console
from teamup_client._config import ProfileDestinationChanged
from teamup_client._console import ConsoleSession, serve_console
from teamup_client._console_cache import open_console_cache
from teamup_client._console_data import ConsoleReader
from teamup_client.ipc import ClientError

from tests._env import PROCESS_START_TIMEOUT, isolated_client_config, minimal_env
from tests._source import CLIENT_PYTHONPATH

HTTPS = {"transport": "https", "origin": "https://team.example.com:8765"}
SSH = {"transport": "ssh", "host": "team-server", "port": 8765}


async def _unreachable(method, path, token, *, query=None):
    raise ClientError("unavailable", "The Server did not answer")


def test_the_browser_listener_reports_the_destination_to_the_launch_credential_only():
    async def scenario():
        reader = ConsoleReader(lambda: (), _unreachable)
        async with serve_console(reader, destination=HTTPS) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token}
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as http:
                assert (await http.get("/api/destination")).status_code == 401
                assert (
                    await http.get("/api/destination", headers={"Authorization": "Bearer " + "x" * 43})
                ).status_code == 401
                answer = await http.get("/api/destination", headers=headers)
                assert answer.status_code == 200
                assert answer.headers["Cache-Control"] == "no-store"
                assert answer.json() == {"destination": HTTPS}
                # The path is exact and read-only.
                assert (await http.get("/api/destination?profile=x", headers=headers)).status_code == 400
                # An empty query is still a query.
                assert (await http.get("/api/destination?", headers=headers)).status_code == 400
                assert (await http.get("/api/destination/", headers=headers)).status_code != 200
                written = await http.post(
                    "/api/destination", headers={**headers, "Origin": origin}, json={"destination": SSH},
                )
                assert written.status_code >= 400
                assert (await http.get("/api/destination", headers=headers)).json() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_the_destination_is_reported_while_signed_out_and_makes_no_upstream_call():
    async def scenario():
        calls = []

        async def sign_in(username, password, remember_scope):
            calls.append("sign_in")
            raise ClientError("unavailable", "offline")

        async with serve_console(None, sign_in=sign_in, destination=SSH) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token}
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as http:
                assert (await http.get("/api/login", headers=headers)).json()["state"] == "sign_in_required"
                assert (await http.get("/api/workspace", headers=headers)).status_code == 409
                answer = await http.get("/api/destination", headers=headers)
                assert (answer.status_code, answer.json()) == (200, {"destination": SSH})
        assert calls == []

    asyncio.run(scenario())


def test_a_console_without_a_destination_answers_null_with_the_key_present():
    async def scenario():
        async with serve_console(ConsoleReader(lambda: (), _unreachable)) as url:
            origin, token = url.split("/#")
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as http:
                answer = await http.get("/api/destination", headers={"Authorization": "Bearer " + token})
                assert (answer.status_code, answer.json()) == (200, {"destination": None})

    asyncio.run(scenario())


def test_the_private_listener_reports_the_destination_signed_out_disconnected_and_offline(tmp_path):
    class Disconnected:
        """A managed connection the person has disconnected."""

        def status(self):
            return {"intent": "disconnected", "state": "disconnected"}

        def available(self):
            return False

        async def shutdown(self):
            pass

    async def scenario():
        reader = ConsoleReader(lambda: (), _unreachable)

        async def sign_in(username, password, remember_scope):
            return reader, "scope", "cred", "owner"

        with open_console_cache(tmp_path / "client.sock") as cache:
            session = ConsoleSession(
                None, sign_in, "scope", cache, managed_connection=Disconnected(), destination=SSH,
            )
            async with serve_console(None, session=session) as url, AsyncExitStack() as stack:
                token = url.split("/#")[1]
                loop = asyncio.get_running_loop()
                host = None

                # The desktop's private listener is this handler given `loopback_host`,
                # on a Unix socket where there is one. Served over TCP here, its
                # request handling runs on Windows too.
                def private_handler(*args, **kwargs):
                    return _console.Handler(
                        *args, loop=loop, session=session, secret=f"Bearer {token}".encode(),
                        loopback_host=host, **kwargs,
                    )

                server = _console._BrowserListener(("127.0.0.1", 0), private_handler)
                host = f"127.0.0.1:{server.server_port}"
                await stack.enter_async_context(_console._running_listener(server))
                origin = f"http://{host}"
                headers = {"Authorization": "Bearer " + token, "Origin": origin}
                async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as private:
                    assert (await private.get("/api/connection")).json()["state"] == "disconnected"
                    # Signed out and disconnected.
                    assert (await private.get("/api/workspace")).status_code == 409
                    assert (await private.get("/api/destination")).json() == {"destination": SSH}
                    assert (await private.get("/api/destination?x=1")).status_code == 400
                    assert (await private.get("/api/destination?")).status_code == 400
                    # Signed in, with a Server that does not answer.
                    signed_in = await private.post("/api/login", json={"username": "alice", "password": "secret"})
                    assert signed_in.json()["state"] == "ready"
                    assert (await private.get("/api/workspace")).json().get("connection") != "live"
                    assert (await private.get("/api/destination")).json() == {"destination": SSH}
                    unauthorized = await private.get("/api/destination", headers={"Authorization": "Bearer no"})
                    assert unauthorized.status_code == 401

    asyncio.run(scenario())


class _Server(BaseHTTPRequestHandler):
    """A loopback stand-in that records every request it receives."""

    seen: list

    def log_message(self, *_args):
        pass

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.seen.append((self.command, self.path))
        payload = json.dumps({"error": {"code": "unauthorized"}}).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _reply


def _listen():
    seen: list = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), type("Recorder", (_Server,), {"seen": seen}))
    Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server, seen


def test_a_signed_out_client_shows_where_the_next_password_goes():
    """The real Client: signed out, the panel follows the profile exactly as sign-in will."""
    shown, shown_seen = _listen()
    other, other_seen = _listen()
    # A short directory keeps the Client's Unix socket path within the address limit.
    with TemporaryDirectory(prefix="tu-dest-", dir=None if sys.platform == "win32" else "/tmp") as temp:
        root = Path(temp).resolve()
        profile = root / "client.json"

        def write(port):
            profile.write_text(json.dumps(isolated_client_config({
                "server_url": f"http://127.0.0.1:{port}", "socket_path": str(root / "client.sock"),
                "bindings": [],
            })), encoding="utf-8")
            if sys.platform != "win32":
                profile.chmod(0o600)

        write(shown.server_port)
        process = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", str(profile), "--console"],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        try:
            assert process.stdout is not None
            deadline = monotonic() + PROCESS_START_TIMEOUT
            url = ""
            while not url.startswith("http://") and monotonic() < deadline and process.poll() is None:
                url = process.stdout.readline().strip()
            assert url.startswith("http://"), "the Client did not print its Console URL"
            origin, token = url.split("/#")
            first = {"destination": {"transport": "http", "origin": f"http://127.0.0.1:{shown.server_port}"}}
            second = {"destination": {"transport": "http", "origin": f"http://127.0.0.1:{other.server_port}"}}
            with httpx.Client(
                base_url=origin, headers={"Authorization": "Bearer " + token, "Origin": origin},
                trust_env=False, timeout=30,
            ) as console:
                assert console.get("/api/login").json()["state"] == "sign_in_required"
                assert console.get("/api/destination").json() == first
                credentials = {"username": "alice", "password": "a password for one server"}

                # The profile file now names another Server and the Client is not
                # restarted. Before any attempt the panel already names it.
                write(other.server_port)
                assert console.get("/api/destination").json() == second
                assert shown_seen == other_seen == []

                # The sign-in reaches exactly the Server the panel named.
                answered = console.post("/api/login", json=credentials)
                assert answered.json()["state"] == "wrong_credentials"
                assert ("POST", "/v1/auth/login") in other_seen
                assert shown_seen == []
                assert console.get("/api/destination").json() == second

                # Edited back while still signed out: the panel follows, and so does sign-in.
                write(shown.server_port)
                assert console.get("/api/destination").json() == first
                before = len(other_seen)
                answered = console.post("/api/login", json=credentials)
                assert answered.json()["state"] == "wrong_credentials"
                assert ("POST", "/v1/auth/login") in shown_seen
                assert other_seen[before:] == []

                # A profile that cannot be read shows no destination, never a stale one.
                profile.write_text("{not json", encoding="utf-8")
                assert console.get("/api/destination").json() == {"destination": None}
                profile.write_text(json.dumps({"server_url": "ftp://x", "socket_path": "x", "bindings": []}), encoding="utf-8")
                assert console.get("/api/destination").json() == {"destination": None}
                write(shown.server_port)
                assert console.get("/api/destination").json() == first
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            for server in (shown, other):
                server.shutdown()
                server.server_close()
            sleep(0)


def test_a_checked_console_answers_the_destination_without_a_session_check_even_once_revoked():
    """The destination is the Client's own state, like `GET /api/versions` (#573, #675)."""

    class Reader:
        answer = None
        checks = 0

        async def verify_console_account(self, *, include_session_status=False):
            self.checks += 1
            if self.answer is not None:
                raise self.answer

        async def access(self, **_):
            return {"state": "ready"}

    async def scenario():
        reader = Reader()
        session = ConsoleSession(reader, None, None, account_checked=True, destination=SSH)
        async with serve_console(reader, session=session) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                assert (await http.get("/api/destination")).json() == {"destination": SSH}
                assert reader.checks == 0
                reader.answer = ClientError("session_revoked", "The session was revoked")
                assert (await http.get("/api/access")).status_code == 409
                checks = reader.checks
                assert checks > 0
                answer = await http.get("/api/destination")
                assert answer.status_code == 200
                assert answer.json() == {"destination": SSH}
                reader.answer = OSError("the Server is unreachable")
                assert (await http.get("/api/destination")).json() == {"destination": SSH}
                assert reader.checks == checks

    asyncio.run(scenario())


def test_a_console_that_holds_a_workspace_keeps_that_workspaces_destination():
    """An edited profile or a failed attempt never relabels a Workspace still shown (#573)."""

    class Reader:
        async def verify_console_account(self, *, include_session_status=False):
            pass

    async def scenario():
        edited = [SSH]
        workspace = [HTTPS]
        reader = Reader()

        async def sign_in(username, password, remember_scope):
            # A failed attempt against the edited profile: the owner publishes
            # a new Workspace destination only when a sign-in succeeds.
            raise ClientError("wrong_credentials", "Wrong username or password")

        session = ConsoleSession(
            reader, sign_in, None, destination=lambda: workspace[0], current_destination=lambda: edited[0],
        )
        async with serve_console(reader, session=session) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                # Holding a Workspace: its destination, whatever the profile says now.
                assert (await http.get("/api/destination")).json() == {"destination": HTTPS}
                session._needs_reauthentication = True
                assert (await http.get("/api/login")).json()["state"] == "sign_in_required"
                await http.post("/api/login", json={"username": "alice", "password": "wrong"})
                assert (await http.get("/api/destination")).json() == {"destination": HTTPS}
                # Signed out, with no Workspace left: the profile as it is now.
                session.reader = None
                assert (await http.get("/api/destination")).json() == {"destination": SSH}
                edited[0] = None
                assert (await http.get("/api/destination")).json() == {"destination": None}
                edited[0] = HTTPS
                assert (await http.get("/api/destination")).json() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_a_sign_in_for_a_held_workspace_is_pinned_to_its_destination(tmp_path):
    """The session tells the profile's owner which Server a held Workspace belongs to (#573)."""

    class Reader:
        async def verify_console_account(self, *, include_session_status=False):
            pass

    async def scenario():
        calls = []
        refuse = True

        async def sign_in(username, password, remember_scope, **pinned):
            calls.append(pinned)
            if refuse and pinned:
                raise ProfileDestinationChanged("the profile names another Server")
            raise ClientError("unauthorized", "Wrong username or password")

        with open_console_cache(tmp_path / "client.sock") as cache:
            grant = cache.issue("scope", "owner")
            # A saved Workspace is shown before any reader exists.
            session = ConsoleSession(
                None, sign_in, "scope", cache, destination=HTTPS, current_destination=lambda: SSH,
            )
            async with serve_console(None, session=session) as url:
                origin, token = url.split("/#")
                headers = {"Authorization": "Bearer " + token, "Origin": origin}
                async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                    typed = {"username": "alice", "password": "secret"}
                    assert (await http.get("/api/destination")).json() == {"destination": HTTPS}
                    refused = await http.post("/api/login", json=typed)
                    assert (refused.status_code, refused.json()) == (409, {"state": "profile_unavailable"})
                    assert calls == [{"workspace_destination": (HTTPS,)}]
                    # The refusal forgets nothing: the saved Workspace is still held.
                    assert cache.admission(grant, "scope") is not None
                    assert (await http.get("/api/destination")).json() == {"destination": HTTPS}
                    # Any other failed attempt leaves it held too.
                    refuse = False
                    assert (await http.post("/api/login", json=typed)).json()["state"] == "wrong_credentials"
                    assert (await http.get("/api/destination")).json() == {"destination": HTTPS}
                    # Once the saved Workspace is forgotten there is nothing to pin.
                    await session.forget_offline(grant)
                    assert (await http.get("/api/destination")).json() == {"destination": SSH}
                    assert (await http.post("/api/login", json=typed)).json()["state"] == "wrong_credentials"
                    assert calls[-1] == {}

    asyncio.run(scenario())
