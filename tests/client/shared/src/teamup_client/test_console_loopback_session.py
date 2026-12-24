"""The browser and Windows Console's own rules for its account session (#663)."""

import asyncio
import sys

import httpx
import pytest
from teamup_client._console import ACCOUNT_READ_SECONDS, ConsoleSession, serve_console
from teamup_client._console_cache import open_sign_outs
from teamup_client._console_data import ConsoleReader
from teamup_client._console_data import ConsoleSession as AgentSession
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


ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"
MEMBER = "93e57f02-b2d7-4145-a968-9f0b60319c71"
OTHER = "1fb1fae4-88ac-4bb8-aec1-be36cb403825"
AGENT = "9" * 64
IN_ROOM = {"session": AGENT, "room": ROOM}
SHARE = {**IN_ROOM, "expected_member": MEMBER}
# Every write that a profile with private operations disabled refuses itself.
PRIVATE_WRITES = [
    ("/api/room-share-tokens", SHARE, {"client_request_id": OTHER}),
    ("/api/room-share-tokens/revoke", SHARE, {"share_id": OTHER}),
    ("/api/room-share-tokens/redeem", SHARE, {"share_token": f"tu1.{ROOM}." + "a" * 43}),
    ("/api/room-invitations", IN_ROOM, {"member_id": OTHER, "client_request_id": "invite"}),
    ("/api/room-invitations/revoke", IN_ROOM, {"invitation_id": OTHER}),
    ("/api/child-rooms", IN_ROOM,
     {"name": "Private", "client_request_id": "nested", "visibility": "private"}),
    ("/api/room-trusted-pool/confirm", {"room": ROOM}, {"proposal_id": OTHER, "policy_revision": 1}),
    ("/api/room-trusted-pool/reject", {"room": ROOM}, {"proposal_id": OTHER}),
    ("/api/room-trusted-pool/update", {"room": ROOM}, {"policy_revision": 1}),
    ("/api/room-visibility", {"room": ROOM}, {"policy_revision": 1, "visibility": "private"}),
    ("/api/room-recover-leadership", {"room": ROOM}, {"member_id": OTHER}),
    ("/api/room-revive", {"room": ROOM}, {"member_id": OTHER}),
    ("/api/private-retention-approvals", {}, {"member_id": OTHER, "policy_digest": "digest"}),
]
PUBLIC_WRITE = ("/api/child-rooms", IN_ROOM, {"name": "Public", "client_request_id": "nested"})
PRIVATE_IDS = [path.removeprefix("/api/") for path, _, _ in PRIVATE_WRITES]


class Profile:
    """The Client behind a real Console reader, recording everything meant for the Server."""

    def __init__(self, *, secure_private):
        self.secure_private = secure_private
        self.answer = None
        self.checks = 0
        self.sent = []

    async def verify_console_account(self, *, include_session_status=False):
        assert include_session_status
        self.checks += 1
        if self.answer is not None:
            raise self.answer

    async def room_command(self, identity, method, params):
        self.sent.append(("command", method))
        return {}

    async def console_account_post(self, path, body):
        self.sent.append(("account", path))
        return {}

    async def request(self, method, path, token, *, query=None, body=None):
        self.sent.append((method, path))
        return {}

    def reader(self):
        agent = AgentSession(AGENT, "codex", "api", "member-token", 1, MEMBER)
        return ConsoleReader(lambda: (agent,), self.request, self, secure_private=lambda _: True)


def checked_console(kind, scenario, *, secure_private=False):
    """Run against a checked Console: signed in on loopback, or attached to a headless Client."""
    async def main():
        profile = Profile(secure_private=secure_private)
        reader = profile.reader()

        async def sign_in(_username, _password, _scope):
            return reader, None

        console = (
            serve_console(None, sign_in=sign_in) if kind == "signed-in"
            else serve_console(reader, account_checked=True)
        )
        async with console as url:
            base, token = url.split("/#")
            async with httpx.AsyncClient(
                base_url=base, trust_env=False, timeout=10,
                headers={"Authorization": f"Bearer {token}", "Origin": base},
            ) as client:
                if kind == "signed-in":
                    assert (await login(client)).json() == {"state": "ready"}
                await asyncio.wait_for(scenario(client, profile), 15)

    asyncio.run(main())


CHECKED = pytest.mark.parametrize("kind", ["signed-in", "headless"])


@CHECKED
@pytest.mark.parametrize("path, params, body", PRIVATE_WRITES, ids=PRIVATE_IDS)
def test_a_private_disabled_profile_refuses_private_writes_itself_while_the_server_is_away(
    kind, path, params, body,
):
    """The profile's own refusal doesn't wait for a Server that can't answer (#675)."""
    async def scenario(client, profile):
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(path, params=params, json=body)
        assert (response.status_code, response.json()) == (
            503, {"state": "private_transport_unavailable"},
        )
        # The account-session check is the only thing the Console asked the Server.
        assert (profile.checks, profile.sent) == (1, [])
        assert (await client.get("/api/login")).json() == {"state": "ready"}

    checked_console(kind, scenario)


@CHECKED
@pytest.mark.parametrize("path, params, body", PRIVATE_WRITES, ids=PRIVATE_IDS)
def test_a_revocation_comes_before_the_profiles_own_refusal(kind, path, params, body):
    async def scenario(client, profile):
        profile.answer = revoked()
        signed_out = SIGNED_OUT if kind == "signed-in" else {**SIGNED_OUT, "restore": "client_login"}
        response = await client.post(path, params=params, json=body)
        assert (response.status_code, response.json()) == (409, signed_out)
        # Known to be revoked: an outage afterwards changes nothing.
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(path, params=params, json=body)
        assert (response.status_code, response.json()) == (409, signed_out)
        assert (profile.checks, profile.sent) == (1, [])

    checked_console(kind, scenario)


@CHECKED
def test_a_private_disabled_profile_still_holds_other_writes_while_the_server_is_away(kind):
    async def scenario(client, profile):
        profile.answer = OSError("the Server is unreachable")
        path, params, body = PUBLIC_WRITE
        response = await client.post(path, params=params, json=body)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        response = await client.post(WAKE, json={"enabled": True})
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (profile.checks, profile.sent) == (2, [])

    checked_console(kind, scenario)


@CHECKED
@pytest.mark.parametrize("path, params, body", PRIVATE_WRITES, ids=PRIVATE_IDS)
def test_a_profile_with_private_operations_holds_them_while_the_server_is_away(
    kind, path, params, body,
):
    """Only a profile that refuses the write itself may answer without the Server."""
    async def scenario(client, profile):
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(path, params=params, json=body)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (profile.checks, profile.sent) == (1, [])

    checked_console(kind, scenario, secure_private=True)
