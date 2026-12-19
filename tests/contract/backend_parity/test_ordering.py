"""Ordering and replay cases at the bound external provider boundary (#415).

Every external case runs the real Slack and Feishu adapters over an injected
transport boundary and the real `Mailbox`, so the evidence these cases consume
is the evidence the adapters declare. Slack and Feishu are the ordering-evidence
providers; Native declares `order none` and this contract adds no native
ordering evidence kind.

The Native cells (`native-late_row` and `native-duplicate_reference`, issue #459)
are supporting evidence of Native event-ID monotonicity and drain coverage, not
a Native ordering parity claim. `native-late_row` drives the production drain
through `teamup_client.main.build_coordinator` and
`Coordinator.watching_inboxes()` with `NativeInbox` wired as `inbox_reader`;
`native-duplicate_reference` calls `NativeInbox.read_changes` directly. Both
use `httpx.MockTransport` at the HTTP transport layer and a temporary notice
store only, assert `Page.order == "none"` and `Change.ordered_at is None`, and
use no Mailbox composition and no new import allowance. Native ordering is
recorded as `n/a by declaration`, like Feishu.

The cases that need declared evidence run on Slack alone, because Feishu
declares `order none` and the late-row, head-regression and window rules do not
apply to it. The cases that need no ordering evidence run on both external
adapters. The one case that needs the Feishu adapter's own page size runs on
Feishu alone.

`early_end_without_head` is the D1(a) case of issue #439, promoted from the
adapter suite: the walk ends early without the stored head. It needs no declared
evidence and no provider-specific page shape, so it is provider-independent and
runs on both external adapters here. Its native cell is not collected: native
ordering coverage is limited to the three supporting cells of issue #459 and
this contract adds no native ordering evidence kind.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._external import Mailbox
from teamup_client.communication import ProviderError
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
from teamup_client.providers.feishu import Feishu
from teamup_client.providers.slack import Slack

from .run_matrix import (
    ORDERING_FEISHU_ONLY,
    ORDERING_NATIVE,
    ORDERING_SLACK_ONLY,
    ORDERING_V1,
)

ROOM = "bound-room"
SECRET = "synthetic-credential"
AGENT = "pilot"
PEER = "peer"
AUTHOR_A = "peer-a"
AUTHOR_B = "peer-b"
FEISHU_TOKEN = "/open-apis/auth/v3/tenant_access_token/internal"

# Native (issue #459). The Native cells use no Mailbox composition: they drive
# NativeInbox through the production coordinator wiring or directly.
NATIVE_ROOM = "00000000-0000-4000-8000-000000000003"
NATIVE_MEMBER = "00000000-0000-4000-8000-0000000000aa"
NATIVE_AUTHOR = "00000000-0000-4000-8000-00000000000a"
NATIVE_TOKEN = "C" * 42 + "A"
NATIVE_BINDING_KEY = "B" * 42 + "A"
NATIVE_ENROLLMENT = "A" * 43

HEAD = "1700000000.002000"
LATE = "1700000000.001900"
NEWER = "1700000000.002100"
OLDER = "1700000000.001800"
GOOD = "1700000000.002200"
DUPLICATE = "1700000000.001950"


def wire_text(sender, target, body):
    """The header the Mailbox puts on every outgoing room message."""
    return f"[TeamUp {sender} -> {target}]\n{body}"


def mention(ref, author=PEER, body=None):
    return (ref, author, wire_text(PEER, AGENT, ref if body is None else body))


def page_rows(provider, rows):
    """Shape (reference, author, text) triples the way each provider returns them."""
    if provider == "slack":
        return [
            {"type": "message", "ts": ref, "text": text, "bot_id": author}
            for ref, author, text in rows
        ]
    return [
        {
            "message_id": ref,
            "chat_id": ROOM,
            "sender": {"id": author},
            "msg_type": "text",
            "body": {"content": json.dumps({"text": text})},
        }
        for ref, author, text in rows
    ]


def auth_response(provider):
    if provider == "slack":
        return httpx.Response(
            200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
        )
    return httpx.Response(
        200, json={"code": 0, "tenant_access_token": "tenant", "expire": 900}
    )


def is_auth_path(provider, path):
    return path == ("/api/auth.test" if provider == "slack" else FEISHU_TOKEN)


@asynccontextmanager
async def boundary(provider, handler):
    """The real adapter over one injected transport boundary."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = (
            Slack(http, SECRET, "workspace", ROOM)
            if provider == "slack"
            else Feishu(http, SECRET, "workspace", ROOM)
        )
        yield SimpleNamespace(http=http, room=adapter, room_id=ROOM)


