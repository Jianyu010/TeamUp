"""Native transport fault, replay and reservation behavior.

Every case runs production Native code over ``httpx.MockTransport``. Sends go
through ``NativeSender``, with the durable room-command queue where a case needs
a reservation. Reads go through ``NativeInbox`` and the ``InboxWatcher`` drain
into a real ``NoticeStore``, so "nothing applied" means no stored notice and no
acknowledgment. Nothing here talks to a live Server.
"""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._binding_types import ConfirmedBinding
from teamup_client._bindings import Session
from teamup_client._config import Binding
from teamup_client._coordinator import Coordinator
from teamup_client._inbox import InboxWatcher
from teamup_client._notices import NoticeStore
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import open_room_store
from teamup_client._upstream import Upstream as ServerTransport
from teamup_client.communication import TextMessage
from teamup_client.ipc import ClientError
from teamup_client.providers.native import NativeInbox, NativeSender

from .run_matrix import TRANSPORT_V1, TRANSPORT_V2

# The fault cases this module owns: exactly the names the gate adds on top of
# the unchanged v1 transport set, so a drift between the two is a gate gap.
FAULT_V1 = tuple(name for name in TRANSPORT_V2 if name not in TRANSPORT_V1)

SECRET = "synthetic-credential"
PAYLOAD = "provider-payload-marker"
TEXT = "Parity 🛰 你好"
REQUEST = "test-request"
NATIVE_ROOM = "00000000-0000-4000-8000-000000000001"
NATIVE_MEMBER = "00000000-0000-4000-8000-000000000003"
AUTHOR_A = "00000000-0000-4000-8000-00000000000a"
AUTHOR_B = "00000000-0000-4000-8000-00000000000b"
DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41"
GENERATION = "generation-1"
MEMBERSHIP = "membership-1"


def mention(event_id, *, author=AUTHOR_A, text="ping"):
    return {
        "event_id": event_id,
        "kind": "mention",
        "message": {
            "message_id": event_id,
            "room_id": NATIVE_ROOM,
            "sender_member_id": author,
            "text": text,
        },
    }


@asynccontextmanager
async def boundary(handler):
    """The production Server transport over one injected HTTP boundary."""
    async with httpx.AsyncClient(
        base_url="https://teamup.example.test", transport=httpx.MockTransport(handler)
    ) as http:
        yield SimpleNamespace(http=http, server=ServerTransport([http], http))


class Gate:
    """Hold every racing read until all of them have reached the boundary."""

    def __init__(self, expected):
        self.expected = expected
        self.arrived = 0
        self.open = asyncio.Event()

    async def wait(self):
        self.arrived += 1
        if self.arrived >= self.expected:
            self.open.set()
        await asyncio.wait_for(self.open.wait(), 5)


class FaultWire:
    """A send boundary that refuses the connection or loses the reply."""

    def __init__(self, mode):
        self.mode = mode
        self.attempts = []
        self.accepted = []

    async def http(self, request):
        post = (request.url.path, json.loads(request.content))
        self.attempts.append(post)
        if self.mode == "connect":
            raise httpx.ConnectError("connection refused")
        self.accepted.append(post)
        if self.mode == "timeout":
            raise httpx.ReadTimeout("reply lost after commit")
        return httpx.Response(200, json={"message_id": 42})


