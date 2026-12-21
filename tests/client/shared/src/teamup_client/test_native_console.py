import asyncio
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _console, _upstream
from teamup_client._console_data import ConsoleReader
from teamup_client.ipc import ClientError

ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"


def test_windows_owner_attachment_reuses_authenticated_loopback_without_unix_socket(monkeypatch):
    monkeypatch.setattr(_console, "sys", SimpleNamespace(platform="win32"))

    async def unused(*args, **kwargs):
        raise AssertionError("No Server request is needed for attachment")

    async def scenario():
        reader = ConsoleReader(lambda: (), unused)
        async with _console.desktop_console("canonical-profile") as attach:
            with pytest.raises(ClientError, match="different profile"):
                await attach("another-profile", reader)
            endpoint = await attach("canonical-profile", reader)
            assert endpoint == await attach("canonical-profile", reader)
            assert len(endpoint.splitlines()) == 1
            base, token = endpoint.split("/#")
            async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
                denied = await client.get("/api/login")
                assert denied.status_code == 401
                ready = await client.get("/api/login", headers={"Authorization": "Bearer " + token})
                assert ready.json() == {"state": "ready"}

    asyncio.run(scenario())


def test_slow_room_read_uses_room_deadline_without_extending_writes_or_other_reads(monkeypatch):
    monkeypatch.setattr(_console, "CONSOLE_REQUEST_SECONDS", 0.03)
    monkeypatch.setattr(_console, "ROOM_REQUEST_SECONDS", 0.5)

    class Reader:
        async def room(self, *args, **kwargs):
            await asyncio.sleep(0.12)
            return {"state": "ready", "messages": []}

        async def room_board(self, *args, **kwargs):
            await asyncio.sleep(0.12)
            return {"state": "ready"}

        async def versions(self):
            await asyncio.sleep(0.12)
            return {"state": "ready"}

    async def scenario():
        async with _console.serve_console(Reader()) as endpoint:
            base, token = endpoint.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": base}
            async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
                path = f"/api/room?session={'a' * 64}&room={ROOM}"
                assert (await client.get(path, headers=headers)).json()["state"] == "ready"
                assert (await client.get("/api/versions", headers=headers)).status_code == 503
                write = await client.post(path.replace("/api/room?", "/api/room-board?"),
                                          headers=headers, json={"version": 1, "rules": "test", "protocol": "test"})
                assert write.status_code == 503

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, httpx.ConnectError])
def test_interrupted_get_retries_the_same_authorized_request_once(error):
    async def scenario():
        seen = []

        async def respond(request):
            seen.append(request)
            if len(seen) == 1:
                raise error("connection interrupted")
            return httpx.Response(200, json={"state": "ready"})

        async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
            upstream = _upstream.Upstream([client], client)
            assert await upstream.request("GET", "/rooms", "same-member", query={"after": "42"}) == {"state": "ready"}
        assert len(seen) == 2
        assert all(req.headers["Authorization"] == "Bearer same-member" for req in seen)
        assert all(str(req.url) == "http://localhost/v1/rooms?after=42" for req in seen)

    asyncio.run(scenario())


@pytest.mark.parametrize("method,problem", [
    ("POST", httpx.ReadError), ("POST", httpx.WriteError), ("GET", httpx.ReadTimeout), ("GET", 401),
])
def test_writes_timeouts_and_authorization_denials_are_not_retried(method, problem):
    async def scenario():
        calls = 0

        async def respond(request):
            nonlocal calls
            calls += 1
            if isinstance(problem, int):
                return httpx.Response(problem, json={"error": {"code": "unauthorized"}})
            raise problem("interrupted")

        async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
            upstream = _upstream.Upstream([client], client)
            with pytest.raises(ClientError):
                await upstream.request(method, "/rooms", "member")
        assert calls == 1

    asyncio.run(scenario())


def test_read_retry_rechecks_explicit_transport_disconnect():
    async def scenario():
        ready = True
        calls = 0

        async def respond(request):
            nonlocal ready, calls
            calls += 1
            ready = False
            raise httpx.RemoteProtocolError("connection interrupted")

        async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client:
            upstream = _upstream.Upstream([client], client, transport_ready=lambda: ready)
            with pytest.raises(ClientError):
                await upstream.request("GET", "/rooms", "member")
        assert calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 0}, {"rules": " "}, {"protocol": "x" * 8001}, {"actor": "a"},
])
def test_invalid_board_draft_is_refused_before_the_reader(change):
    async def scenario():
        published = []

        class Reader:
            async def room_board(self, session, room, draft=None):
                published.append((session, room, draft))
                return {"state": "ready"}

        async with _console.serve_console(Reader()) as endpoint:
            base, token = endpoint.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": base}
            params = {"session": "a" * 64, "room": ROOM}
            draft = {"version": 1, "rules": "rules", "protocol": "x" * 8000}
            async with httpx.AsyncClient(base_url=base, trust_env=False, headers=headers) as client:
                refused = await client.post("/api/room-board", params=params, json=draft | change)
                assert refused.status_code == 400
                unknown = await client.get("/api/room-board", params=params | {"extra": "x"})
                assert unknown.status_code == 400
                assert published == []
                # The same draft without the change is accepted, so only the change is refused.
                accepted = await client.post("/api/room-board", params=params, json=draft)
                assert accepted.json() == {"state": "ready"}
        assert published == [("a" * 64, ROOM, draft)]

    asyncio.run(scenario())


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("failure", [
    sqlite3.OperationalError("database is locked"), OSError("disk failure"),
])
def test_local_storage_failure_answers_unavailable(failure, write):
    async def scenario():
        class Reader:
            async def room_board(self, session, room, draft=None):
                raise failure

        async with _console.serve_console(Reader()) as endpoint:
            base, token = endpoint.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": base}
            params = {"session": "a" * 64, "room": ROOM}
            async with httpx.AsyncClient(base_url=base, trust_env=False, headers=headers) as client:
                if write:
                    draft = {"version": 1, "rules": "rules", "protocol": "protocol"}
                    response = await client.post("/api/room-board", params=params, json=draft)
                else:
                    response = await client.get("/api/room-board", params=params)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})

    asyncio.run(scenario())