class Pages:
    """Serve the scripted pages in read order, repeating the last one.

    A script entry is `(rows, more)`. Every read yields, so two racing syncs
    really overlap at the boundary.
    """

    def __init__(self, provider, script):
        self.provider = provider
        self.script = script
        self.reads = 0
        self.requests = []

    async def http(self, request):
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((request.method, path, params))
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        await asyncio.sleep(0)
        rows, more = self.script[min(self.reads, len(self.script) - 1)]
        self.reads += 1
        token = f"c{self.reads}" if more else ""
        if self.provider == "slack":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": rows,
                    "response_metadata": {"next_cursor": token},
                },
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"items": rows, "page_token": token, "has_more": more},
            },
        )


class RawPages:
    """Serve the scripted raw payloads in read order, repeating the last one.

    Unlike `Pages`, which always answers with each provider's ordinary page
    shape, this wire answers with the payload verbatim, so a case can pin the
    exact continuation signals a page carries.
    """

    def __init__(self, provider, script):
        self.provider = provider
        self.script = script
        self.reads = 0
        self.requests = []

    async def http(self, request):
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((request.method, path, params))
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        await asyncio.sleep(0)
        payload = self.script[min(self.reads, len(self.script) - 1)]
        self.reads += 1
        return httpx.Response(200, json=payload)


def refs_of(mail):
    # Private seam: mail.timeline is public, but it exposes the stored rows.
    return [row[1] for row in mail.timeline(limit=200)]


def seq_of(mail, ref):
    return mail.timeline(ref=ref)[0][0]


def head_of(mail):
    # Private seam: the Mailbox owns this sqlite handle (mail.db); a refactor of
    # _external.Mailbox that renames it must update this helper.
    row = mail.db.execute("SELECT ref FROM timeline_progress").fetchone()
    return row[0] if row else None


def open_mail(at, directory):
    return Mailbox(at.room, Path(directory) / "history", "scope", at.room_id, AGENT)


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


def terminal_page(provider, rows, *, explicit=False):
    """One raw page that ends the walk, in the shape each provider accepts.

    With `explicit` false the page carries no continuation signal at all: Slack
    answers with neither `has_more` nor `response_metadata`, and Feishu answers
    with no `page_token`. Feishu refuses a page whose `has_more` is not a
    boolean, so its signal-free end is `has_more: false` with no cursor field.
    With `explicit` true the page carries the explicit boolean `has_more: false`,
    and Feishu also carries the empty cursor field its ordinary terminal page
    sends. Both readings end the walk, which is what the case pins.
    """
    items = page_rows(provider, rows)
    if provider == "slack":
        payload = {"ok": True, "messages": items}
        if explicit:
            payload["has_more"] = False
        return payload
    data = {"items": items, "has_more": False}
    if explicit:
        data["page_token"] = ""
    return {"code": 0, "data": data}