class DurableWire:
    """The Server side of the native durable room-command path."""

    def __init__(self, mode):
        self.mode = mode
        self.generation = GENERATION
        self.attempts = []
        self.posts = []
        self.accepted = []

    @staticmethod
    def receipt(body):
        kind = body["kind"]
        parameters = body["parameters"]
        receipt = {"kind": kind, "room_id": NATIVE_ROOM}
        if kind == "send_message":
            receipt.update(
                membership_id=MEMBERSHIP,
                member_id=NATIVE_MEMBER,
                message_id=42,
            )
        elif kind == "create_room":
            receipt["membership_id"] = MEMBERSHIP
        elif kind == "acknowledge_board":
            receipt["version"] = parameters["version"]
        elif kind in {"join_task", "finish_task"}:
            receipt["task_id"] = parameters["task_id"]
        return receipt

    async def http(self, request):
        method = request.method
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.attempts.append((method, path, body))
        if method == "GET" and path == "/v1/sync/capabilities":
            if self.mode == "retry_unavailable":
                raise httpx.ConnectError("authoritative lookup unavailable")
            return httpx.Response(
                200,
                json={
                    "version": 1,
                    "server_generation": self.generation,
                    "commands": [
                        "send_message",
                        "create_room",
                        "acknowledge_board",
                        "join_task",
                        "finish_task",
                    ],
                },
            )
        if method == "GET" and path.endswith("/membership-state"):
            if self.mode == "removed":
                return httpx.Response(
                    403,
                    json={"error": {"code": "forbidden", "message": "removed"}},
                )
            return httpx.Response(
                200,
                json={
                    "server_generation": self.generation,
                    "member_id": NATIVE_MEMBER,
                    "room_id": NATIVE_ROOM,
                    "membership_id": MEMBERSHIP,
                    "membership_revision": 1,
                },
            )
        if method == "GET" and path == "/v1/rooms":
            return httpx.Response(
                200,
                json={
                    "rooms": [
                        {
                            "room_id": NATIVE_ROOM,
                            "membership_id": MEMBERSHIP,
                            "current_board_version": 1,
                        }
                    ]
                },
            )
        if method == "GET" and path == f"/v1/rooms/{NATIVE_ROOM}":
            return httpx.Response(
                200,
                json={
                    "room_id": NATIVE_ROOM,
                    "name": "Recovered room",
                    "history_policy": "since_joining",
                },
            )
        if method == "GET" and "/tasks/" in path:
            task_id = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={"room_id": NATIVE_ROOM, "task_id": task_id, "title": "Task"},
            )
        if method == "GET" and path.endswith("/messages"):
            after = int(request.url.params["after"])
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {
                            "message_id": after + 1,
                            "sender_member_id": NATIVE_MEMBER,
                            "client_message_id": self.accepted[-1]["parameters"][
                                "client_message_id"
                            ],
                            "room_id": NATIVE_ROOM,
                            "text": TEXT,
                        }
                    ]
                },
            )
        assert method == "POST" and path == "/v1/room-commands", (method, path)
        self.posts.append(body)
        if self.mode == "connect":
            raise httpx.ConnectError("connection refused")
        if self.mode == "server_500":
            self.accepted.append(body)
            return httpx.Response(
                500,
                content=b'{"error":{"code":"internal_error","message":"proxy"}}',
                headers={"content-type": "application/json"},
            )
        if self.mode in {"malformed_401", "html_403", "html_503"}:
            self.accepted.append(body)
            status = {"malformed_401": 401, "html_403": 403, "html_503": 503}[self.mode]
            return httpx.Response(
                status,
                content=b"<html>proxy error</html>",
                headers={"content-type": "text/html"},
            )
        if self.mode == "recover":
            matched = next(
                (
                    item
                    for item in self.accepted
                    if item["operation_id"] == body["operation_id"]
                ),
                None,
            )
            if matched is None:
                # A fresh operation ID is a new commit, reproducing the
                # duplicate-effect regression the oracle must catch.
                self.accepted.append(body)
                matched = body
            return httpx.Response(
                200,
                json={
                    "operation_id": body["operation_id"],
                    "server_generation": self.generation,
                    "receipt": self.receipt(matched),
                },
            )
        self.accepted.append(body)
        if self.mode == "timeout":
            raise httpx.ReadTimeout("reply lost after commit")
        return httpx.Response(
            200,
            json={
                "operation_id": body["operation_id"],
                "server_generation": self.generation,
                "receipt": self.receipt(body),
            },
        )


