"""The browser and Windows Console's own rules for its account session (#663)."""

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
import pytest
from teamup_client import _console
from teamup_client._console import ACCOUNT_READ_SECONDS, ConsoleSession, serve_console
from teamup_client._console_cache import open_console_cache, open_sign_outs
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
    ("/api/room-invitations/accept", IN_ROOM, {"invitation_id": OTHER}),
    ("/api/child-rooms", IN_ROOM,
     {"name": "Private", "client_request_id": "nested", "visibility": "private"}),
    ("/api/room-trusted-pool/confirm", {"room": ROOM}, {"proposal_id": OTHER, "policy_revision": 1}),
    ("/api/room-trusted-pool/reject", {"room": ROOM}, {"proposal_id": OTHER}),
    ("/api/room-trusted-pool/update", {"room": ROOM}, {"policy_revision": 1}),
    ("/api/room-visibility", {"room": ROOM}, {"policy_revision": 1, "visibility": "private"}),
    ("/api/room-recover-leadership", {"room": ROOM}, {"member_id": OTHER}),
    ("/api/room-revive", {"room": ROOM}, {"member_id": OTHER}),
    ("/api/hidden-rooms", {"session": AGENT}, {"name": "Quiet work", "visible_to": []}),
    ("/api/room-visible-to/grant", {"room": ROOM}, {"username": "bob"}),
    ("/api/room-visible-to/revoke", {"room": ROOM}, {"username": "bob"}),
    ("/api/private-retention-approvals", {}, {"member_id": OTHER, "policy_digest": "digest"}),
]
PUBLIC_WRITE = ("/api/child-rooms", IN_ROOM, {"name": "Public", "client_request_id": "nested"})
PRIVATE_IDS = [path.removeprefix("/api/") for path, _, _ in PRIVATE_WRITES]


UNSET = object()


class Profile:
    """The Client behind a real Console reader, recording everything meant for the Server."""

    def __init__(self, *, secure_private):
        if secure_private is not UNSET:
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

    async def console_create_hidden_room(self, identity, params):
        self.sent.append(("command", "create_room"))
        return {}

    async def console_change_visible_to(self, room, username, *, revoke):
        self.sent.append(("account", "revoke" if revoke else "grant"))
        return {}

    async def request(self, method, path, token, *, query=None, body=None):
        self.sent.append((method, path))
        return {}

    def reader(self):
        agent = AgentSession(AGENT, "codex", "api", "member-token", 1, MEMBER)
        return ConsoleReader(lambda: (agent,), self.request, self, secure_private=lambda _: True)


@asynccontextmanager
async def listeners(console):
    """The TCP client of a Console and, where it has one, its private Unix socket client."""
    async with console as endpoint:
        url, *socket = endpoint.split("\n")
        base, token = url.split("/#")
        options = {
            "base_url": base, "trust_env": False, "timeout": 10,
            "headers": {"Authorization": f"Bearer {token}", "Origin": base},
        }
        async with AsyncExitStack() as clients:
            tcp = await clients.enter_async_context(httpx.AsyncClient(**options))
            private = await clients.enter_async_context(httpx.AsyncClient(
                **options, transport=httpx.AsyncHTTPTransport(uds=socket[0]),
            )) if socket else None
            yield tcp, private


@asynccontextmanager
async def headless_listeners(reader):
    """Both listeners of a Console attached to a headless Client, on every platform.

    The private listener is the TCP handler given `loopback_host`, served on a
    Unix socket where there is one. Here it is served over TCP instead, so its
    request handling is exercised on Windows too; the real socket has its own test.
    """
    session = ConsoleSession(reader, None, None, account_checked=True)
    host = None

    async with serve_console(reader, session=session) as url, AsyncExitStack() as stack:
        base, token = url.split("/#")
        loop = asyncio.get_running_loop()

        def private_handler(*args, **kwargs):
            return _console.Handler(
                *args, loop=loop, session=session, secret=f"Bearer {token}".encode(),
                loopback_host=host, **kwargs,
            )

        server = _console._BrowserListener(("127.0.0.1", 0), private_handler)
        host = f"127.0.0.1:{server.server_port}"
        await stack.enter_async_context(_console._running_listener(server))
        clients = [
            await stack.enter_async_context(httpx.AsyncClient(
                base_url=origin, trust_env=False, timeout=10,
                headers={"Authorization": f"Bearer {token}", "Origin": origin},
            ))
            for origin in (base, f"http://{host}")
        ]
        yield clients


