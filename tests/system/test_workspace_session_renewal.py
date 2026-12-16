import asyncio
import json
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from teamup_client import main as client_main
from teamup_client._upstream import Upstream
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app


@pytest.mark.skipif(sys.platform == "win32", reason="The macOS Workspace uses Unix sockets")
@pytest.mark.parametrize(
    "scenario", ["password", "connected", "reconnect", "expired", "older_server", "rollback", "plain_http"],
)
def test_workspace_session_renewal(tmp_path, monkeypatch, scenario):
    async def exercise(socket_path):
        now = 1_800_000_000
        elapsed = 0
        online = True
        plain_login_opted_in = []
        monkeypatch.setattr("teamup_server.collaboration.time", lambda: now)
        monkeypatch.setattr("teamup_client._upstream.monotonic", lambda: elapsed)
        db = tmp_path / "teamup.db"
        password = "Workspace test password"
        Collaboration(db, {}).create_account("alice", password)
        app = create_app(db)
        profile = tmp_path / "client.json"
        profile.write_text(json.dumps({
            "server_url": "https://teamup.test",
            "socket_path": str(socket_path),
            "bindings": [],
        }))
        profile.chmod(0o600)
        endpoints = asyncio.Queue()
        monkeypatch.setattr(client_main, "print", lambda value, **_: endpoints.put_nowait(value), raising=False)

        class ServerTransport(httpx.ASGITransport):
            async def handle_async_request(self, request):
                if (
                    scenario == "older_server"
                    and request.url.path == "/v1/auth/login"
                    and "renewal_secret" in json.loads(await request.aread())
                ):
                    return httpx.Response(422, json={"error": {"code": "invalid_request"}})
                if (
                    scenario == "rollback" and elapsed >= 7 * 3600
                    and request.url.path == "/v1/auth/session/renew"
                ):
                    return httpx.Response(404, json={"detail": "Not Found"})
                if scenario == "plain_http" and request.url.path == "/v1/auth/login":
                    assert request.url.scheme == "http"
                    plain_login_opted_in.append("renewal_secret" in json.loads(await request.aread()))
                return await super().handle_async_request(request)

        @asynccontextmanager
        async def connect(config, **kwargs):
            async with httpx.AsyncClient(
                base_url=config.server_url, transport=ServerTransport(app=app),
            ) as http:
                yield Upstream([http], http, transport_ready=lambda: online)

        monkeypatch.setattr(client_main, "connect", connect)
        daemon = asyncio.create_task(client_main._serve(profile, console=True, desktop=True))
        try:
            async with asyncio.timeout(5):
                url, socket = (await endpoints.get()).splitlines()
            origin, launch = url.split("/#")
            if scenario == "plain_http":
                updated = json.loads(profile.read_text())
                updated["server_url"] = "http://127.0.0.1:8765"
                profile.write_text(json.dumps(updated))
            async with httpx.AsyncClient(
                base_url=origin, transport=httpx.AsyncHTTPTransport(uds=socket),
                headers={"Authorization": f"Bearer {launch}", "Origin": origin},
            ) as desktop:
                signed_in = await desktop.post("/api/login", json={
                    "username": "alice", "password": password,
                })
                assert signed_in.status_code == 200, signed_in.text
                if scenario == "plain_http":
                    assert plain_login_opted_in == [False]

                async def workspace():
                    response = await desktop.get("/api/workspace", params={"poll": "1"})
                    assert response.status_code == 200, response.text
                    return response.json()

                assert (await workspace())["connection"] == "updating"
                assert (await workspace())["connection"] == "live"
                if scenario == "password":
                    body = {"current_password": password, "new_password": "New Workspace password"}
                    wrong = await desktop.post("/api/password", json={**body, "current_password": "wrong"})
                    assert wrong.json()["state"] == "wrong_credentials"
                    changed = await desktop.post("/api/password", json=body)
                    assert changed.json() == {"state": "ready"}
                    assert (await desktop.get("/api/login")).json()["state"] == "sign_in_required"
                    again = await desktop.post("/api/login", json={
                        "username": "alice", "password": body["new_password"],
                    })
                    assert again.status_code == 200, again.text
                    return
                saved = json.loads(profile.read_text())
                elapsed += 7 * 3600
                now += 7 * 3600
                if scenario in {"reconnect", "expired"}:
                    online = False
                    assert (await workspace())["connection"] == "connecting"
                    online = True
                if scenario == "reconnect":
                    elapsed += 1800
                    now += 1800
                    assert (await workspace())["connection"] == "updating"
                    assert (await workspace())["connection"] == "live"
                    elapsed += 1800
                    now += 1800
                else:
                    if scenario != "expired":
                        assert (await workspace())["connection"] == "live"
                    elapsed += 3600
                    now += 3600

                snapshot = await workspace()
                if scenario in {"connected", "reconnect"}:
                    assert snapshot["connection"] == "live"
                else:
                    assert snapshot["connection"] == "connecting"
                    assert snapshot["reauthenticate"] is True
                assert json.loads(profile.read_text()) == saved
                assert "renewal_secret" not in saved
        finally:
            daemon.cancel()
            with suppress(asyncio.CancelledError):
                await daemon

    with TemporaryDirectory(dir="/tmp") as directory:
        asyncio.run(exercise(Path(directory) / "client.sock"))