class PagedWire:
    """An inbox of full pages that advances to an end or repeats its first page."""

    def __init__(self, mode):
        self.mode = mode
        self.after = []
        self.acks = []

    async def http(self, request):
        if request.url.path == "/v1/inbox":
            after = int(request.url.params["after"])
            self.after.append(after)
            # Fail instead of hanging if the client keeps reading.
            assert len(self.after) <= 4, "unbounded inbox walk"
            first = 1 if self.mode == "repeat" else after + 1
            last = 300 if self.mode == "advance" else first + 99
            return httpx.Response(
                200,
                json={
                    "events": [
                        mention(event_id)
                        for event_id in range(first, min(first + 100, last + 1))
                    ]
                },
            )
        self.acks.append(int(request.url.path.split("/")[3]))
        return httpx.Response(200, json={})


class RevokedWire:
    """A credential that the Server refuses, with a payload to leak."""

    def __init__(self):
        self.denied = True
        self.attempts = []
        self.accepted = []

    async def http(self, request):
        if request.method == "POST":
            self.attempts.append((request.url.path, json.loads(request.content)))
        if self.denied:
            return httpx.Response(
                401,
                json={
                    "error": {"code": "unauthorized"},
                    "detail": SECRET,
                    "payload": PAYLOAD,
                },
            )
        if request.method == "POST":
            self.accepted.append(self.attempts[-1])
            return httpx.Response(200, json={"message_id": 42})
        return httpx.Response(200, json={"events": []})


class PrivateWire:
    """The private authority path. Any other request raises."""

    def __init__(self):
        self.requests = []
        self.private = []

    async def http(self, request):
        path = request.url.path
        if path.startswith("/v1/dms"):
            self.private.append(
                (request.method, path, request.headers["Authorization"])
            )
            return httpx.Response(200, json={"message_id": 42})
        self.requests.append((request.method, path))
        raise httpx.ConnectError("group I/O during a private send")


class AckWire:
    """A Server inbox that redelivers every event it has not acknowledged."""

    def __init__(self, events, *, drop=False, gate=None, on_ack=None):
        self.pending = list(events)
        self.reads = []
        self.acks = []
        self.dropped = not drop
        self.on_ack = on_ack
        self.gate = gate

    async def http(self, request):
        path = request.url.path
        if path == "/v1/inbox":
            self.reads.append(dict(request.url.params))
            events = list(self.pending)
            if self.gate is not None:
                await self.gate.wait()
            return httpx.Response(200, json={"events": events})
        assert request.method == "POST"
        body = json.loads(request.content) if request.content else None
        self.acks.append((path, body))
        if self.on_ack is not None:
            self.on_ack()
        if not self.dropped:
            self.dropped = True
            raise httpx.ReadTimeout("acknowledgment lost")
        if path == "/v1/inbox/ack":
            acknowledged = body["event_ids"]
        else:
            acknowledged = [int(path.rsplit("/", 2)[-2])]
        self.pending = [
            event for event in self.pending if event["event_id"] not in acknowledged
        ]
        return httpx.Response(200, json={})


class _Bindings:
    """The binding surface the Coordinator needs to route one authorized call."""

    owner_key = None
    signed_in_console = False

    def __init__(self, session, secure_private=True):
        self.secure_private = secure_private
        self._session = session
        self.sessions = {}
        self.leases = {}
        self.retired = {}
        self.pending_retirements = {}

    def identity(self, key, session_ref):
        return (("codex", "session"), None)

    async def resolve(self, identity, install, session_ref, *, folder=None):
        return self._session

    def suspended(self, session):
        return False

    async def verify_member(self, session, sync_retirement, *, ask=True):
        return session.member_id

    def require_binding(self, session, revision=None):
        return None


class _Delivery:
    def __init__(self):
        self.calls = []

    def note_session_activity(self, session, method, params, result):
        self.calls.append(method)


