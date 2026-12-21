"""Supporting evidence for Native inbox delivery order (issue #459).

Native declares ``order none``. These cells show event-ID monotonicity and drain
coverage. They make no ordering parity claim.

* ``late_row`` drives the production drain through
  ``teamup_client.main.build_coordinator`` and ``Coordinator.watching_inboxes()``
  with ``NativeInbox`` wired as ``inbox_reader``.
* ``duplicate_reference`` calls ``NativeInbox.read_changes`` directly.

Both use ``httpx.MockTransport`` at the HTTP layer and a temporary notice store,
and assert ``Page.order == "none"`` and ``Change.ordered_at is None``.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from teamup_client.ipc import ClientError
from teamup_client.main import (
    DesktopNotifier,
    NativeInbox,
    NoticeOutput,
    build_coordinator,
    connect,
    open_store,
    read_config,
)

from .run_matrix import ORDERING_NATIVE

NATIVE_ROOM = "00000000-0000-4000-8000-000000000003"
NATIVE_MEMBER = "00000000-0000-4000-8000-0000000000aa"
NATIVE_AUTHOR = "00000000-0000-4000-8000-00000000000a"
NATIVE_TOKEN = "C" * 42 + "A"
NATIVE_BINDING_KEY = "B" * 42 + "A"
NATIVE_ENROLLMENT = "A" * 43


def native_mention(event_id, text=None):
    """One Native inbox mention event with a strictly positive event ID."""
    return {
        "event_id": event_id,
        "kind": "mention",
        "message": {
            "room_id": NATIVE_ROOM,
            "message_id": event_id,
            "sender_member_id": NATIVE_AUTHOR,
            "text": f"mention {event_id}" if text is None else text,
        },
    }


class NativeInboxWire:
    """Scripted `/inbox` payloads for direct `NativeInbox.read_changes` cells."""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.reads = 0
        self.acks = []

    async def http(self, request):
        path = request.url.path
        if path == "/inbox":
            payload = self.payloads[min(self.reads, len(self.payloads) - 1)]
            self.reads += 1
            return httpx.Response(200, json=payload)
        if path == "/inbox/ack":
            body = json.loads(request.content)
            self.acks.extend(body["event_ids"])
            return httpx.Response(200, json={"event_ids": body["event_ids"]})
        if path.startswith("/inbox/") and path.endswith("/ack"):
            self.acks.append(int(path.split("/")[2]))
            return httpx.Response(200, json={})
        raise AssertionError((request.method, path))


@asynccontextmanager
async def native_inbox(wire):
    """The real `NativeInbox` over `httpx.MockTransport` at the HTTP layer."""
    async with httpx.AsyncClient(
        base_url="http://teamup.test", transport=httpx.MockTransport(wire.http)
    ) as http:

        async def request(method, path, token, *, query=None, body=None, **_):
            assert token == NATIVE_TOKEN
            response = await http.request(
                method,
                path,
                headers={"Authorization": f"Bearer {token}"},
                params=query,
                json=body,
            )
            if response.status_code != 200:
                raise ClientError("unavailable", "unexpected Native wire status")
            return response.json()

        yield NativeInbox(request, NATIVE_TOKEN)


class NativeSSEStream(httpx.AsyncByteStream):
    """A held-open SSE response fed by the wire's queue."""

    def __init__(self, queue):
        self._queue = queue

    async def __aiter__(self):
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self):
        pass


