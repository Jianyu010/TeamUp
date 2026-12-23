"""The browser and Windows Console's own rules for its account session (#663)."""

import asyncio
import sys

import httpx
import pytest
from teamup_client._console import ACCOUNT_READ_SECONDS, ConsoleSession, serve_console
from teamup_client._console_cache import open_sign_outs
from teamup_client.ipc import ClientError

SIGNED_OUT = {"state": "sign_in_required", "reason": "session_revoked"}
WAKE = "/api/wake-settings"


class Reader:
    def __init__(self, name="first"):
        self.name = name
        self.answer = None
        self.checks = 0
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = False
        self.writes = []
        self.hold_check = False
        self.checking = asyncio.Event()
        self.release_check = asyncio.Event()

    async def verify_console_account(self, *, include_session_status=False):
        assert include_session_status
        self.checks += 1
        if self.hold_check:
            self.checking.set()
            await self.release_check.wait()
            return
        if self.answer is not None:
            raise self.answer

    async def live_workspace(self, **_):
        return {"state": "ready", "rooms": [], "sessions": [], "owner": self.name}

    async def access(self, **_):
        if self.hold:
            self.held.set()
            await self.release.wait()
        return {"state": "ready", "owner": self.name}

    async def wake_settings(self, enabled=None):
        if enabled is not None:
            if self.hold:
                self.held.set()
                await self.release.wait()
            self.writes.append(enabled)
        return {"state": "ready", "enabled": enabled}


async def serve_headless(reader, **kwargs):
    """A Console attached to a headless Client: checked, but no sign-in callback."""
    return serve_console(reader, account_checked=True, **kwargs)


def run(scenario, readers=2):
    async def main():
        available = [Reader(name) for name in ("first", "second")[:readers]]
        waiting = iter(available)

        async def sign_in(_username, _password, _scope):
            return next(waiting), None

        async with serve_console(None, sign_in=sign_in) as url:
            base, token = url.split("/#")
            async with httpx.AsyncClient(
                base_url=base, trust_env=False, timeout=10,
                headers={"Authorization": f"Bearer {token}", "Origin": base},
            ) as client:
                assert (await login(client)).json() == {"state": "ready"}
                await asyncio.wait_for(scenario(client, *available), 15)

    asyncio.run(main())


async def login(client):
    return await client.post("/api/login", json={"username": "alice", "password": "fixture"})


def revoked():
    return ClientError("session_revoked", "revoked")


def test_a_late_answer_is_not_served_to_the_next_account():
    async def scenario(client, first, second):
        first.hold = True
        late = asyncio.create_task(client.get("/api/access"))
        await first.held.wait()
        first.answer = revoked()
        assert (await client.post(WAKE, json={"enabled": False})).json() == SIGNED_OUT
        assert (await login(client)).json() == {"state": "ready"}
        first.release.set()
        response = await late
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (await client.get("/api/access")).json()["owner"] == "second"
        assert first.writes == second.writes == []

    run(scenario)


def test_a_headless_console_needs_no_sign_in_to_ask_the_server():
    """A saved account token alone puts the Console under the session check (#675)."""
    async def scenario():
        reader = Reader()
        async with serve_console(reader, account_checked=True) as url:
            base, token = url.split("/#")
            headers = {"Authorization": f"Bearer {token}", "Origin": base}
            async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as client:
                assert (await client.get("/api/access")).status_code == 200
        assert reader.checks == 1

    asyncio.run(scenario())


def test_a_headless_console_answers_unavailable_when_the_server_cannot_be_reached():
    """An unreachable Server refuses writes but keeps answering its own state."""
    async def scenario():
        reader = Reader()
        reader.answer = OSError("the Server is unreachable")
        async with serve_console(reader, account_checked=True) as url:
            base, token = url.split("/#")
            headers = {"Authorization": f"Bearer {token}", "Origin": base}
            async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as client:
                assert (await client.get("/api/login")).json() == {"state": "ready"}
                response = await client.post(WAKE, json={"enabled": True})
                assert (response.status_code, response.json()) == (503, {"state": "unavailable"})

    asyncio.run(scenario())