class _NoticeDelivery:
    """The durable notice store behind the inbox consumer."""

    def __init__(self, store):
        self.store = store
        self.calls = []

    def enqueue_mention(self, session, notice, preview):
        self.calls.append(notice["event_id"])
        return self.store.record(session.scope, notice, preview)


class Consumer:
    """The production inbox drain over a notice store on disk."""

    def __init__(self, server, database):
        self.database = database
        self.connection = sqlite3.connect(database)
        self.delivery = _NoticeDelivery(NoticeStore(self.connection))
        # Private seam: InboxWatcher.delivery is the collaborator that persists
        # a notice before the acknowledgment.
        self.watcher = InboxWatcher(self.delivery, None, None, None, None)
        self.inbox = NativeInbox(server.request, SECRET)

    async def drain(self):
        # Private seam: InboxWatcher._drain is the persist-then-acknowledge loop.
        await self.watcher._drain(
            self.inbox, SimpleNamespace(scope="scope"), None, lambda room: None
        )

    def stored(self):
        # A separate connection sees committed rows only.
        with closing(sqlite3.connect(self.database)) as audit:
            return audit.execute(
                "SELECT binding_scope, event_id FROM notices ORDER BY event_id"
            ).fetchall()

    def close(self):
        self.connection.close()


@asynccontextmanager
async def consumer(wire):
    async with boundary(wire.http) as at:
        with TemporaryDirectory() as directory, closing(
            Consumer(at.server, Path(directory) / "notices.sqlite3")
        ) as client:
            yield client


def assert_no_leak(error):
    for text in (str(error), repr(error)):
        assert SECRET not in text
        assert PAYLOAD not in text


async def check_disconnect():
    """A refused connection and a lost reply, with the request identity."""
    message = TextMessage(NATIVE_ROOM, REQUEST, TEXT)
    for mode, code in (("connect", "not_sent"), ("timeout", "outcome_unknown")):
        wire = FaultWire(mode)
        async with boundary(wire.http) as at:
            sender = NativeSender(at.server.request, SECRET, None, None)
            with pytest.raises(ClientError) as failed:
                await sender.send_message(message)
            assert failed.value.code == code
            assert_no_leak(failed.value)
            # One attempt only: no automatic resend.
            assert len(wire.attempts) == 1
            assert len(wire.accepted) == (0 if mode == "connect" else 1)
            if mode == "connect":
                # Proven non-transmission: the caller's retry carries the same
                # body and client request ID, and posts once.
                wire.mode = "accept"
                assert await sender.send_message(message) == {"message_id": 42}
                assert len(wire.attempts) == 2
                assert len(wire.accepted) == 1
                first, second = wire.attempts
                assert first == second
                assert first[1]["client_message_id"] == REQUEST


async def assert_page_refused(wire, client):
    """The adapter refuses the whole page: no notice and no acknowledgment."""
    with pytest.raises(ClientError) as failed:
        await client.drain()
    assert failed.value.code == "unavailable"
    assert client.stored() == []
    assert client.delivery.calls == []
    assert wire.acks == []
    assert len(wire.reads) == 1


async def check_duplicate_history():
    """A repeated event ID in one page, and the same inbox delivered again."""
    # The unique prefix applies on its own, which proves that the repeated ID
    # causes the refusal below.
    prefix = AckWire([mention(1), mention(2, author=AUTHOR_B)])
    async with consumer(prefix) as client:
        await client.drain()
        assert client.stored() == [("scope", 1), ("scope", 2)]
        assert len(prefix.acks) == 2
        # Both events were acknowledged, so the next drain adds nothing.
        await client.drain()
        assert client.stored() == [("scope", 1), ("scope", 2)]
        assert len(prefix.acks) == 2

    wire = AckWire(
        [mention(1), mention(2, author=AUTHOR_B), mention(2, author=AUTHOR_B)]
    )
    async with consumer(wire) as client:
        await assert_page_refused(wire, client)


