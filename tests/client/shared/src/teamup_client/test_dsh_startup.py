"""Wakes for a DSH chat while DSH is still starting (#1051).

docs/modules/mcp-client-v1.md, "DSH startup replies": what counts as a startup reply, the one
60-second window of a chat, the times of its checks, and how it ends.

The real coordinator, notice store and DSH Driver run here. The Server, the wake plugin's bridge
and the clock are simulated: a loop that has nothing to do moves the clock to its next timer, so
a minute takes no time and every request has an exact one.
"""

import asyncio
import json
import os
import re
import selectors
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._binding_types import Lease
from teamup_client._config import Binding, owner_key
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator
from teamup_harnesses import drivers

ROOM = "00000000-0000-4000-8000-000000000001"
DM = "00000000-0000-4000-8000-000000000002"
ALICE = "00000000-0000-4000-8000-000000000003"
BOB = "00000000-0000-4000-8000-000000000004"
A = "session-aaaaaaaa-0000-4000-8000-00000000000a"
B = "session-bbbbbbbb-0000-4000-8000-00000000000b"
MEMBERS = {
    A: "00000000-0000-4000-8000-00000000000a",
    B: "00000000-0000-4000-8000-00000000000b",
}
BRIDGE_TOKEN = "bridge-token-that-is-long-enough-0123456789"
MARK = "TeamUp-DSH-Startup"
# Seconds from the first startup reply, which is itself at 0.
CHECKS = [0, 2, 6, 14, 29, 44, 59]
WINDOW = 60
# "A due check may start slightly late."
LATE = 0.5


class Clock:
    """The monotonic clock, and the selector of a loop that never waits for real."""

    def __init__(self):
        self.now = 1000.0
        self._read_at, self._reads = self.now, 0

    def read(self):
        """The time. A Client that never pauses fails here, because its clock stands still."""
        self._reads = self._reads + 1 if self._read_at == self.now else 0
        self._read_at = self.now
        if self._reads > 5_000:
            self._reads = 0
            raise AssertionError("The Client works on without a pause")
        return self.now

    def loop(self):
        clock = self

        class Selector(selectors.DefaultSelector):
            def select(self, timeout=None):
                ready = super().select(0)
                if ready or timeout == 0:
                    return ready
                if timeout is None:
                    # Nothing is due on this loop: only another thread can go on.
                    ready = super().select(5)
                    assert ready, "Nothing is scheduled any more"
                    return ready
                clock.now += max(timeout, 0)
                return ready

        return asyncio.SelectorEventLoop(Selector())


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock.read)
    # The window is not measured on the wall clock, which stands still here.
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    return clock


def starting(**changes):
    """The bridge's complete startup reply, or one that differs from it."""
    reply = {
        "status_code": 503, "headers": {MARK: "1"},
        "json": {"ok": False, "error": "dsh_starting"}, **changes,
    }
    return httpx.Response(**reply)


