"""One Native inbox drain is read in bounded slices (#578).

See docs/modules/communication.md, "Native specialization". Every scenario is
bounded by its own timeout or page fuse, so a drain that never yields fails
the test instead of hanging the run.
"""

import asyncio
import re
from itertools import pairwise
from types import SimpleNamespace

import pytest
from teamup_client import _inbox
from teamup_client._catch_up import Contact
from teamup_client._inbox import InboxWatcher
from teamup_client.communication import Change, Page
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
CAP = 10  # Pages in one slice, as the contract states.
NOW = 1_800_000_000.0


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

    def __init__(self, events=(), *, endless=False):
        self.pending = {event["event_id"]: event for event in events}
        self.endless = endless
        self.reads, self.acked = [], []
        self.on_read = lambda count: None

    async def request(self, method, path, token, *, query=None, body=None):
        await asyncio.sleep(0)  # A real request suspends, so a timeout can fire.
        if method == "GET":
            assert path == "/inbox"
            after = query["after"]
            self.reads.append(after)
            self.on_read(len(self.reads))
            if self.endless:
                return {"events": [_event(i, i) for i in range(after + 1, after + PAGE + 1)]}
            rest = [event for event_id, event in self.pending.items() if event_id > after]
            return {"events": rest[: query["limit"]]}
        if path == "/inbox/ack":
            event_ids = body["event_ids"]
        else:
            event_ids = [int(re.fullmatch(r"/inbox/(\d+)/ack", path)[1])]
        for event_id in event_ids:
            if not self.endless:
                del self.pending[event_id]  # An unknown or repeated ID fails here.
            self.acked.append(event_id)
        return {"event_ids": event_ids}


class Wake(asyncio.Event):
    """Marks how many pages had been read each time a slice started."""

    def __init__(self, server):
        super().__init__()
        self._server = server
        self.marks = []

    def clear(self):
        self.marks.append(len(self._server.reads))
        super().clear()

    def slices(self):
        marks = [*self.marks, len(self._server.reads)]
        return [later - earlier for earlier, later in pairwise(marks)]


class Harness:
    def __init__(self, server, monkeypatch, *, reminders=None):
        self.server = server
        self.stored, self.catch_ups, self.rooms = [], [], []
        delivery = SimpleNamespace(
            enqueue_mention=lambda session, notice, preview: self.stored.append(notice["event_id"]),
            enqueue_dm=lambda session, notice: self.stored.append(notice["event_id"]),
            record_catch_up=lambda session, build: self.catch_ups.append(len(server.acked)),
        )
        notices = SimpleNamespace(save_contact=lambda scope, at: None)
        self.watcher = InboxWatcher(delivery, notices, None, None, lambda: NOW)

        async def idle(*args):
            await asyncio.Event().wait()

        monkeypatch.setattr(self.watcher, "watch_task_reminders", reminders or idle)
        monkeypatch.setattr(self.watcher, "_watch_room_notices", idle)
        self.wake = Wake(server)
        self.session = SimpleNamespace(scope="scope", inbox_changed=self.wake)
        self.contact = Contact(last_contact=NOW - 3600)
        self.close = asyncio.Event()

    async def _signals(self):
        await self.close.wait()
        return
        yield

    def watch(self, inbox=None):
        return self.watcher.drain_with_hints(
            SimpleNamespace(member_token="member"), self.session, self._signals(),
            self.server.request, self.contact, lambda room, **kwargs: self.rooms.append(room),
            inbox=inbox or NativeInbox(self.server.request, "member"),
        )


def test_the_slice_size_matches_the_contract():
    assert _inbox.MAX_PAGES_PER_DRAIN == CAP


def test_a_server_that_never_stops_returning_full_pages_ends_the_slice(monkeypatch):
    async def scenario():
        server = Server(endless=True)
        harness = Harness(server, monkeypatch)
        rest = await asyncio.wait_for(
            harness.watcher._drain(
                NativeInbox(server.request, "member"), harness.session, None, lambda room: None
            ),
            2,
        )
        assert rest == CAP * PAGE
        assert server.reads == [page * PAGE for page in range(CAP)]
        assert server.acked == list(range(1, CAP * PAGE + 1))

    asyncio.run(scenario())


def test_an_endless_drain_rearms_itself_and_still_notices_the_closed_stream(monkeypatch):
    async def scenario():
        server = Server(endless=True)
        harness = Harness(server, monkeypatch)
        # No hint ever arrives: the later slices start on their own.
        server.on_read = lambda count: count == 2 * CAP + 5 and harness.close.set()
        await asyncio.wait_for(harness.watch(), 5)
        assert harness.wake.slices() == [CAP, CAP, CAP]
        # Each slice continues where the last one stopped: no replay, no gap.
        assert server.reads == [page * PAGE for page in range(3 * CAP)]
        assert server.acked == list(range(1, 3 * CAP * PAGE + 1))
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
        server = Server(events)
        harness = Harness(server, monkeypatch)
        finished = asyncio.Event()
        harness.watcher.delivery.record_catch_up = lambda session, build: (
            harness.catch_ups.append(len(server.acked)), finished.set()
        )
        task = asyncio.create_task(harness.watch())
        try:
            await asyncio.wait_for(finished.wait(), 10)
            harness.close.set()
            await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        ids = [event["event_id"] for event in events]
        assert server.acked == ids  # Complete, in order, exactly once.
        assert server.pending == {}
        directed = [event["event_id"] for event in events if event["kind"] != "message"]
        assert harness.stored == directed
        # The closing stream starts one more drain, from zero, and finds nothing.
        assert harness.wake.slices() == [*slices, 1]
        pages = sum(slices)
        assert server.reads == [0, *(page * PAGE * 3 for page in range(1, pages)), 0]
        # One catch-up, recorded only after the whole backlog was handled.
        assert harness.catch_ups == [total]
        counted = sum(entry.count for entry in harness.contact.pending.rooms.values())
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