def checked_console(kind, scenario, *, secure_private=False):
    """Run against one listener of a checked Console.

    `signed-in` is a browser or Windows Console, `headless` the TCP listener of a
    Console attached to a headless Client and `headless private` that Console's
    private listener, which the macOS app uses.
    """
    async def main():
        profile = Profile(secure_private=secure_private)
        reader = profile.reader()

        async def sign_in(_username, _password, _scope):
            return reader, None

        if kind == "signed-in":
            async with listeners(serve_console(None, sign_in=sign_in)) as (client, _):
                assert (await login(client)).json() == {"state": "ready"}
                await asyncio.wait_for(scenario(client, profile), 15)
        else:
            async with headless_listeners(reader) as (tcp, private):
                client = private if kind == "headless private" else tcp
                await asyncio.wait_for(scenario(client, profile), 15)

    asyncio.run(main())


CHECKED = pytest.mark.parametrize("kind", ["signed-in", "headless", "headless private"])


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
        assert (await client.get("/api/login")).json()["state"] == "ready"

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


@CHECKED
@pytest.mark.parametrize("path, params, body", PRIVATE_WRITES[:3], ids=PRIVATE_IDS[:3])
def test_a_profile_that_does_not_say_refuses_shares_itself_and_nothing_else(
    kind, path, params, body,
):
    """Shares need the profile flag to be present and true; other private writes don't."""
    async def scenario(client, profile):
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(path, params=params, json=body)
        assert (response.status_code, response.json()) == (
            503, {"state": "private_transport_unavailable"},
        )
        path_, params_, body_ = PRIVATE_WRITES[3]
        response = await client.post(path_, params=params_, json=body_)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (profile.checks, profile.sent) == (2, [])

    checked_console(kind, scenario, secure_private=UNSET)


class Stored(Reader):
    """A reader with room data and a notice that only a live sign-in may see."""

    async def room(self, identity, room_id, before, *, after=None, limit=None, scope=None):
        return {"state": "ready", "messages": [{"message_id": 1, "text": "Protected"}]}

    async def maintenance_notice(self):
        return {"state": "ready", "notice": "Protected notice"}


ROOM_PAGE = {"session": "primary", "room": ROOM}
RESTORE = {**SIGNED_OUT, "restore": "client_login"}


def headless(scenario):
    """Both listeners of a Console attached to a headless Client."""
    async def main():
        stored = Stored()
        async with headless_listeners(stored) as (tcp, private):
            await asyncio.wait_for(scenario(tcp, private, stored), 15)

    asyncio.run(main())


def test_the_session_decides_which_listener_is_checked(tmp_path):
    """Each Console kind in client-console.md's table, for both of its listeners."""
    async def scenario():
        async def sign_in(_username, _password, _scope):
            return Reader(), None

        with open_console_cache(tmp_path / "client.sock") as cache:
            kinds = {
                "browser sign-in": ConsoleSession(None, sign_in, None),
                "desktop sign-in with an offline cache": ConsoleSession(None, sign_in, "a" * 64, cache),
                "headless with an account token": ConsoleSession(
                    Reader(), None, None, account_checked=True,
                ),
                "enrollment key": ConsoleSession(Reader(), None, None),
            }
            checked = {
                name: (session.checks_listener(private=False), session.checks_listener(private=True))
                for name, session in kinds.items()
            }
            for session in kinds.values():
                await session.close()
        assert checked == {
            "browser sign-in": (True, False),
            "desktop sign-in with an offline cache": (True, False),
            "headless with an account token": (True, True),
            "enrollment key": (False, False),
        }

    asyncio.run(scenario())


