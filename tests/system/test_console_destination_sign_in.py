"""A real Client: the destination it shows and where its sign-in goes (#573).

The Client is started the way the Windows hosts start it (`serve --console`) and
reached over its loopback listener, which every platform has.
"""

import asyncio
import json
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from teamup_client import main as client_main
from teamup_client._upstream import Upstream
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app

from tests._private import private_data_dir

A = "https://teamup.test"
B = "https://other.test"
PASSWORD = "Workspace test password"


def shown(origin):
    return {"destination": {"transport": "https", "origin": origin}}


class Desk:
    """One Server behind every origin, a private profile, and a real `_serve` Client."""

    def __init__(self, tmp_path, monkeypatch, socket_path):
        self.now = 1_800_000_000
        self.elapsed = 0
        self.online = True
        self.logins = []
        monkeypatch.setattr("teamup_core.collaboration.time", lambda: self.now)
        monkeypatch.setattr("teamup_client._upstream.monotonic", lambda: self.elapsed)
        # Windows keeps Server and Client data only in an owner-only folder.
        root = private_data_dir(tmp_path)
        db = root / "teamup.db"
        Collaboration(db, {}).create_account("alice", PASSWORD)
        app = create_app(db)
        self.profile = root / "client.json"
        self.profile.write_text(json.dumps({"server_url": A, "socket_path": str(socket_path), "bindings": []}))
        if sys.platform != "win32":
            self.profile.chmod(0o600)
        self.endpoints = asyncio.Queue()
        monkeypatch.setattr(
            client_main, "print", lambda value, **_: self.endpoints.put_nowait(value), raising=False,
        )
        desk = self

        class ServerTransport(httpx.ASGITransport):
            async def handle_async_request(self, request):
                if request.url.path == "/v1/auth/login":
                    # Which Server a password was sent to.
                    desk.logins.append(f"{request.url.scheme}://{request.url.host}")
                return await super().handle_async_request(request)

        @asynccontextmanager
        async def connect(config, **kwargs):
            async with httpx.AsyncClient(base_url=config.server_url, transport=ServerTransport(app=app)) as http:
                yield Upstream([http], http, transport_ready=lambda: desk.online)

        monkeypatch.setattr(client_main, "connect", connect)

    def point_at(self, origin):
        """Edit the private profile in place, as it is, under the running Client."""
        saved = json.loads(self.profile.read_text())
        saved["server_url"] = origin
        self.profile.write_text(json.dumps(saved))

    @asynccontextmanager
    async def client(self):
        daemon = asyncio.create_task(client_main._serve(self.profile, console=True))
        try:
            async with asyncio.timeout(10):
                url = (await self.endpoints.get()).splitlines()[0]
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


async def destination(console):
    response = await console.get("/api/destination")
    assert response.status_code == 200, response.text
    return response.json()


def run(tmp_path, monkeypatch, scenario):
    async def main(socket_path):
        await scenario(Desk(tmp_path, monkeypatch, socket_path))

    if sys.platform == "win32":
        asyncio.run(main(private_data_dir(tmp_path) / "client.sock"))
        return
    # A short directory keeps the Client's Unix socket path within the address limit.
    with TemporaryDirectory(dir="/tmp") as directory:
        asyncio.run(main(Path(directory) / "client.sock"))


def test_a_live_workspace_keeps_its_server_and_a_sign_in_sends_nothing_elsewhere(tmp_path, monkeypatch):
    async def scenario(desk):
        typed = {"username": "alice", "password": PASSWORD}
        async with desk.client() as console:
            assert (await console.post("/api/login", json=typed)).status_code == 200
            assert desk.logins == [A]
            assert (await console.get("/api/workspace")).status_code == 200
            assert await destination(console) == shown(A)

            # The profile file is edited to another Server under the running Client.
            desk.point_at(B)
            assert await destination(console) == shown(A)
            # A sign-in while the Workspace is held sends the password nowhere.
            again = await console.post("/api/login", json=typed)
            assert (again.status_code, again.json()) == (200, {"state": "ready"})
            assert desk.logins == [A]
            assert await destination(console) == shown(A)
            assert (await console.get("/api/workspace")).status_code == 200

        # Recovery: a restart loads the edited profile. It holds a saved account
        # token for it, so the Workspace it opens is B's.
        async with desk.client() as console:
            assert await destination(console) == shown(B)

    run(tmp_path, monkeypatch, scenario)


def test_with_no_workspace_the_panel_and_sign_in_both_follow_the_profile(tmp_path, monkeypatch):
    async def scenario(desk):
        async with desk.client() as console:
            typed = {"username": "alice", "password": PASSWORD}
            assert await destination(console) == shown(A)
            desk.point_at(B)
            assert await destination(console) == shown(B)
            desk.point_at(A)
            assert await destination(console) == shown(A)
            desk.point_at(B)
            wrong = await console.post("/api/login", json={**typed, "password": "not the password"})
            assert wrong.json()["state"] == "wrong_credentials"
            assert desk.logins == [B]
            assert await destination(console) == shown(B)
            # A sign-in that succeeds makes B the Workspace's Server, whatever the file says later.
            assert (await console.post("/api/login", json=typed)).status_code == 200
            assert desk.logins == [B, B]
            assert await destination(console) == shown(B)
            desk.point_at(A)
            assert await destination(console) == shown(B)

    run(tmp_path, monkeypatch, scenario)