class NativeDrainWire:
    """One Native Server behind the production coordinator's HTTP transport.

    It serves `/inbox` as a 100-row page boundary plus the next `after` cursor,
    holds an SSE stream open for the real watcher, tracks acknowledgments by
    event ID, and omits acknowledged events from later reads as the Server does.
    """

    def __init__(self, total=101):
        self.events = [native_mention(event_id) for event_id in range(1, total + 1)]
        self.inbox = []
        self.acks = []
        self.acked = set()
        self.sse = asyncio.Queue()
        self.sse_connections = 0

    def reset(self):
        self.inbox.clear()
        self.acks.clear()
        self.acked.clear()

    def emit_changed(self):
        self.sse.put_nowait(b"event: inbox_changed\ndata: {}\n\n")

    async def http(self, request):
        path = request.url.path
        params = dict(request.url.params)
        if path == "/v1/members/me":
            return httpx.Response(
                200, json={"member_id": NATIVE_MEMBER, "role_description": "Agent"}
            )
        if path == "/v1/events":
            self.sse_connections += 1
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=NativeSSEStream(self.sse),
            )
        if path == "/v1/inbox":
            after = int(params["after"])
            limit = int(params["limit"])
            self.inbox.append(after)
            events = [
                event
                for event in self.events
                if event["event_id"] > after and event["event_id"] not in self.acked
            ][:limit]
            return httpx.Response(200, json={"events": events})
        if path == "/v1/inbox/ack":
            body = json.loads(request.content)
            ids = body["event_ids"]
            self.acks.extend(ids)
            self.acked.update(ids)
            return httpx.Response(200, json={"event_ids": ids})
        if path.startswith("/v1/inbox/") and path.endswith("/ack"):
            event_id = int(path.split("/")[3])
            self.acks.append(event_id)
            self.acked.add(event_id)
            return httpx.Response(200, json={})
        if path == "/v1/room-notices":
            return httpx.Response(200, json={"notices": []})
        if path == "/v1/task-reminders":
            return httpx.Response(200, json={"reminders": []})
        if path == "/v1/presence/heartbeat":
            return httpx.Response(200, json={"observed_at": "2026-12-19T00:00:00Z"})
        if path == "/v1/members":
            return httpx.Response(200, json={"members": []})
        if path == "/v1/rooms":
            return httpx.Response(200, json={"rooms": []})
        if path.startswith("/v1/rooms/"):
            room_id = path.split("/")[3]
            return httpx.Response(
                200, json={"room_id": room_id, "name": "Ordering room"}
            )
        raise AssertionError((request.method, path))


def write_native_config(directory):
    config = Path(directory) / "config.json"
    socket = Path(directory) / "teamup.sock"
    config.write_text(
        json.dumps(
            {
                "server_url": "http://127.0.0.1:8000",
                "socket_path": str(socket),
                "enrollment_key": NATIVE_ENROLLMENT,
                "bindings": [
                    {
                        "binding_key": NATIVE_BINDING_KEY,
                        "member_token": NATIVE_TOKEN,
                        "harness_instance_id": "harness",
                        "session_key": "session-a",
                    }
                ],
                # Keep the local notifier inert; the production wiring is unchanged.
                "notify_command": [],
                "codex_command": [],
            }
        ),
        encoding="utf-8",
    )
    config.chmod(0o600)
    return config, socket


@asynccontextmanager
async def native_upstream(config, wire):
    """The real `main.connect` upstream over `httpx.MockTransport`."""
    real_async_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(wire.http)
        return real_async_client(*args, **kwargs)

    # The gate runs serially; this module-wide httpx.AsyncClient patch is
    # restored on exit, so a future parallel gate must isolate it per worker.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx, "AsyncClient", factory)
        async with connect(config) as upstream:
            yield upstream