def test_a_revoked_headless_console_never_serves_the_local_room_store_again():
    """Room pages stop at the session check once the account session is revoked (#675)."""
    room = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"

    class Stored(Reader):
        def __init__(self):
            super().__init__()
            self.room_reads = 0

        async def room(self, identity, room_id, before, *, after=None, limit=None, scope=None):
            self.room_reads += 1
            return {"state": "ready", "messages": [{"message_id": 1, "text": "Protected"}]}

    async def scenario():
        reader = Stored()
        # Advance the injectable clock past the shared-check window so the
        # second read asks the Server again and observes the revocation.
        now = 0.0
        session = ConsoleSession(reader, None, None, account_checked=True, clock=lambda: now)
        async with serve_console(reader, session=session) as url:
            base, token = url.split("/#")
            headers = {"Authorization": f"Bearer {token}", "Origin": base}
            async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as client:
                page = await client.get("/api/room", params={"session": "primary", "room": room})
                assert (page.status_code, page.json()["state"]) == (200, "ready")
                now += ACCOUNT_READ_SECONDS
                reader.answer = revoked()
                denied = await client.get("/api/room", params={"session": "primary", "room": room})
                assert denied.status_code == 409
                assert denied.json() == {**SIGNED_OUT, "restore": "client_login"}
                # The check ended the session: the in-flight store answer was
                # discarded, and later reads answer before any operation starts.
                again = await client.get("/api/room", params={"session": "primary", "room": room})
                assert (again.status_code, again.json()) == (
                    409, {**SIGNED_OUT, "restore": "client_login"},
                )
                assert reader.room_reads == 2

    asyncio.run(scenario())


def test_a_revoked_headless_console_stays_signed_out_while_the_server_is_unreachable():
    """After a confirmed revocation, an outage must not resurrect local pages (#675)."""
    room = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"

    class Stored(Reader):
        async def room(self, identity, room_id, before, *, after=None, limit=None, scope=None):
            return {"state": "ready", "messages": [{"message_id": 1, "text": "Protected"}]}

    async def scenario():
        reader = Stored()
        now = 0.0
        session = ConsoleSession(reader, None, None, account_checked=True, clock=lambda: now)
        async with serve_console(reader, session=session) as url:
            base, token = url.split("/#")
            headers = {"Authorization": f"Bearer {token}", "Origin": base}
            async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as client:
                page = await client.get("/api/room", params={"session": "primary", "room": room})
                assert page.status_code == 200
                now += ACCOUNT_READ_SECONDS
                reader.answer = revoked()
                denied = await client.get("/api/room", params={"session": "primary", "room": room})
                assert denied.status_code == 409
                # The transport dies after the revocation is already confirmed.
                reader.answer = OSError("the Server is unreachable")
                still = await client.get("/api/room", params={"session": "primary", "room": room})
                assert still.status_code in (409, 503)
                assert still.json()["state"] == "sign_in_required"

    asyncio.run(scenario())


def test_the_next_account_never_waits_for_or_reuses_the_last_accounts_check():
    async def scenario(client, first, second):
        first.hold_check = True
        waiting = asyncio.create_task(client.get("/api/access"))
        await first.checking.wait()
        first.hold_check = False
        first.answer = revoked()
        assert (await client.post(WAKE, json={"enabled": False})).json() == SIGNED_OUT
        assert (await login(client)).json() == {"state": "ready"}
        # The first account's check is still unanswered here.
        answer = await asyncio.wait_for(client.get("/api/access"), 2)
        assert answer.json()["owner"] == "second"
        assert second.checks == 1
        first.release_check.set()
        assert (await waiting).status_code == 503
        assert (await client.get("/api/login")).json() == {"state": "ready"}

    run(scenario)


def test_a_revocation_stops_a_write_that_already_passed_its_check():
    async def scenario(client, first):
        first.hold = True
        write = asyncio.create_task(client.post(WAKE, json={"enabled": False}))
        await first.held.wait()
        first.answer = revoked()
        assert (await client.get("/api/workspace")).status_code == 409
        response = await write
        assert (response.status_code, response.json()) == (409, SIGNED_OUT)
        first.release.set()
        await asyncio.sleep(0)
        assert first.writes == []

    run(scenario, readers=1)