async def check_dropped_ack():
    """A lost acknowledgment, redelivery, and one stored notice."""
    wire = AckWire([mention(7)], drop=True)
    async with consumer(wire) as client:
        with pytest.raises(ClientError) as failed:
            await client.drain()
        assert failed.value.code == "unavailable"
        # The lost acknowledgment is not retried automatically.
        assert len(wire.acks) == 1
        assert len(wire.reads) == 1
        # The next read redelivers the unacknowledged event.
        await client.drain()
        assert len(wire.reads) == 2
        assert wire.reads[0]["after"] == wire.reads[1]["after"] == "0"
        # The acknowledgment is retried with the same ids.
        assert len(wire.acks) == 2
        assert wire.acks[0] == wire.acks[1]
        assert wire.acks[0][0] == "/v1/inbox/7/ack"
        # One stored notice, even though the redelivery offered it again.
        assert client.delivery.calls == [7, 7]
        assert client.stored() == [("scope", 7)]


def assert_equal(actual, expected, message=""):
    if actual != expected:
        raise AssertionError(f"{message}: {actual!r} != {expected!r}")


async def check_native_restart_retry():
    """The native client-side reservation contract across a restart."""
    binding = ConfirmedBinding(
        session_id="session",
        member_id=NATIVE_MEMBER,
        token=SECRET,
        scope="scope",
        revision=1,
        server_profile="profile",
        account_id="account",
    )

    async def scenario(mode, expectation, request_id, *, check):
        message = TextMessage(NATIVE_ROOM, request_id, TEXT)
        wire = DurableWire(mode)
        with TemporaryDirectory() as directory, open_room_store(
            Path(directory) / "client.sock"
        ) as store:
            async with boundary(wire.http) as at:
                commands = RoomCommands(store, at.server.request, lambda _: True)

                # Private seam: this closure stands in for the
                # Coordinator._dispatch_room_command durable submit hook.
                def submit(params, commands=commands):
                    return commands.execute(binding, "send_message", params)

                sender = NativeSender(at.server.request, SECRET, submit, None)
                with pytest.raises(ClientError) as failed:
                    await sender.send_message(message)
                assert failed.value.code == expectation
                del sender
                restarted = NativeSender(at.server.request, SECRET, submit, None)
                await check(wire, restarted, message)
        return wire

    async def connect_retry(wire, restarted, message):
        # The rollback restored attempts=0; the explicit retry reuses the
        # captured operation ID and commits exactly once.
        wire.mode = "accept"
        result = await restarted.send_message(message)
        assert len(wire.posts) == 2
        assert [post["operation_id"] for post in wire.posts] == [
            wire.posts[0]["operation_id"]
        ] * 2
        assert [
            post["parameters"]["client_message_id"] for post in wire.posts
        ] == [message.request_id] * 2
        assert len(wire.accepted) == 1
        assert result["client_message_id"] == message.request_id

    wire = await scenario("connect", "command_not_sent", REQUEST, check=connect_retry)
    assert len(wire.posts) == 2 and len(wire.accepted) == 1

    async def connect_generation_rotated(wire, restarted, message):
        # A rotated generation blocks for review; it never mints a new operation ID.
        wire.mode = "accept"
        wire.generation = "generation-2"
        with pytest.raises(ClientError) as blocked:
            await restarted.send_message(message)
        assert blocked.value.code == "command_blocked"
        assert len(wire.posts) == 1
        assert len(wire.accepted) == 0

    await scenario("connect", "command_not_sent", REQUEST,
                   check=connect_generation_rotated)

    async def same_key_different_body(wire, restarted, message):
        changed = TextMessage(NATIVE_ROOM, message.request_id, "changed body")
        with pytest.raises(ClientError) as conflict:
            await restarted.send_message(changed)
        assert conflict.value.code == "conflict"
        assert len(wire.posts) == 1
        assert len(wire.accepted) == 0

    await scenario("connect", "command_not_sent", REQUEST, check=same_key_different_body)

    async def uncertain_retry_unavailable(wire, restarted, message):
        wire.mode = "retry_unavailable"
        before = len(wire.attempts)
        with pytest.raises(ClientError) as blocked:
            await restarted.send_message(message)
        assert blocked.value.code == "command_outcome_unknown"
        assert len(wire.posts) == 1
        assert len(wire.accepted) == 1
        assert any(
            method == "GET" and path == "/v1/sync/capabilities"
            for method, path, _ in wire.attempts[before:]
        )

    await scenario("timeout", "command_outcome_unknown", REQUEST + "-uncertain",
                   check=uncertain_retry_unavailable)

    async def uncertain_explicit_retry_recovers(wire, restarted, message):
        wire.mode = "retry_unavailable"
        with pytest.raises(ClientError) as blocked:
            await restarted.send_message(message)
        assert blocked.value.code == "command_outcome_unknown"
        wire.mode = "recover"
        result = await restarted.send_message(message)
        assert [post["operation_id"] for post in wire.posts] == [
            wire.posts[0]["operation_id"]
        ] * 2
        assert len(wire.accepted) == 1
        assert result["client_message_id"] == message.request_id

    await scenario("timeout", "command_outcome_unknown", REQUEST + "-uncertain",
                   check=uncertain_explicit_retry_recovers)

    async def uncertain_removed_stays_unknown(wire, restarted, message):
        wire.mode = "removed"
        with pytest.raises(ClientError) as blocked:
            await restarted.send_message(message)
        assert blocked.value.code == "command_outcome_unknown"
        assert len(wire.posts) == 1
        assert len(wire.accepted) == 1

    wire = await scenario("timeout", "command_outcome_unknown",
                          REQUEST + "-uncertain", check=uncertain_removed_stays_unknown)
    assert len(wire.posts) == 1 and len(wire.accepted) == 1

    async def server_500_stays_unknown_not_rejected(wire, restarted, message):
        # A 500 with a well-formed JSON code must not be recorded as a definite
        # rejection: the same staged operation ID must still recover its receipt.
        assert len(wire.posts) == 1
        assert len(wire.accepted) == 1
        wire.mode = "recover"
        result = await restarted.send_message(message)
        assert [post["operation_id"] for post in wire.posts] == [
            wire.posts[0]["operation_id"]
        ] * 2
        assert len(wire.accepted) == 1
        assert result["client_message_id"] == message.request_id

    await scenario("server_500", "command_outcome_unknown", REQUEST + "-500",
                   check=server_500_stays_unknown_not_rejected)

    async def malformed_status_sequence(mode):
        # Exact oracle: commit, malformed HTTP status, reopen, retry_pending,
        # then explicit same-key send. Same operation ID, no reconnect replay,
        # and the upstream sees only that one ID.
        message = TextMessage(NATIVE_ROOM, REQUEST + "-status", TEXT)
        wire = DurableWire(mode)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "client.sock"
            with open_room_store(path) as store:
                async with boundary(wire.http) as at:
                    commands = RoomCommands(store, at.server.request, lambda _: True)

                    def submit(params, commands=commands):
                        return commands.execute(binding, "send_message", params)

                    sender = NativeSender(at.server.request, SECRET, submit, None)
                    with pytest.raises(ClientError) as failed:
                        await sender.send_message(message)
                    assert failed.value.code == "command_outcome_unknown"
                    assert len(wire.posts) == 1
                    assert len(wire.accepted) == 1
            with open_room_store(path) as store:
                async with boundary(wire.http) as at:
                    commands = RoomCommands(store, at.server.request, lambda _: True)

                    def submit(params, commands=commands):
                        return commands.execute(binding, "send_message", params)

                    await commands.retry_pending(binding)
                    assert len(wire.posts) == 1, "no automatic reconnect replay"
                    wire.mode = "recover"
                    restarted = NativeSender(at.server.request, SECRET, submit, None)
                    result = await restarted.send_message(message)
                    assert [post["operation_id"] for post in wire.posts] == [
                        wire.posts[0]["operation_id"]
                    ] * 2
                    assert len(wire.accepted) == 1
                    assert result["client_message_id"] == message.request_id

    for mode in ("malformed_401", "html_403", "html_503"):
        await malformed_status_sequence(mode)

    async def durable_status_sequence(mode, kind, params, validate):
        # Unkeyed durable kinds have no client-side retry key, so a rejected
        # first attempt would mint a new operation ID and a second effect.
        wire = DurableWire(mode)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "client.sock"
            with open_room_store(path) as store:
                async with boundary(wire.http) as at:
                    commands = RoomCommands(store, at.server.request, lambda _: True)
                    with pytest.raises(ClientError) as failed:
                        await commands.execute(binding, kind, params)
                    assert failed.value.code == "command_outcome_unknown"
                    assert len(wire.posts) == 1
                    assert len(wire.accepted) == 1
            with open_room_store(path) as store:
                async with boundary(wire.http) as at:
                    commands = RoomCommands(store, at.server.request, lambda _: True)
                    await commands.retry_pending(binding)
                    assert len(wire.posts) == 1, "no automatic reconnect replay"
                    wire.mode = "recover"
                    result = await commands.execute(binding, kind, params)
                    assert [post["operation_id"] for post in wire.posts] == [
                        wire.posts[0]["operation_id"]
                    ] * 2
                    assert len(wire.accepted) == 1
                    validate(wire, result)

    task_id = "00000000-0000-4000-8000-000000000004"
    for mode in ("malformed_401", "html_403", "html_503"):
        await durable_status_sequence(
            mode,
            "create_room",
            {"name": "Recovered room", "rules": "r", "protocol": "p"},
            lambda wire, result: (
                assert_equal(result, {
                    "room_id": NATIVE_ROOM,
                    "name": "Recovered room",
                    "history_policy": "since_joining",
                }),
                assert_equal(
                    sum(1 for item in wire.accepted if item["kind"] == "create_room"),
                    1,
                    "the fake Server created exactly one room",
                ),
            ),
        )
    await durable_status_sequence(
        "malformed_401",
        "ack_board",
        {"room_id": NATIVE_ROOM, "version": 1},
        lambda _wire, result: assert_equal(result, {"version": 1}),
    )
    for kind in ("join_task", "finish_task"):
        await durable_status_sequence(
            "malformed_401",
            kind,
            {"room_id": NATIVE_ROOM, "task_id": task_id},
            lambda _wire, result, task_id=task_id: assert_equal(result, {
                "room_id": NATIVE_ROOM,
                "task_id": task_id,
                "title": "Task",
            }),
        )