@pytest.mark.skipif(
    sys.platform == "win32", reason="the private Unix-socket listener is not served on Windows",
)
def test_the_unix_socket_of_a_headless_console_is_its_checked_private_listener():
    """The listener `serve_console` really opens on the socket is the checked one (#675)."""
    async def scenario():
        reader = Stored()
        reader.answer = revoked()
        console = serve_console(reader, account_checked=True, desktop=True)
        async with listeners(console) as (_tcp, socket):
            assert (await socket.get("/api/login")).json() == {"state": "ready", "remember_scope": None}
            response = await socket.get("/api/room", params=ROOM_PAGE)
            assert (response.status_code, response.json()) == (409, RESTORE)
            response = await socket.post(WAKE, json={"enabled": False})
            assert (response.status_code, response.json()) == (409, RESTORE)
            assert (await socket.get("/api/login")).json() == {**RESTORE, "remember_scope": None}
            assert reader.checks == 1 and reader.writes == []

    asyncio.run(scenario())


@pytest.mark.parametrize("first", ["/api/room", "/api/maintenance-notice", WAKE])
def test_the_private_listener_of_a_headless_console_asks_the_server_too(first):
    """The macOS app reads and acts over this listener, so it is checked as well (#675)."""
    async def scenario(_tcp, private, reader):
        reader.answer = revoked()
        # Nothing was detected yet, and nothing is asked on TCP at any point.
        assert (await private.get("/api/login")).json()["state"] == "ready"
        if first == WAKE:
            response = await private.post(WAKE, json={"enabled": False})
        else:
            response = await private.get(first, params=ROOM_PAGE if first == "/api/room" else None)
        assert (response.status_code, response.json()) == (409, RESTORE)
        assert reader.checks == 1 and reader.writes == []
        # Once known, every route on the socket says why and how to restore.
        status = await private.get("/api/login")
        assert status.status_code == 200
        assert status.json() == {**RESTORE, "remember_scope": None}
        for response in (
            await private.get("/api/workspace"),
            await private.get("/api/room", params=ROOM_PAGE),
            await private.get("/api/maintenance-notice"),
            await private.post(WAKE, json={"enabled": False}),
            await private.post("/api/admin/session"),
        ):
            assert (response.status_code, response.json()) == (409, RESTORE)
            assert "Protected" not in response.text
        # This Console cannot sign in: the page needs the restore steps, not a form.
        signed_in = await login(private)
        assert (signed_in.status_code, signed_in.json()) == (503, {"state": "unavailable"})
        assert reader.checks == 1 and reader.writes == []

    headless(scenario)


def test_the_private_listener_of_a_headless_console_holds_writes_while_the_server_is_away():
    async def scenario(_tcp, private, reader):
        reader.answer = OSError("the Server is unreachable")
        assert (await private.get("/api/login")).json()["state"] == "ready"
        assert (await private.get("/api/workspace")).status_code == 200
        response = await private.post(WAKE, json={"enabled": True})
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (await private.post(WAKE, json={"enabled": False})).status_code == 200
        assert reader.writes == [False]
        # One shared check for the read, and one for each write.
        assert reader.checks == 3

    headless(scenario)


def test_both_listeners_of_a_headless_console_share_one_sign_out():
    async def scenario(tcp, private, reader):
        assert (await private.get("/api/room", params=ROOM_PAGE)).status_code == 200
        reader.answer = revoked()
        response = await tcp.post(WAKE, json={"enabled": True})
        assert (response.status_code, response.json()) == (409, RESTORE)
        response = await private.get("/api/room", params=ROOM_PAGE)
        assert (response.status_code, response.json()) == (409, RESTORE)
        assert (await tcp.get("/api/login")).json() == RESTORE

    headless(scenario)


@pytest.mark.parametrize("kind", ["signed-in", "headless"])
def test_a_maintenance_notice_waits_for_the_check_and_signs_out_with_the_same_body(kind):
    async def scenario():
        reader = Stored()

        async def sign_in(_username, _password, _scope):
            return reader, None

        console = (
            serve_console(None, sign_in=sign_in) if kind == "signed-in"
            else serve_console(reader, account_checked=True)
        )
        signed_out = SIGNED_OUT if kind == "signed-in" else RESTORE
        async with listeners(console) as (client, _):
            if kind == "signed-in":
                assert (await login(client)).json() == {"state": "ready"}
            notice = await client.get("/api/maintenance-notice")
            assert (notice.status_code, notice.json()["notice"]) == (200, "Protected notice")
            assert reader.checks == 1
            # A read within five seconds shares that check; a write asks again.
            reader.answer = revoked()
            assert (await client.post(WAKE, json={"enabled": True})).json() == signed_out
            notice = await client.get("/api/maintenance-notice")
            assert (notice.status_code, notice.json()) == (409, signed_out)

    asyncio.run(scenario())