@pytest.mark.parametrize("code, allowed", [
    ("session_expired", True), ("unauthorized", True),
    ("unavailable", False), ("rate_limited", False), ("forbidden", False),
])
def test_only_a_classified_answer_lets_a_write_through(code, allowed):
    async def scenario(client, first):
        first.answer = ClientError(code, "fixture")
        response = await client.post(WAKE, json={"enabled": True})
        assert response.status_code == (200 if allowed else 503)
        assert first.writes == ([True] if allowed else [])
        assert (await client.post(WAKE, json={"enabled": False})).status_code == 200
        assert (await client.get("/api/login")).json() == {"state": "ready"}

    run(scenario, readers=1)


def test_every_write_asks_again():
    async def scenario(client, first):
        for _ in range(3):
            assert (await client.post(WAKE, json={"enabled": True})).status_code == 200
        assert first.checks == 3

    run(scenario, readers=1)


def test_a_sign_out_reason_belongs_to_one_profile_and_ends_with_a_sign_in(tmp_path):
    socket = tmp_path / "client.sock"
    tmp_path.chmod(0o700)

    async def scenario():
        reader = Reader()
        reader.answer = revoked()

        async def sign_in(_username, _password, _scope):
            return reader, None

        with open_sign_outs(socket, "profile") as sign_outs:
            session = ConsoleSession(None, sign_in, None, sign_outs=sign_outs)
            await session.login("alice", "fixture")
            assert not await session._confirm_session(reader)
            assert session.loopback_status() == SIGNED_OUT
        with open_sign_outs(socket, "another profile") as sign_outs:
            assert sign_outs.reason() is None
        with open_sign_outs(socket, "profile") as sign_outs:
            session = ConsoleSession(None, sign_in, None, sign_outs=sign_outs)
            assert session.loopback_status() == SIGNED_OUT
            assert await session.login("alice", "fixture") == {"state": "ready"}
            assert sign_outs.reason() is None

    asyncio.run(scenario())


def test_each_profile_keeps_its_own_sign_out_reason(tmp_path):
    socket = tmp_path / "client.sock"
    tmp_path.chmod(0o700)
    with open_sign_outs(socket, "one") as one, open_sign_outs(socket, "two") as two:
        one.record("session_revoked")
        two.record("session_revoked")
        assert one.reason() == two.reason() == "session_revoked"
        two.clear()
        assert (one.reason(), two.reason()) == ("session_revoked", None)


def test_a_session_that_ends_without_a_reason_forgets_the_last_one(tmp_path):
    tmp_path.chmod(0o700)
    with open_sign_outs(tmp_path / "client.sock", "profile") as sign_outs:
        sign_outs.record("session_revoked")
        session = ConsoleSession(object(), None, None, sign_outs=sign_outs)
        session._end_session(None)
        assert sign_outs.reason() is None
        assert session.loopback_status() == {"state": "sign_in_required"}


def test_a_console_without_a_human_sign_in_is_not_checked():
    async def scenario():
        reader = Reader()
        reader.answer = revoked()
        async with serve_console(reader) as url:
            base, token = url.split("/#")
            headers = {"Authorization": f"Bearer {token}", "Origin": base}
            async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False) as client:
                assert (await client.get("/api/workspace")).status_code == 200
                assert (await client.post(WAKE, json={"enabled": True})).status_code == 200
        assert reader.checks == 0

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="the private listener uses a Unix socket")
def test_the_private_macos_listener_keeps_its_own_rules():
    async def scenario():
        reader = Reader()
        reader.answer = ClientError("unavailable", "offline")

        async def sign_in(_username, _password, _scope):
            return reader, None

        async with serve_console(None, sign_in=sign_in, desktop=True) as endpoint:
            url, socket = endpoint.split("\n")
            base, token = url.split("/#")
            async with httpx.AsyncClient(
                base_url=base, transport=httpx.AsyncHTTPTransport(uds=socket),
                headers={"Authorization": f"Bearer {token}", "Origin": base},
            ) as client:
                assert (await login(client)).status_code == 200
                assert (await client.get("/api/workspace")).status_code == 200
                assert (await client.post(WAKE, json={"enabled": True})).status_code == 200
                assert reader.checks == 0

    asyncio.run(scenario())