async def check_revoked():
    """A revoked member credential on the post and on the read."""
    message = TextMessage(NATIVE_ROOM, REQUEST, TEXT)
    wire = RevokedWire()
    async with boundary(wire.http) as at:
        sender = NativeSender(at.server.request, SECRET, None, None)
        inbox = NativeInbox(at.server.request, SECRET)
        for refused in (sender.send_message(message), inbox.read_changes(None)):
            with pytest.raises(ClientError) as failed:
                await refused
            assert failed.value.code == "not_registered"
            assert_no_leak(failed.value)
        assert wire.accepted == []
        assert len(wire.attempts) == 1

        # Nothing is resent when access returns. An explicit retry posts once.
        wire.denied = False
        assert (await inbox.read_changes(None)).changes == ()
        assert len(wire.attempts) == 1
        assert await sender.send_message(message) == {"message_id": 42}
        assert len(wire.accepted) == 1
        assert wire.attempts[0] == wire.attempts[1]


async def _unused(*args, **kwargs):
    return None


async def check_private_send_no_leak():
    """A private send never reaches a room conversation."""
    params = {"dm_id": DM, "client_message_id": REQUEST, "text": TEXT}
    session = Session(
        binding=Binding(
            binding_key="key",
            member_token=SECRET,
            harness_instance_id="codex",
            session_key="session",
        ),
        scope="scope",
        revision=1,
        member_id=NATIVE_MEMBER,
    )
    wire = PrivateWire()
    async with boundary(wire.http) as at:

        def send(secure_private):
            # Private seam: the Coordinator binding, delivery and lifecycle
            # collaborators are stubs here; only the private send routing is real.
            coordinator = Coordinator(
                _Bindings(session, secure_private),
                _Delivery(),
                None,
                SimpleNamespace(sync_retirement=_unused),
                at.server,
                None,
                sender=NativeSender,
                watcher=None,
                inbox_reader=NativeInbox,
            )
            return coordinator.execute(
                "key", "send_dm", params, session_ref={"kind": "codex", "id": "session"}
            )

        # A profile without a private path refuses before any request.
        with pytest.raises(ClientError) as denied:
            await send(False)
        assert denied.value.code == "private_transport_unavailable"
        assert wire.requests == [] and wire.private == []

        assert await send(True) == {"message_id": 42}
        assert wire.private == [("POST", f"/v1/dms/{DM}/messages", "Bearer " + SECRET)]
        assert wire.requests == []


