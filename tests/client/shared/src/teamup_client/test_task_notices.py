import asyncio
from types import SimpleNamespace

from teamup_client._inbox import InboxWatcher
from teamup_client._task_notices import drain_task_reminders
from teamup_client.ipc import ClientError

ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"
TASK = "2f47cb81-36dc-42eb-8736-8f51a303455a"


def test_notifier_uses_only_a_successful_claim_and_ignores_legacy_server():
    async def scenario():
        pending = {
            1: {
                "reminder_id": 1,
                "room_id": ROOM,
                "task_id": TASK,
                "title": "Check fixtures",
                "stalled_since": "2026-11-25T00:00:00Z",
            },
            2: {
                "reminder_id": 2,
                "room_id": ROOM,
                "task_id": TASK,
                "title": "Expired",
                "stalled_since": "2026-11-25T00:00:00Z",
            },
        }
        shown = []

        async def request(method, path, token, *, query=None):
            assert token == "member"
            if method == "GET":
                return {"reminders": list(pending.values())}
            identifier = int(path.split("/")[-2])
            reminder = pending.pop(identifier)
            if identifier == 2:
                raise ClientError("not_found", "Invalidated by progress")
            return reminder

        async def show(title, subtitle, body):
            shown.append((title, subtitle, body))

        assert await drain_task_reminders(request, "member", show) is True
        assert await drain_task_reminders(request, "member", show) is True
        assert len(shown) == 1
        assert "Check fixtures" in str(shown[0])

        async def missing(*args, **kwargs):
            raise ClientError("not_found", "Legacy Server")

        assert await drain_task_reminders(missing, "member", show) is False
        assert len(shown) == 1

    asyncio.run(scenario())


def test_slow_reminder_does_not_block_the_room_inbox_stream():
    async def scenario():
        displayed = asyncio.Event()
        another_drain = asyncio.Event()
        hold = asyncio.Event()
        count = 0
        reminder = {
            "reminder_id": 1,
            "room_id": ROOM,
            "task_id": TASK,
            "title": "Check fixtures",
        }

        async def request(method, path, token, **kwargs):
            return {"reminders": [reminder]} if method == "GET" else reminder

        async def show(*args):
            displayed.set()
            await hold.wait()

        async def drain(*args):
            nonlocal count
            count += 1
            if count == 2:
                another_drain.set()

        async def lines():
            await displayed.wait()
            yield "event: inbox_changed"
            yield "data: {}"
            yield ""
            await hold.wait()

        session = SimpleNamespace(
            scope="test",
            inbox_changed=asyncio.Event(),
            notices_changed=asyncio.Event(),
            harness_changed=asyncio.Event(),
        )
        binding = SimpleNamespace(member_token="member")
        coordinator = InboxWatcher.__new__(InboxWatcher)
        coordinator._upstream = SimpleNamespace(request=request)
        coordinator._notifier = SimpleNamespace(show=show)
        coordinator._drain = drain
        reader = asyncio.create_task(
            coordinator.drain_with_hints(binding, session, lines(), request, None, lambda room: None)
        )
        try:
            await asyncio.wait_for(another_drain.wait(), 1)
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(scenario())


def test_transient_oserror_does_not_end_the_reminder_watcher(monkeypatch):
    async def scenario():
        wake = asyncio.Event()
        calls = 0

        async def drain(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                wake.set()
                raise ConnectionResetError("transient connection failure")
            return False

        monkeypatch.setattr("teamup_client._inbox.drain_task_reminders", drain)
        monkeypatch.setattr("teamup_client._inbox.TASK_REMINDER_POLL_INTERVAL", 0.01)
        coordinator = InboxWatcher.__new__(InboxWatcher)
        coordinator._upstream = SimpleNamespace(request=None)
        coordinator._notifier = SimpleNamespace(show=None)
        await asyncio.wait_for(
            coordinator.watch_task_reminders(
                SimpleNamespace(member_token="member"), wake, coordinator._upstream.request
            ),
            timeout=1,
        )
        assert calls == 2

    asyncio.run(scenario())


def test_task_reminder_watcher_coalesces_hint_bursts():
    async def scenario():
        hints = asyncio.Queue()
        inbox_reads = asyncio.Queue()
        reminder_reads = asyncio.Queue()
        delivered = asyncio.Event()
        pending = False
        reminder = {"reminder_id": 1, "room_id": ROOM, "task_id": TASK, "title": "Task"}

        async def request(method, path, token, **kwargs):
            assert token == "member"
            if path == "/inbox":
                inbox_reads.put_nowait(None)
                return {"events": []}
            if path == "/room-notices":
                return {"notices": []}
            if path == "/task-reminders":
                reminder_reads.put_nowait(asyncio.get_running_loop().time())
                return {"reminders": [reminder] if pending else []}
            assert method == "POST" and path == "/task-reminders/1/claim"
            return reminder

        async def show(*args):
            delivered.set()

        async def lines():
            while True:
                await hints.get()
                yield "event: inbox_changed"
                yield "data: {}"
                yield ""

        coordinator = InboxWatcher.__new__(InboxWatcher)
        coordinator._notifier = SimpleNamespace(show=show)
        binding = SimpleNamespace(member_token="member")
        session = SimpleNamespace(scope="test-binding", inbox_changed=asyncio.Event())
        watcher = asyncio.create_task(
            coordinator.drain_with_hints(binding, session, lines(), request, None, lambda room: None)
        )
        try:
            async with asyncio.timeout(3):
                await inbox_reads.get()
                initial_read = await reminder_reads.get()
                for index in range(4):
                    pending = index == 3
                    hints.put_nowait(None)
                    await inbox_reads.get()
                await delivered.wait()
                next_read = await reminder_reads.get()
                assert next_read - initial_read >= 0.9
                assert reminder_reads.empty()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    asyncio.run(scenario())
