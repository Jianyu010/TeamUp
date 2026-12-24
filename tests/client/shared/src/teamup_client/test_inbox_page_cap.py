"""One Native inbox drain is read in bounded slices (#578).

See docs/modules/communication.md, "Native specialization". Every scenario is
bounded by a timeout, a finite backlog or a page fuse, so a drain that never
yields fails the test instead of hanging the run.
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_client import _inbox
from teamup_client._catch_up import Contact
from teamup_client._inbox import InboxWatcher
from teamup_client._upstream import unavailable
from teamup_client.communication import Change, Page, Signal
from teamup_client.ipc import ClientError
from teamup_client.providers.native import NativeInbox

ROOMS = (
    "247629c4-8e54-4d0e-8b25-7a8c43bf85b2",
    "5b0f4c5e-0c0b-4f0e-9d53-6f0f3f0f5a11",
    "9a1d0c52-33f1-4c6e-8f4a-0f6a1f1f7c22",
)
DM = "c3f6a0c1-7a55-4b3e-9a0c-2d5b1d0c9e33"
AUTHOR = "2f47cb81-36dc-42eb-8736-8f51a303455a"
PAGE = 100  # The Native reader's page size.
NOW = 1_800_000_000.0

# The contract is the one place that states the bound; the scenarios follow it.
_CONTRACT = Path(__file__).parents[5] / "docs" / "modules" / "communication.md"
_BOUND = re.search(
    r"slices of at most (\d+) pages, which is ([\d,]+) events",
    _CONTRACT.read_text(encoding="utf-8"),
)
assert _BOUND is not None, "the contract no longer states the slice bound"
CAP = int(_BOUND[1])


def _message(event_id, room, kind="message"):
    message = {"message_id": event_id, "sender_member_id": AUTHOR, "text": "t", "room_id": room}
    return {"event_id": event_id, "kind": kind, "message": message}


def _event(event_id, index):
    if index % 211 == 0:
        kind, place = "dm", {"dm_id": DM}
    else:
        kind = "mention" if index % 97 == 0 else "message"
        place = {"room_id": ROOMS[index % len(ROOMS)]}
    message = {"message_id": index, "sender_member_id": AUTHOR, "text": f"text {index}", **place}
    return {"event_id": event_id, "kind": kind, "message": message}


class Server:
    """An inbox that retains unacknowledged events, or one that never ends."""

    def __init__(self, events=(), *, endless=False, suspends=True):
        self.pending = {event["event_id"]: event for event in events}
        self.endless = endless
        self.suspends = suspends
        self.reads, self.acked, self.posts = [], [], 0
        self.on_read = lambda count: None
        # Hooks that may raise: before an acknowledgment is applied, or after.
        self.before_ack = self.after_ack = lambda count: None

    async def request(self, method, path, token, *, query=None, body=None):
        if self.suspends:
            await asyncio.sleep(0)  # A real request suspends, so a timeout can fire.
        if method == "GET":
            assert path == "/inbox"
            after = query["after"]
            self.reads.append(after)
            self.on_read(len(self.reads))
            if self.endless:
                return {"events": [_event(i, i) for i in range(after + 1, after + PAGE + 1)]}
            rest = [self.pending[event_id] for event_id in sorted(self.pending) if event_id > after]
            return {"events": rest[: query["limit"]]}
        if path == "/inbox/ack":
            event_ids = body["event_ids"]
        else:
            event_ids = [int(re.fullmatch(r"/inbox/(\d+)/ack", path)[1])]
        self.posts += 1
        self.before_ack(self.posts)
        for event_id in event_ids:
            if not self.endless:
                del self.pending[event_id]  # An unknown or repeated ID fails here.
            self.acked.append(event_id)
        self.after_ack(self.posts)
        return {"event_ids": event_ids}


class Harness:
    def __init__(self, server, monkeypatch, *, reminders=None):
        self.server = server
        self.stored, self.catch_ups, self.rooms = [], [], []
        self.caught_up = asyncio.Event()

        def record_catch_up(session, build):
            self.catch_ups.append(len(server.acked))
            self.caught_up.set()

        delivery = SimpleNamespace(
            enqueue_mention=lambda session, notice, preview: self.stored.append(notice["event_id"]),
            enqueue_dm=lambda session, notice: self.stored.append(notice["event_id"]),
            record_catch_up=record_catch_up,
        )
        notices = SimpleNamespace(save_contact=lambda scope, at: None)
        self.watcher = InboxWatcher(delivery, notices, None, None, lambda: NOW)

        async def idle(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(self.watcher, "watch_task_reminders", reminders or idle)
        monkeypatch.setattr(self.watcher, "_watch_room_notices", idle)
        self.session = SimpleNamespace(scope="scope", inbox_changed=asyncio.Event())
        self.contact = Contact(last_contact=NOW - 3600)
        self._stream = asyncio.Queue()

    def hint(self):
        """The Server's `inbox_changed` signal."""
        self._stream.put_nowait(Signal.CHANGED)

    def close(self):
        self._stream.put_nowait(None)

    async def _signals(self, stream):
        while (signal := await stream.get()) is not None:
            yield signal

    def watch(self, inbox=None):
        """One connection: a fresh signal stream and the binding's lasting contact record."""
        self._stream = asyncio.Queue()
        return self.watcher.drain_with_hints(
            SimpleNamespace(member_token="member"), self.session, self._signals(self._stream),
            self.server.request, self.contact, lambda room, **kwargs: self.rooms.append(room),
            inbox=inbox or NativeInbox(self.server.request, "member"),
        )

    def counted(self):
        return {
            room: (entry.count, entry.first_message_id)
            for room, entry in self.contact.pending.rooms.items()
        }