async def check_late_row(provider):
    """A late row after the boundary is inserted and its mention is recorded."""
    if provider == "native":
        await check_native_late_row()
        return
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (page_rows(provider, [mention(HEAD), mention(LATE, AUTHOR_B)]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                assert refs_of(mail) == [HEAD]
                assert head_of(mail) == HEAD
                await mail.synchronize()
                assert refs_of(mail) == [HEAD, LATE]
                # Local sequence is arrival order: the late row arrives later.
                assert seq_of(mail, LATE) > seq_of(mail, HEAD)
                assert head_of(mail) == HEAD
                assert mail.unread_count(AGENT) == 2
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


async def check_history_gap_behind_boundary(provider):
    """A row newer by evidence behind the boundary is refused."""
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (page_rows(provider, [mention(HEAD), mention(NEWER, AUTHOR_B)]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                before = refs_of(mail)
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                assert refused.value.code == "history_gap"
                assert refs_of(mail) == before
                assert head_of(mail) == HEAD
                refusal = mail.status()["refusal"]
                assert refusal["code"] == "history_gap"
                assert refusal["reference"] == NEWER
            finally:
                mail.close()


async def check_head_regression(provider):
    """A row older by evidence ahead of the boundary moves no head."""
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (page_rows(provider, [mention(OLDER, AUTHOR_B), mention(HEAD)]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                await mail.synchronize()
                assert refs_of(mail) == [HEAD, OLDER]
                assert head_of(mail) == HEAD
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


async def check_burst_finds_head(provider):
    """A burst larger than one page still finds the stored head."""
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (page_rows(provider, [mention(GOOD), mention(NEWER)]), True),
            (page_rows(provider, [mention("1700000000.001960"), mention(LATE)]), True),
            (page_rows(provider, [mention(HEAD), mention(OLDER)]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                assert head_of(mail) == HEAD
                await mail.synchronize()
                assert set(refs_of(mail)) == {
                    HEAD,
                    NEWER,
                    GOOD,
                    "1700000000.001960",
                    LATE,
                    OLDER,
                }
                assert len(refs_of(mail)) == 6
                assert head_of(mail) == GOOD
            finally:
                mail.close()


async def check_missing_timestamp(provider):
    """A row with no timestamp is not an error and carries no ordered_at."""
    ref = "not-a-timestamp"
    wire = Pages(provider, [(page_rows(provider, [mention(ref)]), False)])
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                page = await at.room.read_changes(None)
                assert page.changes[0].ordered_at is None
                await mail.synchronize()
                assert refs_of(mail) == [ref]
                assert head_of(mail) == ref
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


async def check_slack_ts_last_digit(provider):
    """Two `ts` values that differ only in the last digit order as integers."""
    first, second = "1700000000.000001", "1700000000.000002"
    wire = Pages(
        provider,
        [
            (
                page_rows(
                    provider,
                    [
                        mention(second, body="second"),
                        mention(first, body="first"),
                    ],
                ),
                False,
            )
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                page = await at.room.read_changes(None)
                assert [type(change.ordered_at) for change in page.changes] == [
                    int,
                    int,
                ]
                assert [change.ordered_at for change in page.changes] == [
                    1700000000000002,
                    1700000000000001,
                ]
                await mail.synchronize()
                assert head_of(mail) == second
                assert refs_of(mail) == [first, second]
            finally:
                mail.close()


async def check_tie_tiebreak(provider):
    """Equal evidence with different content orders by the declared tiebreak."""
    # The two references differ beyond the microsecond, so their normalized
    # evidence is equal while the references stay distinct.
    first, second, third = (
        "1700000000.0000002",
        "1700000000.0000001",
        "1700000000.0000003",
    )
    wire = Pages(
        provider,
        [
            (
                page_rows(
                    provider,
                    [mention(first, body="first"), mention(second, body="second")],
                ),
                False,
            ),
            (
                page_rows(
                    provider,
                    [mention(third, body="third"), mention(first, body="first")],
                ),
                False,
            ),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                page = await at.room.read_changes(None)
                assert page.changes[0].ordered_at == page.changes[1].ordered_at
                # The declared tiebreak is the provider's page position: the row
                # the provider placed first receives the later local sequence.
                assert refs_of(mail) == [second, first]
                assert head_of(mail) == first
                await mail.synchronize()
                assert refs_of(mail) == [second, first, third]
                # Equal evidence does not move the head.
                assert head_of(mail) == first
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


async def check_duplicate_reference(provider):
    """A repeated reference with a different author is refused."""
    if provider == "native":
        await check_native_duplicate_reference()
        return
    wire = Pages(
        provider,
        [
            (
                page_rows(
                    provider,
                    [
                        mention(GOOD),
                        mention(DUPLICATE, AUTHOR_A),
                        mention(DUPLICATE, AUTHOR_B),
                    ],
                ),
                False,
            )
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                assert refused.value.code == "duplicate_reference"
                # The refusal rolled back the whole page and applied no other row.
                assert refs_of(mail) == []
                assert mail.unread_count(AGENT) == 0
                assert head_of(mail) is None
                refusal = mail.status()["refusal"]
                assert refusal["code"] == "duplicate_reference"
                assert refusal["reference"] == DUPLICATE
            finally:
                mail.close()


async def check_edited_row(provider):
    """An edited row inside the window keeps the first-stored content."""
    wire = Pages(
        provider,
        [
            (
                page_rows(provider, [mention(HEAD), mention(LATE, body="original")]),
                False,
            ),
            (
                page_rows(provider, [mention(HEAD), mention(LATE, body="edited")]),
                False,
            ),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                stored = mail.timeline(limit=10)
                assert [row[5] for row in stored] == ["original", HEAD]
                await mail.synchronize()
                assert mail.timeline(limit=10) == stored
                assert mail.status()["edits"] == {LATE: 1}
                assert mail.status()["refusal"] is None
                assert head_of(mail) == HEAD
            finally:
                mail.close()


async def check_window_edge(provider):
    """A row just inside the window is inserted and a row just outside is not."""
    behind = [
        mention(f"1700000000.{2000 - index:06d}", body=f"behind {index}")
        for index in range(1, 102)
    ]
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (page_rows(provider, [mention(HEAD)]), True),
            (page_rows(provider, behind[:50]), True),
            (page_rows(provider, behind[50:100]), True),
            (page_rows(provider, behind[100:]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                assert refs_of(mail) == [HEAD]
                await mail.synchronize()
                stored = refs_of(mail)
                assert behind[99][0] in stored
                assert behind[100][0] not in stored
                assert len(stored) == 101
                # The scan stopped at the window, so the last page was never read.
                assert wire.reads == 4
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


async def check_rebaseline(provider):
    """The single owner action clears the refusal and rescans from the head."""
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (
                page_rows(
                    provider,
                    [
                        mention(HEAD),
                        mention(DUPLICATE, AUTHOR_A),
                        mention(DUPLICATE, AUTHOR_B),
                        mention(OLDER),
                    ],
                ),
                False,
            ),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                assert refused.value.code == "duplicate_reference"
                assert mail.status()["refusal"]["reference"] == DUPLICATE
                assert mail.status()["acknowledged"] == []

                await mail.rebaseline()
                status = mail.status()
                assert status["refusal"] is None
                assert status["acknowledged"] == [DUPLICATE]
                assert status["head"] == HEAD
                # The rescan from the stored head delivered the mention behind it.
                assert refs_of(mail) == [HEAD, OLDER]
                # Later scans skip the acknowledged reference.
                await mail.synchronize()
                assert refs_of(mail) == [HEAD, OLDER]
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


async def check_rebaseline_skip(provider):
    """Skip moves to the provider's current newest row and records the range."""
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (page_rows(provider, [mention(GOOD), mention(NEWER)]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                # The stored head is no longer found, so the refusal names it.
                assert refused.value.code == "history_gap"
                assert mail.status()["refusal"]["reference"] == HEAD

                await mail.rebaseline(skip=True)
                status = mail.status()
                assert status["refusal"] is None
                assert status["acknowledged"] == []
                assert status["head"] == GOOD
                assert status["skipped"]["from"] == HEAD
                assert status["skipped"]["to"] == GOOD
                assert type(status["skipped"]["time"]) is int
                # The row between the old head and the new one was skipped.
                assert refs_of(mail) == [HEAD, GOOD]
            finally:
                mail.close()


async def check_refusal_restart(provider):
    """The refusal state is written after the rollback and survives a restart."""
    wire = Pages(
        provider,
        [
            (page_rows(provider, [mention(HEAD)]), False),
            (
                page_rows(
                    provider,
                    [
                        mention(HEAD),
                        mention(DUPLICATE, AUTHOR_A),
                        mention(DUPLICATE, AUTHOR_B),
                    ],
                ),
                False,
            ),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "history"
            mail = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            try:
                await mail.synchronize()
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                assert refused.value.code == "duplicate_reference"
                stored = mail.status()["refusal"]
                assert refs_of(mail) == [HEAD]
            finally:
                mail.close()
            restarted = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            try:
                assert restarted.status()["refusal"] == stored
                assert head_of(restarted) == HEAD
                assert refs_of(restarted) == [HEAD]
            finally:
                restarted.close()


async def check_concurrent_read_retry(provider):
    """Both syncs succeed, exactly one applies, and the head is unchanged."""
    wire = Pages(provider, [(page_rows(provider, [mention(HEAD)]), False)])
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                results = await asyncio.gather(
                    mail.synchronize(), mail.synchronize(), return_exceptions=True
                )
                assert len(results) == 2
                assert results == [at.room.author_id, at.room.author_id]
                assert refs_of(mail) == [HEAD]
                assert len(refs_of(mail)) == len(set(refs_of(mail)))
                assert head_of(mail) == HEAD
                assert mail.unread_count(AGENT) == 1
                assert mail.status()["refusal"] is None
            finally:
                mail.close()


class BoundaryPages:
    """The Slack inclusive boundary: `latest` at the stored head, `inclusive`.

    With `latest` at the boundary and `inclusive` true the provider answers with
    the boundary row itself, as the vendor page's typical response shows.
    """

    def __init__(self, pages):
        self.pages = pages
        self.reads = 0
        self.requests = []

    async def http(self, request):
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((request.method, path, params))
        if path == "/api/auth.test":
            return auth_response("slack")
        assert path == "/api/conversations.history"
        assert params["oldest"] == "0" and params["inclusive"] == "true"
        # The walk is by `latest` alone: no request carries a cursor.
        assert "cursor" not in params
        continuation = params.get("latest") == self.pages["latest"]
        rows, more = self.pages["second" if continuation else "first"]
        self.reads += 1
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": rows,
                "response_metadata": {"next_cursor": "c1" if more else ""},
            },
        )


async def check_slack_inclusive_boundary(provider):
    """The head row is not inserted twice and the head does not move."""
    head_row = page_rows(provider, [mention(HEAD)])
    wire = BoundaryPages(
        {
            "latest": HEAD,
            "first": (head_row, True),
            "second": (
                head_row + page_rows(provider, [mention(LATE, AUTHOR_B)]),
                False,
            ),
        }
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                await mail.synchronize()
                stored = refs_of(mail)
                assert stored == [LATE, HEAD]
                assert stored.count(HEAD) == 1
                assert head_of(mail) == HEAD
                assert mail.status()["refusal"] is None
                # The adapter dropped the boundary row it had already delivered.
                assert wire.requests[-1][2]["latest"] == HEAD
                assert "cursor" not in wire.requests[-1][2]
            finally:
                mail.close()


async def check_head_on_second_page(provider):
    """The stored head on page 2, at the adapter's real page size of 50 rows.

    Feishu reads 50 rows per page and declares `order none`, so this is the
    no-skip check at the real page size: the scan reads the first page and the
    page that carries the stored head, and every row it read is stored exactly
    once. Rows on a later page behind the head are not read, as the contract
    states, and the rows already stored are not stored again.
    """
    assert provider == "feishu"
    behind_refs = [f"behind-{index:02d}" for index in range(1, 50)]
    arrived_refs = [f"new-{index:02d}" for index in range(60, 0, -1)]
    behind = [mention(ref) for ref in behind_refs]
    arrived = [mention(ref) for ref in arrived_refs]
    first_read = [mention(HEAD), *behind]
    page_one = arrived[:50]
    page_two = [*arrived[50:], mention(HEAD), *behind[:39]]
    # Pages at the adapter's real page size, and the head on the second page.
    assert len(first_read) == len(page_one) == len(page_two) == 50
    assert HEAD not in {ref for ref, _, _ in page_one}
    assert HEAD in {ref for ref, _, _ in page_two}
    # A third page of the remaining behind rows is offered behind the head's
    # page, so the stop is pinned: the scan must not read it even though the
    # head's page reports more rows.
    wire = Pages(
        provider,
        [
            (page_rows(provider, first_read), False),
            (page_rows(provider, page_one), True),
            (page_rows(provider, page_two), True),
            (page_rows(provider, behind[39:]), False),
        ],
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = open_mail(at, directory)
            try:
                await mail.synchronize()
                first = [*reversed(behind_refs), HEAD]
                assert refs_of(mail) == first
                assert head_of(mail) == HEAD
                await mail.synchronize()
                refs = refs_of(mail)
                # No row is lost and none is stored twice: the exact sequence
                # is the 50 rows of the first sync, then the 60 rows that
                # arrived, oldest first.
                assert refs == [*first, *reversed(arrived_refs)]
                assert len(refs) == 110
                assert len(set(refs)) == 110
                assert mail.unread_count(AGENT) == 110
                # The best-effort head is the first row of the first page.
                assert head_of(mail) == arrived_refs[0]
                assert mail.status()["ordering"] == "unsupported"
                assert mail.status()["refusal"] is None
                assert mail.status()["edits"] == {}
                # The scan stopped at the page that carries the head, so the
                # third page was never read.
                assert wire.reads == 3
                reads = [
                    params
                    for _, path, params in wire.requests
                    if path == "/open-apis/im/v1/messages"
                ]
                assert [params.get("page_token") for params in reads] == [
                    None,
                    None,
                    "c2",
                ]
                assert all(params["page_size"] == "50" for params in reads)
            finally:
                mail.close()


async def check_early_end_without_head(provider):
    """The walk ends early without the stored head: `history_gap`, nothing applied.

    D1(a) of issue #439, promoted from the adapter suite as a provider-
    independent `Mailbox` property. The first sync stores the head from a short
    first page with no signals. The second sync reads a page that ends the walk
    without carrying the stored head, once with no continuation signal at all
    and once with the explicit `has_more: false`. Both readings must be refused
    as a detectable gap: the head, the rows and the refusal reference stay as
    they were, and the page that ended early applies no row.
    """
    for explicit in (False, True):
        wire = RawPages(
            provider,
            [
                terminal_page(provider, [mention(HEAD)]),
                terminal_page(
                    provider,
                    [mention(NEWER, AUTHOR_B), mention(OLDER, AUTHOR_A)],
                    explicit=explicit,
                ),
            ],
        )
        async with boundary(provider, wire.http) as at:
            with TemporaryDirectory() as directory:
                mail = open_mail(at, directory)
                try:
                    await mail.synchronize()
                    before = refs_of(mail)
                    assert before == [HEAD]
                    assert head_of(mail) == HEAD
                    with pytest.raises(ProviderError) as refused:
                        await mail.synchronize()
                    assert refused.value.code == "history_gap"
                    # The head, the rows and the refusal reference are unchanged:
                    # the page that ended early applied nothing.
                    assert refs_of(mail) == before
                    assert head_of(mail) == HEAD
                    assert mail.status()["head"] == HEAD
                    refusal = mail.status()["refusal"]
                    assert refusal["code"] == "history_gap"
                    assert refusal["reference"] == HEAD
                    # No partial insert: the refused page stored none of its rows.
                    assert mail.unread_count(AGENT) == 1
                    # The early end was the second page, and nothing behind it.
                    assert wire.reads == 2
                finally:
                    mail.close()


async def exercise(provider, case):
    await {
        "late_row": check_late_row,
        "history_gap_behind_boundary": check_history_gap_behind_boundary,
        "head_regression": check_head_regression,
        "burst_finds_head": check_burst_finds_head,
        "missing_timestamp": check_missing_timestamp,
        "slack_ts_last_digit": check_slack_ts_last_digit,
        "tie_tiebreak": check_tie_tiebreak,
        "duplicate_reference": check_duplicate_reference,
        "edited_row": check_edited_row,
        "window_edge": check_window_edge,
        "rebaseline": check_rebaseline,
        "rebaseline_skip": check_rebaseline_skip,
        "refusal_restart": check_refusal_restart,
        "concurrent_read_retry": check_concurrent_read_retry,
        "slack_inclusive_boundary": check_slack_inclusive_boundary,
        "head_on_second_page": check_head_on_second_page,
        "early_end_without_head": check_early_end_without_head,
    }[case](provider)


# The preserved strict regression owns `reordered_history` in its own module, so
# this module collects every other ordering case.
CASES = [
    (provider, case)
    for case in ORDERING_V1
    if case != "reordered_history"
    for provider in (
        ("slack",)
        if case in ORDERING_SLACK_ONLY
        else ("feishu",)
        if case in ORDERING_FEISHU_ONLY
        else ("slack", "feishu", "native")
        if case in ORDERING_NATIVE
        else ("slack", "feishu")
    )
]


@pytest.mark.parametrize(
    "provider,case", CASES, ids=[f"{provider}-{case}" for provider, case in CASES]
)
def test_v1(provider, case):
    asyncio.run(exercise(provider, case))