def test_a_revoked_maintenance_notice_is_never_served():
    async def scenario():
        reader = Stored()
        reader.answer = revoked()
        async with listeners(serve_console(reader, account_checked=True)) as (client, _):
            notice = await client.get("/api/maintenance-notice")
            assert (notice.status_code, notice.json()) == (409, RESTORE)
            assert reader.checks == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("path, params, body", PRIVATE_WRITES, ids=PRIVATE_IDS)
def test_an_offline_cache_does_not_answer_for_a_write_the_profile_refuses(
    tmp_path, path, params, body,
):
    """The answer order is the same on a checked Console that keeps an offline cache."""
    async def scenario():
        profile = Profile(secure_private=False)
        reader = profile.reader()
        scope = "a" * 64

        async def sign_in(_username, _password, _scope):
            return reader, scope, "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock") as cache:
            console = serve_console(None, sign_in=sign_in, remember_scope=scope, offline_cache=cache)
            async with listeners(console) as (client, _):
                assert (await login(client)).json() == {"state": "ready"}
                profile.answer = OSError("the Server is unreachable")
                response = await client.post(path, params=params, json=body)
                assert (response.status_code, response.json()) == (
                    503, {"state": "private_transport_unavailable"},
                )
                assert profile.sent == []
                profile.answer = revoked()
                response = await client.post(path, params=params, json=body)
                assert (response.status_code, response.json()) == (409, SIGNED_OUT)
                assert profile.sent == []

    asyncio.run(scenario())


def test_an_offline_cache_still_answers_for_an_ordinary_write(tmp_path):
    """Only a write the profile refuses itself goes around the cache."""
    async def scenario():
        profile = Profile(secure_private=False)
        reader = profile.reader()
        scope = "a" * 64

        async def sign_in(_username, _password, _scope):
            return reader, scope, "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock") as cache:
            console = serve_console(None, sign_in=sign_in, remember_scope=scope, offline_cache=cache)
            async with listeners(console) as (client, _):
                assert (await login(client)).json() == {"state": "ready"}
                # The Server answers the check, but the Console's connection is not live yet.
                path, params, body = PUBLIC_WRITE
                response = await client.post(path, params=params, json=body)
                assert (response.status_code, response.json()) == (409, {"state": "offline"})
                assert (profile.checks, profile.sent) == (1, [])

    asyncio.run(scenario())


ACCEPT = "/api/room-invitations/accept"
TOKEN = "legacy-invitation-token"
NAMED = [{"invitation_id": OTHER}, {"invitation_token": TOKEN},
         {"invitation_id": OTHER, "invitation_token": TOKEN}]
NAMED_IDS = ["id", "token", "id and token"]


class Accepting(Reader):
    """A reader that records each invitation the Console asks it to accept."""

    def __init__(self):
        super().__init__()
        self.accepted = []

    def private_operations_disabled(self, *, explicit=False):
        return False

    async def accept_room_invitation(self, identity, room_id, body):
        self.accepted.append((identity, room_id, body))
        return {"state": "ready", "room_id": room_id}


def accepting(scenario):
    """Each listener of a Console attached to a headless Client, with its own reader."""
    async def main():
        for index in range(2):
            reader = Accepting()
            async with headless_listeners(reader) as clients:
                await asyncio.wait_for(scenario(clients[index], reader), 15)

    asyncio.run(main())


@pytest.mark.parametrize("named", NAMED, ids=NAMED_IDS)
def test_accepting_a_named_invitation_reaches_the_reader(named):
    """The page names the invitation by ID; an older invitation may carry a token (#751)."""
    async def scenario(client, reader):
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (200, {"state": "ready", "room_id": ROOM})
        assert reader.accepted == [(AGENT, ROOM, named)]

    accepting(scenario)