def test_the_code_and_the_contract_state_the_same_bound():
    assert _inbox.MAX_PAGES_PER_SLICE == CAP
    assert int(_BOUND[2].replace(",", "")) == CAP * PAGE


@pytest.mark.parametrize(("closes_at", "returns_at"), [(5, CAP), (2 * CAP + 5, 3 * CAP)])
def test_a_server_that_never_stops_is_read_in_slices_until_the_stream_closes(
    monkeypatch, closes_at, returns_at
):
    async def scenario():
        server = Server(endless=True)
        harness = Harness(server, monkeypatch)
        # No hint ever arrives: every later slice starts on its own.
        server.on_read = lambda count: count == closes_at and harness.close()
        await asyncio.wait_for(harness.watch(), 5)
        # The closed stream is noticed at the end of the slice it closed in.
        # Each slice continues where the last one stopped: no replay, no gap.
        assert server.reads == [page * PAGE for page in range(returns_at)]
        assert server.acked == list(range(1, returns_at * PAGE + 1))
        # The backlog was never read to its end, so no catch-up was recorded.
        assert harness.catch_ups == []
        assert harness.contact.connected is False and harness.contact.pending is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("total", "slices"),
    [
        (3 * CAP * PAGE + 5 * PAGE + 50, [CAP, CAP, CAP, 6]),
        # Exactly one slice of full pages: the end is only known from the next page.
        (CAP * PAGE, [CAP, 1]),
    ],
)
def test_a_backlog_larger_than_one_slice_is_delivered_once_in_order(monkeypatch, total, slices):
    async def scenario():
        events = [_event(index * 3, index) for index in range(1, total + 1)]
        # Requests that never suspend: another task runs only when the drain lets it.
        server = Server(events, suspends=False)
        harness = Harness(server, monkeypatch)
        seen = []

        async def other_work():
            while True:
                if seen[-1:] != [len(server.reads)]:
                    seen.append(len(server.reads))
                await asyncio.sleep(0)

        other = asyncio.create_task(other_work())
        await asyncio.sleep(0)
        task = asyncio.create_task(harness.watch())
        try:
            await asyncio.wait_for(harness.caught_up.wait(), 10)
            other.cancel()
            harness.close()
            await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            other.cancel()
            await asyncio.gather(task, other, return_exceptions=True)

        ids = [event["event_id"] for event in events]
        assert server.acked == ids  # Complete, in order, exactly once.
        assert server.pending == {}
        directed = [event["event_id"] for event in events if event["kind"] != "message"]
        assert harness.stored == directed
        # Another task got its turn after every slice and not before.
        pages = sum(slices)
        assert seen == [0, *(sum(slices[:end]) for end in range(1, len(slices) + 1))]
        # The closing stream starts one more drain, from zero, and finds nothing.
        assert server.reads == [0, *(page * PAGE * 3 for page in range(1, pages)), 0]
        # One catch-up, recorded only after the whole backlog was handled.
        assert harness.catch_ups == [total]
        counted = sum(count for count, _ in harness.counted().values())
        assert counted == sum(event["kind"] != "dm" for event in events)
        assert set(harness.rooms) == set(ROOMS)

    asyncio.run(scenario())


