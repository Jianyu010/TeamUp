"""The macOS Workspace Client: a held Workspace pins the destination and its sign-in (#573).

A Workspace kept for re-authentication and a saved Workspace opened offline exist
only on the macOS Workspace Client (`--desktop-console`: the private Unix socket
and the offline cache). These tests drive that Client for real, so they carry the
`macos` marker and run locally (docs/ci/contract.md, "Deployment scenarios"):

    uv run --no-sync pytest tests/system/test_macos_workspace_destination.py

The same rule for a live Workspace, and the orders with no Workspace, run on
every platform in tests/system/test_console_destination_sign_in.py.
"""

import asyncio
import json
from contextlib import asynccontextmanager, suppress

import httpx
import pytest
from teamup_client import main as client_main
from teamup_client._upstream import Upstream
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app

from tests._env import short_socket_dir

A = "https://teamup.test"
B = "https://other.test"
PASSWORD = "Workspace test password"
pytestmark = pytest.mark.macos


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
        monkeypatch.setattr("teamup_client._console_cache.time.time", lambda: self.now)
        db = tmp_path / "teamup.db"
        Collaboration(db, {}).create_account("alice", PASSWORD)
        app = create_app(db)
        self.profile = tmp_path / "client.json"
        self.profile.write_text(json.dumps({"server_url": A, "socket_path": str(socket_path), "bindings": []}))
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
        daemon = asyncio.create_task(client_main._serve(self.profile, console=True, desktop=True))
        try:
            async with asyncio.timeout(5):
                url, socket = (await self.endpoints.get()).splitlines()
            origin, launch = url.split("/#")
            async with httpx.AsyncClient(
                base_url=origin, transport=httpx.AsyncHTTPTransport(uds=socket),
                headers={"Authorization": f"Bearer {launch}", "Origin": origin},
            ) as desktop:
                yield desktop
        finally:
            daemon.cancel()
            with suppress(asyncio.CancelledError):
                await daemon


async def workspace(desktop, **headers):
    response = await desktop.get("/api/workspace", params={"poll": "1"}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def destination(desktop):
    response = await desktop.get("/api/destination")
    assert response.status_code == 200, response.text
    return response.json()


def run(tmp_path, monkeypatch, scenario):
    async def main(socket_path):
        await scenario(Desk(tmp_path, monkeypatch, socket_path))

    with short_socket_dir() as directory:
        asyncio.run(main(directory / "client.sock"))


def test_a_typed_sign_in_for_a_kept_workspace_goes_to_its_server_or_nowhere(tmp_path, monkeypatch):
    async def scenario(desk):
        async with desk.client() as desktop:
            typed = {"username": "alice", "password": PASSWORD}
            assert (await desktop.post("/api/login", json=typed)).status_code == 200
            assert desk.logins == [A]
            assert (await workspace(desktop))["connection"] == "updating"
            assert (await workspace(desktop))["connection"] == "live"

            # The account session expires: the Workspace is kept and asks for sign-in.
            desk.elapsed += 7 * 3600
            desk.now += 7 * 3600
            desk.online = False
            assert (await workspace(desktop))["connection"] == "connecting"
            desk.online = True
            desk.elapsed += 3600
            desk.now += 3600
            kept = await workspace(desktop)
            assert (kept["connection"], kept["reauthenticate"]) == ("connecting", True)
            assert (await desktop.get("/api/login")).json()["state"] == "sign_in_required"

            # The profile file is edited to another Server under the running Client.
            saved = desk.profile.read_text()
            desk.point_at(B)
            assert await destination(desktop) == shown(A)
            # A typed sign-in carries no remember_scope. It is refused before anything is sent.
            refused = await desktop.post("/api/login", json=typed)
            assert (refused.status_code, refused.json()) == (409, {"state": "profile_unavailable"})
            assert desk.logins == [A], "the password reached a Server the panel did not name"
            assert await destination(desktop) == shown(A)
            # The Workspace is still kept, and the profile was not touched.
            assert (await workspace(desktop))["reauthenticate"] is True
            assert json.loads(desk.profile.read_text())["server_url"] == B

            # With the profile naming the Workspace's Server again, the same sign-in works there.
            desk.profile.write_text(saved)
            again = await desktop.post("/api/login", json=typed)
            assert again.status_code == 200, again.text
            assert desk.logins == [A, A]
            assert await destination(desktop) == shown(A)
            assert (await workspace(desktop))["connection"] in {"updating", "live"}

    run(tmp_path, monkeypatch, scenario)


def test_a_saved_workspace_opened_offline_keeps_its_server_through_a_profile_edit(tmp_path, monkeypatch):
    async def scenario(desk):
        async with desk.client() as desktop:
            scope = (await desktop.get("/api/login")).json()["remember_scope"]
            signed_in = await desktop.post("/api/login", json={
                "username": "alice", "password": PASSWORD, "remember_scope": scope, "remember_offline": True,
            })
            assert signed_in.status_code == 200, signed_in.text
            grant = signed_in.json()["offline_grant"]
            assert (await workspace(desktop))["connection"] == "updating"
            assert (await workspace(desktop))["connection"] == "live"
        assert desk.logins == [A]

        # The app is restarted without a network: the saved Workspace is shown again.
        desk.online = False
        async with desk.client() as desktop:
            offline = {"X-TeamUp-Offline-Grant": grant}
            assert (await workspace(desktop, **offline))["connection"] != "live"
            assert await destination(desktop) == shown(A)

            # A profile edit does not relabel the Workspace on screen, and sign-in is refused.
            saved = desk.profile.read_text()
            desk.point_at(B)
            assert await destination(desktop) == shown(A)
            desk.online = True
            # A typed sign-in carries no remember_scope: the new rule refuses it,
            # nothing is sent and nothing is forgotten.
            refused = await desktop.post("/api/login", json={"username": "alice", "password": PASSWORD})
            assert (refused.status_code, refused.json()) == (409, {"state": "profile_unavailable"})
            assert desk.logins == [A]
            assert await destination(desktop) == shown(A)
            assert (await workspace(desktop, **offline))["connection"] != "live"

            # A sign-in that carries the Workspace's remember_scope and its offline
            # grant is refused first by the older guard, as before #573: nothing is
            # sent, and the offline admission it presented is forgotten.
            scoped = {"username": "alice", "password": PASSWORD, "remember_scope": scope, "remember_offline": True}
            refused = await desktop.post("/api/login", json=scoped, headers=offline)
            assert (refused.status_code, refused.json()) == (409, {"state": "profile_unavailable"})
            assert desk.logins == [A]
            gone = await desktop.get("/api/workspace", params={"poll": "1"}, headers=offline)
            assert (gone.status_code, gone.json()) == (409, {"state": "sign_in_required"})
            # No Workspace is held any more, so the panel names none: it follows the
            # profile, and so does the next sign-in.
            assert await destination(desktop) == shown(B)
            typed = await desktop.post("/api/login", json={"username": "alice", "password": PASSWORD})
            assert typed.status_code == 200, typed.text
            assert desk.logins == [A, B]
            assert await destination(desktop) == shown(B)

    run(tmp_path, monkeypatch, scenario)