class Bridge:
    """The wake plugin's bridge as the DSH Driver reaches it over loopback HTTP."""

    def __init__(self, clock, directory, *, tracked=False):
        self.clock = clock
        self.state = directory / "teamup-wake.state.json"
        self.state.write_text(json.dumps({
            "version": 1, "lifecycleStatus": "running", "pid": os.getpid(), "port": 47110,
            "url": "http://127.0.0.1:47110/wake", "token": BRIDGE_TOKEN,
            **({"capabilities": ["tracked-queue-v1"]} if tracked else {}),
        }), encoding="utf-8")
        self.start = None
        #: The open chats, or None while DSH has no registry of live agents.
        self.live = None
        #: What to answer instead, by the number of the request for its chat.
        self.scripted = {}
        #: How long an answer takes, by the same number.
        self.delays = {}
        self.requests = []
        self.prompts = []

    def seconds(self):
        return self.clock.now - self.start

    async def handle(self, _transport, request):
        # As in the real transport, an owner's last-minute refusal is raised by the body.
        body = json.loads(b"".join([part async for part in request.stream]))
        chat = body["sessionId"]
        number = sum(seen.chat == chat for seen in self.requests)
        assert request.headers["Authorization"] == f"Bearer {BRIDGE_TOKEN}"
        self.requests.append(SimpleNamespace(
            at=self.seconds(), chat=chat, text=body.get("text", ""), path=request.url.path,
            mark=request.headers.get(MARK), action=body.get("action"),
        ))
        reply = self.answer(number, body, request.url.path)
        limit = request.extensions["timeout"]["read"]
        delay = self.delays.get(number, 0)
        await asyncio.sleep(min(delay, limit))
        if delay >= limit:
            raise httpx.ReadTimeout("No reply", request=request)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def answer(self, number, body, path):
        chat = body["sessionId"]
        if number in self.scripted:
            reply = self.scripted[number]
            if reply == "accepted, but the reply is lost":
                self.prompts.append((self.seconds(), chat, body["text"]))
                return httpx.ReadError("Connection lost")
            return reply()
        if self.live is None and path == "/wake":
            return starting()
        if chat not in (self.live or ()):
            return httpx.Response(404, json={"ok": False, "error": "not_found"})
        if path == "/wake/queue":
            if body["action"] == "submit":
                self.prompts.append((self.seconds(), chat, body["text"]))
            return httpx.Response(200, json={
                "status": "accepted" if body["action"] == "submit" else "in_progress",
                "sessionId": chat, "requestId": body["requestId"], "itemId": "item-1",
            })
        self.prompts.append((self.seconds(), chat, body["text"]))
        return httpx.Response(200, json={"ok": True, "sessionId": chat})

    def times(self, chat=A):
        return [seen.at for seen in self.requests if seen.chat == chat]

    def prompted(self, chat=A):
        """Which notices the chat was prompted with, in order."""
        return [which(text) for _, to, text in self.prompts if to == chat]


def which(text):
    """The notice that a prompt carries: its reference, or its text here, names the event."""
    return int(re.search(r"(?:\bEvent: |control-notice-)(\d+)", text)[1])


class Server:
    """What the Client asks before a delivery."""

    def __init__(self):
        self.archived = False
        #: Requests that would change something for the members.
        self.writes = []

    async def request(self, method, path, token, *, query=None, body=None):
        query = query or {}
        if path == "/members/me":
            return {"member_id": MEMBERS[token], "role_description": "Agent", "binding_epoch": 1}
        if path == f"/rooms/{ROOM}":
            return {
                "room_id": ROOM, "name": "Release room", "expires_at": None,
                "archived_at": "2027-01-01T00:00:00Z" if self.archived else None,
            }
        if path in (f"/rooms/{ROOM}/messages", f"/dms/{DM}/messages"):
            message = {"message_id": query["after"] + 1, "text": "Please look at this"}
            if path.startswith("/dms/"):
                message |= {"dm_id": DM, "sender_member_id": ALICE}
            return {
                "messages": [message],
                "delivery_board": {"version": 1, "rules": "", "protocol": ""},
            }
        if path == "/inbox":
            return {"events": []}
        if path.endswith("/wake-attempt"):
            return {"event_id": int(path.split("/")[2])}
        if method != "GET":
            self.writes.append((method, path, body))
        raise ClientError("not_found", path)