def test_cancellation_and_other_tasks_get_a_turn_between_slices(monkeypatch):
    class Greedy:
        """Never suspends, like a reader whose pages are already buffered."""

        pages = 0

        async def read_changes(self, checkpoint):
            self.pages += 1
            assert self.pages <= 20 * CAP, "the drain never gave the loop a turn"
            start = checkpoint or 0
            changes = tuple(
                Change(event_id, "message", ROOMS[0], event_id, AUTHOR)
                for event_id in (start + 1, start + 2)
            )
            return Page(changes, start + 2)

        async def acknowledge(self, event_ids):
            pass

    async def scenario():
        harness = Harness(Server(), monkeypatch)
        inbox = Greedy()
        turns = 0

        async def other_work():
            nonlocal turns
            while True:
                turns += 1
                await asyncio.sleep(0)

        other = asyncio.create_task(other_work())
        task = asyncio.create_task(harness.watch(inbox))
        try:
            for _ in range(3):
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        finally:
            other.cancel()
            await asyncio.gather(task, other, return_exceptions=True)
        assert CAP <= inbox.pages <= 5 * CAP and inbox.pages % CAP == 0
        assert turns >= 2
        assert harness.catch_ups == []

    asyncio.run(scenario())


def test_a_failed_notice_watcher_reconnects_between_slices(monkeypatch):
    async def scenario():
        server = Server(endless=True)
        failing = asyncio.Event()

        async def reminders(*args):
            await failing.wait()
            raise RuntimeError("unexpected reminder failure")

        harness = Harness(server, monkeypatch, reminders=reminders)
        server.on_read = lambda count: count == CAP + 5 and failing.set()
        with pytest.raises(ClientError) as fault:
            await asyncio.wait_for(harness.watch(), 5)
        assert fault.value.code == "unavailable"
        assert isinstance(fault.value.__cause__, RuntimeError)
        assert len(server.reads) == 2 * CAP

    asyncio.run(scenario())


class _Buffered:
    """Pages that are already buffered: no read or acknowledgment suspends."""

    def __init__(self, at_end_of_first_slice):
        self.pages = 0
        self._at_end_of_first_slice = at_end_of_first_slice

    async def read_changes(self, checkpoint):
        self.pages += 1
        assert self.pages <= 20 * CAP, "the drain never returned to the supervisor"
        if self.pages == CAP:
            self._at_end_of_first_slice()
        start = checkpoint or 0
        changes = tuple(
            Change(event_id, "message", ROOMS[0], event_id, AUTHOR)
            for event_id in (start + 1, start + 2)
        )
        return Page(changes, start + 2)

    async def acknowledge(self, event_ids):
        pass


def test_a_stream_close_seen_in_the_turn_between_slices_starts_no_further_slice(monkeypatch):
    """The reader task only sees the close when the consumer yields after the slice."""

    async def scenario():
        harness = Harness(Server(), monkeypatch)
        # Queued on the last page of the first slice: the slice never suspends,
        # so the reader has not run when the slice ends and finishes in the turn.
        inbox = _Buffered(lambda: harness.close())
        await asyncio.wait_for(harness.watch(inbox), 5)
        assert inbox.pages == CAP
        assert harness.catch_ups == []

    asyncio.run(scenario())


def test_a_watcher_failure_in_the_turn_between_slices_starts_no_further_slice(monkeypatch):
    async def scenario():
        failing = asyncio.Event()

        async def reminders(*args):
            await failing.wait()
            raise RuntimeError("unexpected reminder failure")

        harness = Harness(Server(), monkeypatch, reminders=reminders)
        inbox = _Buffered(failing.set)
        with pytest.raises(ClientError) as fault:
            await asyncio.wait_for(harness.watch(inbox), 5)
        assert fault.value.code == "unavailable"
        assert isinstance(fault.value.__cause__, RuntimeError)
        assert inbox.pages == CAP

    asyncio.run(scenario())