def test_accepting_without_naming_an_invitation_still_reaches_the_reader():
    async def scenario(client, reader):
        assert (await client.post(ACCEPT, params=IN_ROOM)).status_code == 200
        assert (await client.post(ACCEPT, params=IN_ROOM, json={})).status_code == 200
        assert reader.accepted == [(AGENT, ROOM, {}), (AGENT, ROOM, {})]
        # Named and unnamed requests are told apart by the body alone.
        assert (await client.post(ACCEPT, params=IN_ROOM, json=NAMED[0])).status_code == 200
        assert reader.accepted[2:] == [(AGENT, ROOM, NAMED[0])]

    accepting(scenario)


@pytest.mark.parametrize("request_", [
    {"json": {"invitation_id": "not-a-uuid"}},
    {"json": {"invitation_id": None}},
    {"json": {"invitation_token": ""}},
    {"json": {"invitation_token": " \t"}},
    {"json": {"invitation_token": "t" * 257}},
    {"json": {"invitation_token": 7}},
    {"json": {"invitation_id": OTHER, "room_id": ROOM}},
    {"json": [OTHER]},
    {"content": b"{", "headers": {"Content-Type": "application/json"}},
    {"content": b'{"invitation_id": "%s"}' % OTHER.encode(), "headers": {"Content-Type": "text/plain"}},
    {"json": {"invitation_id": OTHER}, "params": {**IN_ROOM, "member": MEMBER}},
    {"json": {"invitation_id": OTHER}, "params": {"session": AGENT}},
], ids=[
    "id not a uuid", "null id", "empty token", "blank token", "long token", "token not a string",
    "unknown field", "not an object", "not json", "not declared as json",
    "unknown query", "no room",
])
def test_a_malformed_accept_is_refused_and_a_well_formed_one_is_not(request_):
    async def scenario(client, reader):
        response = await client.post(ACCEPT, **{"params": IN_ROOM, **request_})
        assert (response.status_code, response.json()) == (400, {"state": "invalid_request"})
        assert (reader.accepted, reader.checks) == ([], 0)
        # The refusal is about that request's shape, not the route.
        assert (await client.post(ACCEPT, params=IN_ROOM, json=NAMED[0])).status_code == 200
        assert reader.accepted == [(AGENT, ROOM, NAMED[0])]

    accepting(scenario)


@CHECKED
@pytest.mark.parametrize("named", NAMED, ids=NAMED_IDS)
def test_a_named_accept_follows_the_answer_order_of_a_checked_write(kind, named):
    """Rule 2 covers an accept that names its invitation, by ID or by token (#751)."""
    async def away(client, profile):
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (
            503, {"state": "private_transport_unavailable"},
        )
        # An accept that names nothing is an ordinary write: it waits for the Server.
        response = await client.post(ACCEPT, params=IN_ROOM)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (profile.checks, profile.sent) == (2, [])

    async def held(client, profile):
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (profile.checks, profile.sent) == (1, [])

    async def revoked_first(client, profile):
        profile.answer = revoked()
        signed_out = SIGNED_OUT if kind == "signed-in" else {**SIGNED_OUT, "restore": "client_login"}
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (409, signed_out)
        assert (profile.checks, profile.sent) == (1, [])

    checked_console(kind, away)
    checked_console(kind, held, secure_private=True)
    checked_console(kind, revoked_first)


@CHECKED
@pytest.mark.parametrize("named", NAMED, ids=NAMED_IDS)
def test_a_profile_that_does_not_say_holds_a_named_accept_like_any_invitation_write(kind, named):
    """Only shares need the profile flag to be present; a missing flag refuses no accept."""
    async def scenario(client, profile):
        profile.answer = OSError("the Server is unreachable")
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (503, {"state": "unavailable"})
        assert (profile.checks, profile.sent) == (1, [])

    checked_console(kind, scenario, secure_private=UNSET)


@CHECKED
@pytest.mark.parametrize("named", NAMED, ids=NAMED_IDS)
def test_a_named_accept_runs_once_the_check_is_answered(kind, named):
    async def refused(client, profile):
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (
            503, {"state": "private_transport_unavailable"},
        )
        assert (profile.checks, profile.sent) == (1, [])

    async def sent(client, profile):
        response = await client.post(ACCEPT, params=IN_ROOM, json=named)
        assert (response.status_code, response.json()) == (200, {"state": "ready"})
        assert (profile.checks, profile.sent) == (1, [("command", "join_room")])

    checked_console(kind, refused)
    checked_console(kind, sent, secure_private=True)