async def check_native_duplicate_reference():
    """Native event-ID monotonicity at the adapter boundary (`order none`)."""
    prefix = [native_mention(1), native_mention(2), native_mention(3)]
    wire = NativeInboxWire([{"events": prefix}])
    async with native_inbox(wire) as inbox:
        page = await inbox.read_changes(None)
        assert [change.event_id for change in page.changes] == [1, 2, 3]
        assert page.continuation is None
        assert page.order == "none"
        assert all(change.ordered_at is None for change in page.changes)
    # A repeated, non-increasing or malformed event ID is refused with
    # `unavailable`, and the read returns nothing and sends no acknowledgment.
    refusals = [
        [native_mention(1), native_mention(2), native_mention(2)],
        [native_mention(1), native_mention(3), native_mention(2)],
        [native_mention(1), {"event_id": "2", "kind": "mention"}],
        [native_mention(1), {"kind": "mention"}],
        [native_mention(0)],
    ]
    for events in refusals:
        wire = NativeInboxWire([{"events": events}])
        async with native_inbox(wire) as inbox:
            with pytest.raises(ClientError) as refused:
                await inbox.read_changes(None)
            assert refused.value.code == "unavailable"
            assert wire.acks == []
    # A row at or behind the continuation checkpoint is also non-increasing.
    wire = NativeInboxWire([{"events": [native_mention(2), native_mention(3)]}])
    async with native_inbox(wire) as inbox:
        with pytest.raises(ClientError) as refused:
            await inbox.read_changes(2)
        assert refused.value.code == "unavailable"
        assert wire.acks == []


async def check_native_late_row():
    """Production Native drain across a 100-row page boundary, `order none`."""
    wire = NativeDrainWire(total=101)
    with TemporaryDirectory() as directory:
        config_path, socket = write_native_config(directory)
        config = read_config(config_path)
        async with native_upstream(config, wire) as upstream:
            # The adapter declarations on the same pages the drain consumes.
            adapter = NativeInbox(upstream.request, NATIVE_TOKEN)
            first = await adapter.read_changes(None)
            assert first.order == "none"
            assert [change.event_id for change in first.changes] == list(range(1, 101))
            assert first.continuation == 100
            assert all(change.ordered_at is None for change in first.changes)
            second = await adapter.read_changes(first.continuation)
            assert second.order == "none"
            assert [change.event_id for change in second.changes] == [101]
            assert second.continuation is None
            assert all(change.ordered_at is None for change in second.changes)

            # Drive the production composition: main.py wires NativeInbox as the
            # Coordinator's inbox_reader; the fake Server sits below it at HTTP.
            wire.reset()
            with open_store(socket) as notices:
                coordinator = build_coordinator(
                    config,
                    upstream,
                    notices,
                    NoticeOutput(),
                    DesktopNotifier([]),
                    {},
                )
                async with coordinator.watching_inboxes():
                    async with asyncio.timeout(5):
                        while len(wire.acks) < 101:
                            await asyncio.sleep(0.01)
                    assert wire.sse_connections >= 1
                    assert wire.sse_connections == 1
                    assert wire.inbox == [0, 100]
                    session = next(iter(coordinator.bindings.sessions.values()))
                    stored = notices.page(session.scope, 0, 500)
                    stored_ids = [row["event_id"] for row in stored]
                    assert stored_ids == list(range(1, 102))
                    assert len(stored_ids) == len(set(stored_ids))
                    assert [row["message_id"] for row in stored] == list(range(1, 102))
                    # The boundary event (100) is stored once, and the
                    # continuation asked for `after=100` rather than rereading it.
                    assert stored_ids.count(100) == 1
                    assert wire.acks == stored_ids

                    # A real SSE `inbox_changed` hint wakes the watcher and
                    # triggers another drain; the Server returns nothing new,
                    # so the store and acknowledgments do not change.
                    wire.emit_changed()
                    async with asyncio.timeout(5):
                        while len(wire.inbox) < 3:
                            await asyncio.sleep(0.01)
                    assert wire.inbox == [0, 100, 0]
                    assert wire.acks == stored_ids
                    assert notices.page(session.scope, 0, 500) == stored


async def exercise(case):
    await {
        "late_row": check_native_late_row,
        "duplicate_reference": check_native_duplicate_reference,
    }[case]()


# test_reordered_history.py owns `reordered_history`.
CASES = [case for case in ORDERING_NATIVE if case != "reordered_history"]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, case):
    asyncio.run(exercise(case))