def test_a_hint_during_an_unfinished_drain_starts_a_new_drain_from_zero(monkeypatch):
    """Acknowledging a board reveals events below the continuation and hints."""

    async def scenario():
        total = 2 * CAP * PAGE + 5 * PAGE
        visible = [_message(1000 + index, ROOMS[0]) for index in range(1, total + 1)]
        revealed = [_message(index, ROOMS[1], "mention") for index in (1, 2, 3)]
        server = Server(visible)
        harness = Harness(server, monkeypatch)

        def on_read(count):
            if count == 5:  # In the first slice, past the revealed IDs.
                server.pending.update({event["event_id"]: event for event in revealed})
                harness.hint()

        server.on_read = on_read
        task = asyncio.create_task(harness.watch())
        try:
            async with asyncio.timeout(5):
                while server.pending:
                    await asyncio.sleep(0)
        except TimeoutError:
            pytest.fail(f"events revealed during the drain were never read: {sorted(server.pending)}")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # The unfinished drain ran to its end first, then one drain from zero.
        assert server.acked == [event["event_id"] for event in (*visible, *revealed)]
        assert harness.stored == [1, 2, 3]
        assert [index for index, after in enumerate(server.reads) if after == 0] == [0, 26]

    asyncio.run(scenario())


def _two_room_backlog():
    # The first room appears only early in the backlog, the second throughout.
    events = [
        _message(index, ROOMS[0] if index <= 600 and index % 2 else ROOMS[1])
        for index in range(1, 2 * CAP * PAGE + 5 * PAGE + 1)
    ]
    return events, {ROOMS[0]: (300, 1), ROOMS[1]: (len(events) - 300, 2)}


def test_a_stream_that_closes_mid_backlog_keeps_its_count_for_the_next_connection(monkeypatch):
    async def scenario():
        events, expected = _two_room_backlog()
        server = Server(events)
        harness = Harness(server, monkeypatch)
        server.on_read = lambda count: count == 5 and harness.close()
        await asyncio.wait_for(harness.watch(), 5)
        assert len(server.acked) == CAP * PAGE
        assert harness.catch_ups == [] and harness.contact.pending is None

        task = asyncio.create_task(harness.watch())
        try:
            await asyncio.wait_for(harness.caught_up.wait(), 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # One prompt for the whole outage, with the rooms the first connection handled.
        assert harness.catch_ups == [len(events)]
        assert harness.counted() == expected
        assert harness.contact.pending.offline_from == NOW - 3600
        assert server.acked == [event["event_id"] for event in events]

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["read", "acknowledgment_refused", "acknowledgment_outcome_unknown"])
def test_a_failure_mid_drain_keeps_its_count_for_the_next_connection(monkeypatch, fault):
    def fail(count):
        if count == 5:
            raise unavailable()

    async def scenario():
        events, expected = _two_room_backlog()
        server = Server(events)
        harness = Harness(server, monkeypatch)
        if fault == "read":
            server.on_read = fail
        elif fault == "acknowledgment_refused":
            server.before_ack = fail
        else:
            server.after_ack = fail
        with pytest.raises(ClientError):
            await asyncio.wait_for(harness.watch(), 5)
        assert 0 < len(server.acked) < len(events)
        assert harness.catch_ups == [] and harness.contact.pending is None

        server.on_read = server.before_ack = server.after_ack = lambda count: None
        task = asyncio.create_task(harness.watch())
        try:
            await asyncio.wait_for(harness.caught_up.wait(), 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert harness.catch_ups == [len(events)]
        # Every event is counted once, including those read again after the failure.
        assert harness.counted() == expected
        assert server.acked == [event["event_id"] for event in events]

    asyncio.run(scenario())


def test_a_finished_first_drain_clears_the_kept_count_even_without_a_prompt():
    contact = Contact(last_contact=NOW - 5)
    contact.backlog().add(Change(1, "message", ROOMS[0], 1, AUTHOR))
    assert contact.backlog().rooms[ROOMS[0]].count == 1
    # A short disconnect produces no prompt, and the count does not leak onward.
    assert contact.resumed(NOW - 5, NOW, NOW, contact.backlog()) is False
    assert contact.backlog().rooms == {}