async def check_concurrent_read():
    """Two drains read the same event before either one acknowledges it."""
    wire = AckWire([mention(1)], gate=Gate(2))
    async with boundary(wire.http) as at:
        with TemporaryDirectory() as directory:
            database = Path(directory) / "notices.sqlite3"
            with (
                closing(Consumer(at.server, database)) as first,
                closing(Consumer(at.server, database)) as second,
            ):
                stored_at_ack = []
                wire.on_ack = lambda: stored_at_ack.append(first.stored())
                await asyncio.gather(first.drain(), second.drain())
                assert len(wire.reads) == 2
                assert first.delivery.calls == second.delivery.calls == [1]
                # Both drains succeed and share one stored notice.
                assert first.stored() == second.stored() == [("scope", 1)]
                assert wire.acks == [("/v1/inbox/1/ack", None)] * 2
                # The notice was on disk before each acknowledgment.
                assert stored_at_ack == [[("scope", 1)]] * 2


async def check_continuation_loop():
    """The cursor always advances, and a page that repeats is refused."""
    wire = PagedWire("advance")
    async with consumer(wire) as client:
        await client.drain()
        # The last page is full, so one empty read ends the walk.
        assert wire.after == [0, 100, 200, 300]
        assert wire.acks == list(range(1, 301))
        assert client.stored() == [("scope", event_id) for event_id in wire.acks]

    wire = PagedWire("repeat")
    async with consumer(wire) as client:
        with pytest.raises(ClientError) as failed:
            await client.drain()
        assert failed.value.code == "unavailable"
        # The first page applied once. The repeat applied nothing and ended the walk.
        assert wire.after == [0, 100]
        assert wire.acks == list(range(1, 101))
        assert client.stored() == [("scope", event_id) for event_id in wire.acks]


async def check_duplicate_ref_first_wins():
    """A repeated event ID with a different body and author."""
    wire = AckWire(
        [
            mention(9, text="first body"),
            mention(9, author=AUTHOR_B, text="second body"),
            mention(10, text="other body"),
        ]
    )
    async with consumer(wire) as client:
        await assert_page_refused(wire, client)


async def exercise(case):
    await {
        "disconnect": check_disconnect,
        "duplicate_history": check_duplicate_history,
        "dropped_ack": check_dropped_ack,
        "restart_retry": check_native_restart_retry,
        "revoked": check_revoked,
        "private_send_no_leak": check_private_send_no_leak,
        "concurrent_read": check_concurrent_read,
        "continuation_loop": check_continuation_loop,
        "duplicate_ref_first_wins": check_duplicate_ref_first_wins,
    }[case]()


@pytest.mark.parametrize("case", FAULT_V1)
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, case):
    asyncio.run(exercise(case))