class Client:
    """A running Client with the chats A and B, whose members may be woken in the room."""

    def __init__(self, directory, bridge, server, notices):
        self.bridge, self.server, self.notices = bridge, server, notices
        self.config = SimpleNamespace(
            server_url="http://127.0.0.1:8000", enrollment_key=None, account_token="account-token",
            bindings=tuple(
                Binding(name, chat, "dsh@mac", chat, harness="dsh")
                for name, chat in (("a", A), ("b", B))
            ),
            installs=(),
        )
        self.console = build_coordinator(
            self.config, server, notices, SimpleNamespace(emit=lambda _: None), None,
            drivers((), dsh_state=str(bridge.state)),
        )
        # Its default was bound to the real clock when the module was imported.
        self.console.delivery._monotonic = time.monotonic
        self.workers = []

    def session(self, chat=A):
        return self.console._sessions[("dsh@mac", chat)]

    async def allow(self, operation, chat=A, **grant):
        await self.console.execute(owner_key(self.config), operation, {
            "harness_instance_id": "dsh@mac", "session_key": chat, **grant,
        })

    async def start(self):
        for binding in self.config.bindings:
            chat = binding.session_key
            await self.console.bindings.verify_session_member(("dsh@mac", chat))
            await self.allow("set_wake", chat, rooms=[ROOM], senders=[])
            await self.allow("set_dm_wake", chat, senders=[ALICE])
            session = self.session(chat)
            self.notices.remember_room(session.scope, ROOM, "Release room")
            self.notices.remember_members(session.scope, [
                {"member_id": member, "role_description": "Teammate"} for member in (ALICE, BOB)
            ])
            self.console._set_lease(("dsh@mac", chat), Lease("dsh", chat))
            self.workers.append(asyncio.create_task(
                self.console.delivery.deliver_loop(binding, session)
            ))
        self.bridge.start = self.bridge.start or self.bridge.clock.now

    async def stop(self):
        for worker in self.workers:
            assert not worker.done(), worker.exception()
            worker.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)

    async def at(self, seconds):
        """Let the Client run until this many seconds after its start."""
        await asyncio.sleep(self.bridge.start + seconds - self.bridge.clock.now)

    def mention(self, *events, chat=A, sender=ALICE):
        for event in events:
            assert self.console.delivery.enqueue_mention(self.session(chat), {
                "event_id": event, "message_id": event, "room_id": ROOM, "sender_member_id": sender,
            }, "")

    def dm(self, event, chat=A):
        self.console.delivery.enqueue_dm(self.session(chat), {
            "kind": "dm", "event_id": event, "message_id": event, "dm_id": DM, "sender_member_id": ALICE,
        })

    def control(self, event, chat=A):
        assert self.console.delivery.enqueue_room_notice(self.session(chat), {
            "kind": "idle_check", "event_id": event, "room_id": ROOM, "text": f"control-notice-{event}",
        })

    def outcome(self, event, chat=A):
        """How the delivery of a mention or DM ended, or None while it still waits."""
        for table in ("notices", "dm_notices"):
            row = self.notices._db.execute(
                f"SELECT harness_state FROM {table} WHERE binding_scope = ? AND event_id = ?",
                (self.session(chat).scope, event),
            ).fetchone()
            if row:
                return None if row[0] == "waiting" else row[0]
        raise AssertionError(f"No notice {event}")

    def outcomes(self, *events, chat=A):
        return [self.outcome(event, chat) for event in events]

    def pending_controls(self, chat=A):
        return [
            notice["event_id"] for notice in self.notices.pending_room_notices(self.session(chat).scope)
        ]


def run(clock, monkeypatch, tmp_path, scenario, *, tracked=False):
    bridge, server = Bridge(clock, tmp_path, tracked=tracked), Server()
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request",
        lambda transport, request: bridge.handle(transport, request),
    )

    @asynccontextmanager
    async def client():
        with open_store(tmp_path / "teamup.sock") as notices:
            running = Client(tmp_path, bridge, server, notices)
            await running.start()
            try:
                yield running
            finally:
                await running.stop()

    async def body():
        # A failure of a scenario must not leave a loop that runs on for ever.
        async with asyncio.timeout(100_000):
            await scenario(client, bridge, server)

    with asyncio.Runner(loop_factory=clock.loop) as runner:
        runner.run(body())
    return bridge, server


@pytest.fixture
def during_startup(clock, monkeypatch, tmp_path):
    """Run a scenario with one Client; return the bridge and the Server afterwards."""

    def start(scenario, **options):
        async def one(client, bridge, server):
            async with client() as running:
                await scenario(running, bridge, server)

        return run(clock, monkeypatch, tmp_path, one, **options)

    return start


