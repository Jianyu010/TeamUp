"""A real Client against real loopback Servers that fail (#572).

The Client is started the way the Windows hosts start it (`serve --console`) and
reached over its loopback listener, which every platform has.
"""

import asyncio
import json
import secrets
import socket
import sys
from contextlib import asynccontextmanager, contextmanager, suppress

import httpx
from teamup_client import main as client_main

from tests._env import isolated_client_config, short_socket_dir
from tests._private import private_data_dir
from tests._tls import Authority, listener

CREDENTIALS = {"username": "alice", "password": "a password"}


@contextmanager
def private_root(tmp_path):
    if sys.platform == "win32":
        yield private_data_dir(tmp_path)
        return
    with short_socket_dir() as directory:
        yield directory


def write_profile(path, data):
    path.write_text(json.dumps(isolated_client_config({"bindings": [], **data})), encoding="utf-8")
    if sys.platform != "win32":
        path.chmod(0o600)


@asynccontextmanager
async def client(monkeypatch, profile):
    endpoints = asyncio.Queue()
    monkeypatch.setattr(client_main, "print", lambda value, **_: endpoints.put_nowait(value), raising=False)
    daemon = asyncio.create_task(client_main._serve(profile, console=True))
    try:
        async with asyncio.timeout(10):
            url = (await endpoints.get()).splitlines()[0]
        origin, launch = url.split("/#")
        async with httpx.AsyncClient(
            base_url=origin, headers={"Authorization": f"Bearer {launch}", "Origin": origin},
            trust_env=False, timeout=30,
        ) as console:
            yield console
    finally:
        daemon.cancel()
        with suppress(asyncio.CancelledError):
            await daemon


def test_a_running_https_client_tells_the_three_failures_from_a_rejected_password(tmp_path, monkeypatch):
    async def scenario(root):
        trusted, unknown = Authority(root, "trusted"), Authority(root, "unknown")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        origin = f"https://127.0.0.1:{port}"
        destination = {"transport": "https", "origin": origin}
        profile = root / "client.json"
        write_profile(profile, {
            "server_url": origin, "socket_path": str(root / "client.sock"), "ca_file": str(trusted.ca_file),
        })
        async with client(monkeypatch, profile) as console:
            async def shown():
                return (await console.get("/api/destination")).json()

            async def attempt():
                answer = await console.post("/api/login", json=CREDENTIALS)
                return answer.status_code, answer.json(), await shown()

            def failed(failure):
                return 503, {"state": "unavailable", "failure": failure}, {
                    "destination": destination, "failure": failure,
                }

            assert await shown() == {"destination": destination}
            # 1. Nothing listens at the address.
            assert await attempt() == failed("connection_failed")
            # 2. A listener whose certificate the profile's CA did not sign: nothing is sent.
            with listener(tls=unknown.server_context(), port=port) as (_port, seen):
                assert await attempt() == failed("certificate_untrusted")
                assert seen == []
            # 3. A verified listener that is not a TeamUp Server.
            with listener(lambda _h: (502, b"<html>Bad gateway</html>"), tls=trusted.server_context(), port=port):
                assert await attempt() == failed("server_unavailable")
            # A Server that refuses the sign-in with a code about sessions has answered, so
            # the failure before it is over. A sign-in names no session: none is ended.
            for code in ("session_revoked", "session_expired"):
                assert await attempt() == failed("connection_failed")
                before = (await console.get("/api/login")).json()
                with listener(
                    lambda _h, code=code: (401, {"error": {"code": code}}), tls=trusted.server_context(), port=port,
                ):
                    assert await attempt() == (503, {"state": "unavailable"}, {"destination": destination})
                assert (await console.get("/api/login")).json() == before
            # 4. The same address again as a TeamUp Server that refuses the password: a retry
            # needs no restart, and a rejection is not a connection problem.
            with listener(tls=trusted.server_context(), port=port) as (_port, seen):
                assert await attempt() == (401, {"state": "wrong_credentials"}, {"destination": destination})
                assert {(row["method"], row["path"]) for row in seen} == {("POST", "/v1/auth/login")}

    with private_root(tmp_path) as root:
        asyncio.run(scenario(root))


def test_signing_in_on_another_profile_sends_nothing_to_or_from_the_first_profile(tmp_path, monkeypatch):
    """Request log: the profile a window switches to authorizes itself.

    The second profile stands in for the saved SSH connection: its Client reaches
    its own Server (over a loopback origin here, where a real one uses the SSH
    forward). The first profile holds a saved account token and is not running.
    """
    first_token = secrets.token_urlsafe(32)

    async def scenario(root):
        authority = Authority(root)
        with (
            listener(tls=authority.server_context()) as (first_port, first_seen),
            listener() as (second_port, second_seen),
        ):
            first, second = root / "https.json", root / "ssh.json"
            write_profile(first, {
                "server_url": f"https://127.0.0.1:{first_port}", "socket_path": str(root / "https.sock"),
                "ca_file": str(authority.ca_file), "account_token": first_token,
            })
            write_profile(second, {
                "server_url": f"http://127.0.0.1:{second_port}", "socket_path": str(root / "ssh.sock"),
            })
            before = first.read_bytes()
            password = "the second profile's own password"
            async with client(monkeypatch, second) as console:
                assert (await console.get("/api/login")).json()["state"] == "sign_in_required"
                answer = await console.post("/api/login", json={"username": "bob", "password": password})
                assert answer.json() == {"state": "wrong_credentials"}
            assert first_seen == []
            assert {(row["method"], row["path"]) for row in second_seen} == {("POST", "/v1/auth/login")}
            for row in second_seen:
                assert json.loads(row["body"]) == {"username": "bob", "password": password}
                assert row["authorization"] is None
            assert first_token not in json.dumps(second_seen)
            assert first.read_bytes() == before
            assert [path.name for path in root.iterdir() if path.name.startswith("https")] == ["https.json"]

    with private_root(tmp_path) as root:
        asyncio.run(scenario(root))