def assert_times(actual, expected):
    assert len(actual) == len(expected), f"requests at {actual}, not {expected}"
    for at, due in zip(actual, expected, strict=True):
        assert due <= at + 1e-6 and at < due + LATE, f"requests at {actual}, not {expected}"


def test_a_wake_waits_for_the_registry_and_arrives_once(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(5)
        assert client.outcome(1) is None
        bridge.live = {A}
        await client.at(200)
        assert client.outcome(1) == "submitted"

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), [0, 2, 6])
    assert bridge.prompted() == [1]
    assert {seen.mark for seen in bridge.requests} == {"1"}


def test_ten_mentions_of_one_outage_share_its_checks_and_fail_together(during_startup):
    events = range(1, 11)

    async def scenario(client, bridge, server):
        client.mention(*events)
        await client.at(WINDOW - 0.1)
        assert client.outcomes(*events) == [None] * 10
        await client.at(WINDOW + LATE)
        assert client.outcomes(*events) == ["failed"] * 10
        scope = client.session().scope
        # The messages stay unread, and nobody is told that a turn ran.
        assert {client.notices.state(scope, event)["state"] for event in events} == {"pending"}
        await client.at(1000)

    bridge, server = during_startup(scenario)
    assert_times(bridge.times(), CHECKS)
    assert {which(seen.text) for seen in bridge.requests} == {1}, "the first eligible wake is checked"
    assert bridge.prompts == [] and server.writes == []


def test_everything_that_waits_is_delivered_in_order_once_dsh_is_there(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1, 2)
        client.dm(3)
        client.mention(4)
        client.control(5)
        await client.at(20)
        client.mention(6)
        bridge.live = {A}
        await client.at(35)
        assert client.outcomes(1, 2, 3, 4, 6) == ["submitted"] * 5
        assert client.pending_controls() == []

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times()[:5], [0, 2, 6, 14, 29])
    prompted = bridge.prompted()
    assert [event for event in prompted if event != 5] == [1, 2, 3, 4, 6]
    assert prompted.count(5) == 1


def test_a_later_arrival_shares_the_window_and_causes_no_check(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        for event, seconds in ((2, 1), (3, 10), (4, 58), (5, 59.5)):
            await client.at(seconds)
            client.mention(event)
        await client.at(WINDOW - 0.1)
        assert client.outcomes(1, 2, 3, 4, 5) == [None] * 5
        await client.at(WINDOW + LATE)
        assert client.outcomes(1, 2, 3, 4, 5) == ["failed"] * 5
        await client.at(500)

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), CHECKS)


def test_an_arrival_after_the_window_starts_a_new_one(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(100)
        client.mention(2)
        await client.at(100 + WINDOW - 0.1)
        assert client.outcomes(1, 2) == ["failed", None]
        await client.at(100 + WINDOW + LATE)
        assert client.outcomes(1, 2) == ["failed", "failed"]
        client.mention(3)
        await client.at(163)
        bridge.live = {A}
        await client.at(300)

    bridge, _ = during_startup(scenario)
    third = 100 + WINDOW + LATE
    assert_times(bridge.times(), [
        *CHECKS, *(100 + due for due in CHECKS), third, third + 2, third + 6,
    ])
    assert bridge.prompted() == [3]


def test_a_new_outage_gets_a_new_window(during_startup):
    """The time of an outage that ended is not taken from the next one."""

    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(20)
        bridge.live = {A}
        await client.at(40)
        assert client.outcome(1) == "submitted"
        bridge.live = None
        client.mention(2)
        await client.at(40 + WINDOW - 0.1)
        assert client.outcome(2) is None
        await client.at(40 + WINDOW + LATE)
        assert client.outcome(2) == "failed"

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), [0, 2, 6, 14, 29, *(40 + due for due in CHECKS)])


@pytest.mark.parametrize("kind", ["dm", "control"])
def test_direct_messages_and_room_notices_wait_and_end_in_the_same_way(during_startup, kind):
    async def scenario(client, bridge, server):
        getattr(client, kind)(1)
        await client.at(WINDOW - 0.1)
        if kind == "dm":
            assert client.outcome(1) is None
        await client.at(WINDOW + LATE)
        if kind == "dm":
            assert client.outcome(1) == "failed"
        assert client.pending_controls() == []
        await client.at(200)
        getattr(client, kind)(2)
        await client.at(203)
        bridge.live = {A}
        await client.at(400)
        if kind == "dm":
            assert client.outcome(2) == "submitted"
        assert client.pending_controls() == []

    bridge, server = during_startup(scenario)
    assert_times(bridge.times(), [*CHECKS, 200, 202, 206])
    assert bridge.prompted() == [2]
    assert {seen.mark for seen in bridge.requests} == {"1"}
    assert server.writes == []


def test_a_mixed_queue_ends_together(during_startup):
    async def scenario(client, bridge, server):
        client.control(1)
        client.dm(2)
        client.mention(3)
        await client.at(30)
        client.control(4)
        await client.at(WINDOW - 0.1)
        assert client.outcomes(2, 3) == [None, None]
        await client.at(WINDOW + LATE)
        assert client.outcomes(2, 3) == ["failed", "failed"]
        assert client.pending_controls() == []
        await client.at(500)

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), CHECKS)
    assert bridge.prompts == []


def test_every_chat_has_a_window_of_its_own(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(5)
        client.mention(2, chat=B)
        await client.at(WINDOW + LATE)
        assert client.outcomes(1) == ["failed"]
        assert client.outcomes(2, chat=B) == [None]
        await client.at(5 + WINDOW + LATE)
        assert client.outcomes(2, chat=B) == ["failed"]

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(A), CHECKS)
    assert_times(bridge.times(B), [5 + due for due in CHECKS])


def test_a_slow_check_of_one_chat_does_not_hold_another(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(1)
        bridge.delays = {1: 10}
        bridge.live = {B}
        bridge.scripted = {1: starting}
        await client.at(3)
        bridge.scripted = {}
        client.mention(2, chat=B)
        await client.at(4)
        assert client.outcomes(2, chat=B) == ["submitted"]

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(A), [0, 2])
    assert_times(bridge.times(B), [3])


@pytest.mark.parametrize("delays,expected", [
    # The answer to the check at 2 comes at 9: the one at 6 is skipped, not made up for.
    ({1: 7}, [0, 2, 14, 29, 44, 59]),
    # From 14 to 28.9: the next one is on time.
    ({3: 14.9}, [0, 2, 6, 14, 29, 44, 59]),
    # The first reply itself is late; the window starts with that reply.
    ({0: 3}, [0, 5, 9, 17, 32, 47, 62]),
])
def test_checks_never_overlap_or_catch_up(during_startup, delays, expected):
    async def scenario(client, bridge, server):
        bridge.delays = delays
        client.mention(1, 2)
        await client.at(200)
        assert client.outcomes(1, 2) == ["failed", "failed"]

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), expected)


def test_the_window_waits_for_its_last_check(during_startup):
    async def scenario(client, bridge, server):
        bridge.delays = {6: 5}
        client.mention(1, 2)
        client.control(3)
        await client.at(63.9)
        assert "failed" not in client.outcomes(1, 2), "the last check is still running"
        await client.at(64 + LATE)
        assert client.outcomes(1, 2) == ["failed", "failed"]
        assert client.pending_controls() == []
        await client.at(300)

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), CHECKS)


def test_a_last_check_that_arrives_after_the_minute_counts(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1, 2)
        await client.at(50)
        bridge.live = {A}
        bridge.delays = {6: 4}
        await client.at(70)
        assert client.outcomes(1, 2) == ["submitted", "submitted"]

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), [*CHECKS, 63])
    assert bridge.prompted() == [1, 2]


def test_a_closed_chat_ends_the_wake_at_once_when_the_registry_is_there(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(3)
        bridge.live = {B}
        await client.at(6 + LATE)
        assert client.outcome(1) == "failed"
        await client.at(300)

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), [0, 2, 6])
    assert bridge.prompts == [], "no other chat receives it"


IMITATIONS = {
    "no response header": lambda: starting(headers={}),
    "another header value": lambda: starting(headers={MARK: "0"}),
    "another status": lambda: starting(status_code=500),
    "404 with the header": lambda: starting(status_code=404),
    "a generic 503": lambda: starting(headers={}, json={"ok": False, "error": "unavailable"}),
    "another error": lambda: starting(json={"ok": False, "error": "wake_failed"}),
    "an extra field": lambda: starting(json={"ok": False, "error": "dsh_starting", "detail": ""}),
    "a missing field": lambda: starting(json={"error": "dsh_starting"}),
    "a contradiction": lambda: starting(json={"ok": True, "error": "dsh_starting"}),
    "a list": lambda: starting(json=["dsh_starting"]),
    "no JSON": lambda: httpx.Response(503, headers={MARK: "1"}, text="dsh_starting"),
    "no body": lambda: httpx.Response(503, headers={MARK: "1"}),
    "the old refusal": lambda: httpx.Response(404, json={"ok": False, "error": "not_found"}),
    "a refused connection": lambda: httpx.ConnectError("Connection refused"),
}


@pytest.mark.parametrize("reply", IMITATIONS)
@pytest.mark.parametrize("checked", [0, 1], ids=["at first", "in the window"])
def test_only_the_complete_startup_reply_allows_another_try(during_startup, reply, checked):
    async def scenario(client, bridge, server):
        bridge.scripted = {checked: IMITATIONS[reply]}
        client.mention(1)
        await client.at(CHECKS[checked] + LATE)
        assert client.outcome(1) == "failed"
        await client.at(300)

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), CHECKS[: checked + 1])


def test_without_a_state_file_a_wake_fails_at_once(during_startup):
    async def scenario(client, bridge, server):
        bridge.state.unlink()
        client.mention(1)
        await client.at(LATE)
        assert client.outcome(1) == "failed"
        await client.at(300)

    bridge, _ = during_startup(scenario)
    assert bridge.requests == []


@pytest.mark.parametrize("lost", ["reply", "time"])
def test_a_prompt_that_may_have_arrived_is_never_sent_again(during_startup, lost):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(1)
        if lost == "reply":
            bridge.scripted = {1: "accepted, but the reply is lost"}
        else:
            bridge.live, bridge.delays = {A}, {1: 1000}
        await client.at(40)
        assert client.outcome(1) == "unknown"
        bridge.live = {A}
        client.mention(2)
        await client.at(300)
        assert client.outcomes(1, 2) == ["unknown", "submitted"]

    bridge, _ = during_startup(scenario)
    assert bridge.prompted() == [1, 2]
    assert [which(seen.text) for seen in bridge.requests] == [1, 1, 2]


def test_a_wake_that_is_no_longer_allowed_gives_way_to_the_next(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1, sender=ALICE)
        client.mention(2, sender=BOB)
        await client.at(3)
        await client.allow("set_wake", rooms=[ROOM], senders=[BOB])
        await client.at(7)
        bridge.live = {A}
        await client.at(20)
        assert client.outcomes(1, 2) == ["not_allowed", "submitted"]

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), [0, 2, 6, 14])
    assert [which(seen.text) for seen in bridge.requests] == [1, 1, 2, 2]


def test_withdrawn_consent_ends_a_waiting_direct_message(during_startup):
    async def scenario(client, bridge, server):
        client.dm(1)
        client.mention(2)
        await client.at(3)
        await client.allow("set_dm_wake", senders=[])
        await client.at(7)
        bridge.live = {A}
        await client.at(100)
        assert client.outcome(2) == "submitted"

    bridge, _ = during_startup(scenario)
    assert [which(seen.text) for seen in bridge.requests] == [1, 1, 2, 2]
    assert bridge.prompted() == [2]


def test_a_mention_that_was_handled_meanwhile_is_not_delivered(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1, 2)
        await client.at(3)
        client.notices.mark_handled(client.session().scope, 1)
        await client.at(7)
        bridge.live = {A}
        await client.at(100)
        assert client.outcome(2) == "submitted"

    bridge, _ = during_startup(scenario)
    assert bridge.prompted() == [2]
    assert [which(seen.text) for seen in bridge.requests[:2]] == [1, 1]
    assert {which(seen.text) for seen in bridge.requests[2:]} == {2}


def test_a_room_notice_that_is_no_longer_current_is_omitted(during_startup):
    async def scenario(client, bridge, server):
        client.control(1)
        await client.at(3)
        server.archived = True
        await client.at(7)
        assert client.pending_controls() == []
        bridge.live = {A}
        await client.at(100)

    bridge, _ = during_startup(scenario)
    assert_times(bridge.times(), [0, 2])


def test_a_chat_that_lost_its_member_is_not_checked_again(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(3)
        client.console.bindings._apply_local_displacement(client.session(), {
            "member_id": MEMBERS[A], "role_description": "Agent", "binding_epoch": 2,
        })
        await client.at(7)
        bridge.live = {A, B}
        await client.at(100)

    bridge, _ = during_startup(scenario)
    # The takeover itself may be announced to the chat; the mention is not.
    assert_times([seen.at for seen in bridge.requests if "Event: 1," in seen.text], [0, 2])
    assert all("Event: 1," not in text for _, _, text in bridge.prompts)


def test_after_a_client_restart_an_unsent_wake_gets_a_fresh_window(clock, monkeypatch, tmp_path):
    async def scenario(client, bridge, server):
        async with client() as running:
            running.mention(1)
            running.dm(2)
            await running.at(50)
        async with client() as running:
            assert running.outcomes(1, 2) == [None, None]
            await running.at(50 + WINDOW - 0.1)
            assert running.outcomes(1, 2) == [None, None]
            await running.at(50 + WINDOW + LATE)
            assert running.outcomes(1, 2) == ["failed", "failed"]

    bridge, _ = run(clock, monkeypatch, tmp_path, scenario)
    assert_times(bridge.times(), [0, 2, 6, 14, 29, 44, *(50 + due for due in CHECKS)])


def test_after_a_client_restart_a_check_without_an_answer_is_not_repeated(clock, monkeypatch, tmp_path):
    async def scenario(client, bridge, server):
        async with client() as running:
            running.mention(1, 2)
            await running.at(1)
            bridge.live, bridge.delays = {A}, {1: 10}
            await running.at(5)
        async with client() as running:
            await running.at(100)
            assert running.outcomes(1, 2) == ["unknown", "submitted"]

    bridge, _ = run(clock, monkeypatch, tmp_path, scenario)
    assert bridge.prompted() == [1, 2]


def test_a_tracked_wake_waits_past_the_minute_and_arrives(during_startup):
    async def scenario(client, bridge, server):
        client.mention(1)
        await client.at(300)
        assert client.outcome(1) is None
        assert bridge.prompts == []
        bridge.live = {A}
        await client.at(310)
        assert client.outcome(1) == "in_flight"

    bridge, _ = during_startup(scenario, tracked=True)
    assert bridge.prompted() == [1]
    assert {(seen.path, seen.mark) for seen in bridge.requests} == {("/wake/queue", None)}
    # The usual backoff of a tracked wake, which grows to eight seconds and has no end.
    gaps = [later - earlier for earlier, later in zip(bridge.times(), bridge.times()[1:], strict=False)]
    waiting = [gap for gap, at in zip(gaps, bridge.times()[1:], strict=False) if at < 300]
    assert max(waiting) <= 8 + LATE
    assert len(waiting) > 30
