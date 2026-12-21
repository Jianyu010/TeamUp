"""Transport fault, replay and reservation behavior at the bound provider boundary.

Every case runs the real adapter over an injected transport boundary:
``httpx.MockTransport`` for Slack and Feishu, and a ``ServerTransport`` over a
``MockTransport`` for native. The ``Mailbox`` supplies the durable reservation,
the timeline and the local checkpoint, and the ``RoomBackend`` supplies the
private denial. Nothing here talks to a live provider.

Ordering evidence used by the cases that observe the Mailbox head:

* E1 page position under the declared ``Page.order``. Slack reads the
  ``oldest``/``latest`` form and declares ``contract_newest_first``; Feishu and
  native declare ``order none``, so the Mailbox keeps today's best-effort head,
  the first change of the first page, with no ordering claim.
* E2 an explicit provider timestamp. Slack normalizes ``ts`` into ``ordered_at``;
  Feishu and native carry none.
* E3 a continuation boundary. The Mailbox stops a replay at the stored head
  reference.

No case compares opaque provider references as timestamps. ``reordered_history``
is collected by its own module and joins this gate with the core ordering fix on
issue #415 / task #30.
"""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._binding_types import ConfirmedBinding
from teamup_client._bindings import Session
from teamup_client._config import Binding
from teamup_client._coordinator import Coordinator
from teamup_client._external import Mailbox
from teamup_client._inbox import InboxWatcher
from teamup_client._notices import NoticeStore
from teamup_client._room_backend import RoomBackend
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import open_room_store
from teamup_client._upstream import Upstream as ServerTransport
from teamup_client.communication import ProviderError, TextMessage
from teamup_client.ipc import ClientError
from teamup_client.providers.feishu import Feishu
from teamup_client.providers.native import NativeInbox, NativeSender
from teamup_client.providers.slack import Slack

from .run_matrix import PROVIDERS, TRANSPORT_V1, TRANSPORT_V2

# The fault cases this module owns: exactly the names the gate adds on top of
# the unchanged v1 transport set, so a drift between the two is a gate gap.
FAULT_V1 = tuple(name for name in TRANSPORT_V2 if name not in TRANSPORT_V1)

ROOM = "bound-room"
SECRET = "synthetic-credential"
PAYLOAD = "provider-payload-marker"
TEXT = "Parity 🛰 你好"
REQUEST = "test-request"
AGENT = "pilot"
PEER = "peer"

NATIVE_ROOM = "00000000-0000-4000-8000-000000000001"
NATIVE_AUTHOR = "00000000-0000-4000-8000-000000000002"
NATIVE_MEMBER = "00000000-0000-4000-8000-000000000003"
# Native only keeps an author it can read as a member id, so every fixture
# author in this module is a UUID.
AUTHOR_A = "00000000-0000-4000-8000-00000000000a"
AUTHOR_B = "00000000-0000-4000-8000-00000000000b"
DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41"

FEISHU_TOKEN = "/open-apis/auth/v3/tenant_access_token/internal"
GROUP_POSTS = {"slack": "/api/chat.postMessage", "feishu": "/open-apis/im/v1/messages"}
GENERATION = "generation-1"
MEMBERSHIP = "membership-1"


def wire_text(sender, target, body):
    """The header the Mailbox puts on every outgoing room message."""
    return f"[TeamUp {sender} -> {target}]\n{body}"


def native_event(event_id, text, *, author=NATIVE_AUTHOR, message_id=None):
    return {
        "event_id": event_id,
        "kind": "message",
        "message": {
            "message_id": event_id if message_id is None else message_id,
            "room_id": NATIVE_ROOM,
            "sender_member_id": author,
            "text": text,
        },
    }


def page_rows(provider, rows):
    """Shape (reference, author, text) triples the way each provider returns them."""
    if provider == "slack":
        return [
            {"type": "message", "ts": ref, "text": text, "bot_id": author}
            for ref, author, text in rows
        ]
    if provider == "feishu":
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
    return [native_event(ref, text, author=author) for ref, author, text in rows]


def auth_response(provider):
    if provider == "slack":
        return httpx.Response(
            200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
        )
    return httpx.Response(
        200, json={"code": 0, "tenant_access_token": "tenant", "expire": 900}
    )


def receipt_response(provider):
    if provider == "slack":
        return httpx.Response(200, json={"ok": True, "ts": "42", "channel": ROOM})
    if provider == "feishu":
        return httpx.Response(
            200, json={"code": 0, "data": {"message_id": "42", "chat_id": ROOM}}
        )
    return httpx.Response(200, json={"message_id": 42})


def is_auth_path(provider, path):
    if provider == "slack":
        return path == "/api/auth.test"
    if provider == "feishu":
        return path == FEISHU_TOKEN
    return False


class NativeRoom:
    """The real native adapters wired behind the Mailbox boundary.

    Fixture seam: the production client never puts NativeInbox and NativeSender
    behind a Mailbox, so this composition exists only for these cases.
    """

    def __init__(self, request, token, author=NATIVE_AUTHOR):
        self._inbox = NativeInbox(request, token)
        self._sender = NativeSender(request, token, None, None)
        self.author_id = author

    async def authorize(self):
        # Native carries the member credential on every request; it has no
        # separate authorize step.
        return None

    async def read_changes(self, checkpoint):
        return await self._inbox.read_changes(checkpoint)

    async def send_message(self, message):
        try:
            receipt = await self._sender.send_message(message)
        except ClientError as exc:
            # Fixture-only translation: the production Native adapter raises
            # ClientError while the external Mailbox contract uses ProviderError.
            raise ProviderError(exc.code) from None
        # Give the external Mailbox a canonical text receipt; it stores text
        # unchanged and production Native never goes through the Mailbox.
        return json.dumps(receipt, sort_keys=True, separators=(",", ":"))


@asynccontextmanager
async def boundary(provider, handler):
    """The real adapter over one injected transport boundary."""
    mock = httpx.MockTransport(handler)
    if provider == "native":
        async with httpx.AsyncClient(
            base_url="https://teamup.example.test", transport=mock
        ) as http:
            server = ServerTransport([http], http)
            yield SimpleNamespace(
                http=http,
                server=server,
                room=NativeRoom(server.request, SECRET),
                room_id=NATIVE_ROOM,
            )
        return
    async with httpx.AsyncClient(transport=mock) as http:
        adapter = (
            Slack(http, SECRET, "workspace", ROOM)
            if provider == "slack"
            else Feishu(http, SECRET, "workspace", ROOM)
        )
        yield SimpleNamespace(http=http, server=None, room=adapter, room_id=ROOM)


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

    def __init__(self, provider, mode):
        self.provider = provider
        self.mode = mode
        self.attempts = []
        self.accepted = []

    async def http(self, request):
        path = request.url.path
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        body = json.loads(request.content)
        self.attempts.append((path, body))
        if self.mode == "connect":
            raise httpx.ConnectError("connection refused")
        self.accepted.append((path, body))
        if self.mode == "timeout":
            raise httpx.ReadTimeout("reply lost after commit")
        return receipt_response(self.provider)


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


class Replay:
    """One provider page, served again for every read."""

    def __init__(self, provider, rows, *, gate=None):
        self.provider = provider
        self.rows = rows
        self.gate = gate
        self.reads = 0
        self.requests = []

    async def http(self, request):
        path = request.url.path
        self.requests.append((request.method, path))
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        if self.gate is not None:
            await self.gate.wait()
        self.reads += 1
        if self.provider == "slack":
            assert path == "/api/conversations.history"
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": self.rows,
                    "response_metadata": {"next_cursor": ""},
                },
            )
        if self.provider == "feishu":
            assert path == GROUP_POSTS["feishu"]
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"items": self.rows, "has_more": False, "page_token": ""},
                },
            )
        assert path == "/v1/inbox"
        return httpx.Response(200, json={"events": self.rows})


class CursorWire:
    """A page chain that repeats one cursor or never terminates."""

    def __init__(self, provider, mode):
        self.provider = provider
        self.mode = mode
        self.reads = 0

    async def http(self, request):
        path = request.url.path
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        self.reads += 1
        if self.provider == "native":
            after = int(request.url.params.get("after", "0"))
            first = 1 if self.mode == "repeat" else after + 1
            events = [
                {
                    "event_id": first + offset,
                    "kind": "message",
                    "message": {"room_id": NATIVE_ROOM, "text": "noise"},
                }
                for offset in range(100)
            ]
            return httpx.Response(200, json={"events": events})
        cursor = "c1" if self.mode == "repeat" else f"c{self.reads}"
        if self.provider == "slack":
            # Slack walks by `latest` alone and never sends a cursor: the
            # repeat mode answers with the boundary row alone, and the cap mode
            # answers with one older row per read.
            latest = request.url.params.get("latest")
            assert "cursor" not in request.url.params
            if self.mode == "repeat":
                rows = [
                    {
                        "type": "message",
                        "ts": latest or "1700000000.999999",
                        "text": "",
                        "bot_id": "B1",
                    }
                ]
            else:
                rows = []
                if latest:
                    rows.append(
                        {"type": "message", "ts": latest, "text": "", "bot_id": "B1"}
                    )
                rows.append(
                    {
                        "type": "message",
                        "ts": f"1700000000.{999999 - self.reads:06d}",
                        "text": "",
                        "bot_id": "B1",
                    }
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": rows,
                    "response_metadata": {"next_cursor": cursor},
                },
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"items": [], "has_more": True, "page_token": cursor},
            },
        )


class RevokedWire:
    """A credential that is refused at the provider, with a payload to leak."""

    def __init__(self, provider, denial):
        self.provider = provider
        self.denial = denial
        self.denied = True
        self.attempts = []
        self.accepted = []

    def refusal(self):
        if self.provider == "slack":
            return httpx.Response(
                200,
                json={
                    "ok": False,
                    "error": self.denial,
                    "detail": SECRET,
                    "payload": PAYLOAD,
                },
            )
        if self.provider == "feishu":
            return httpx.Response(
                400,
                json={
                    "code": 230027,
                    "msg": "app revoked",
                    "detail": SECRET,
                    "payload": PAYLOAD,
                },
            )
        return httpx.Response(
            401,
            json={
                "error": {"code": "unauthorized"},
                "detail": SECRET,
                "payload": PAYLOAD,
            },
        )

    async def http(self, request):
        path = request.url.path
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        if self.denied:
            if request.method == "POST":
                self.attempts.append(path)
            return self.refusal()
        if request.method == "POST":
            body = json.loads(request.content)
            self.attempts.append(path)
            self.accepted.append((path, body))
            return receipt_response(self.provider)
        if self.provider == "slack":
            return httpx.Response(
                200,
                json={"ok": True, "messages": [], "response_metadata": {"next_cursor": ""}},
            )
        return httpx.Response(
            200, json={"code": 0, "data": {"items": [], "has_more": False}}
        )


class GroupWire:
    """A group conversation that raises on every request."""

    def __init__(self, provider):
        self.provider = provider
        self.requests = []

    async def http(self, request):
        self.requests.append((request.method, request.url.path))
        raise httpx.ConnectError("group I/O during a private send")


class PrivateWire:
    """The private authority path beside a group wire that raises."""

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

    def __init__(self, events):
        self.pending = list(events)
        self.reads = []
        self.acks = []
        self.dropped = False

    async def http(self, request):
        path = request.url.path
        if path == "/v1/inbox":
            self.reads.append(dict(request.url.params))
            return httpx.Response(200, json={"events": list(self.pending)})
        assert request.method == "POST"
        body = json.loads(request.content) if request.content else None
        self.acks.append((path, body))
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
    secure_private = True

    def __init__(self, session):
        self._session = session
        self.sessions = {}
        self.leases = {}
        self.retired = {}
        self.pending_retirements = {}

    def identity(self, key, session_ref):
        return (("codex", "session"), None)

    async def resolve(self, identity, install, session_ref):
        return self._session

    def suspended(self, session):
        return False

    async def verify_member(self, session, sync_retirement):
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


def rows_of(mail):
    # Private seam: mail.timeline is public, but it exposes the stored rows.
    return [(row[0], row[1], row[2], row[3], row[5]) for row in mail.timeline(limit=50)]


def head_of(mail):
    # Private seam: the Mailbox owns this sqlite handle (mail.db); a refactor of
    # _external.Mailbox that renames it must update this helper.
    row = mail.db.execute("SELECT ref FROM timeline_progress").fetchone()
    return row[0] if row else None


async def check_disconnect(provider):
    """A refused connection and a lost reply, with the reservation and the ids."""
    for mode, request_id in (("connect", REQUEST), ("timeout", REQUEST + "-lost")):
        wire = FaultWire(provider, mode)
        async with boundary(provider, wire.http) as at:
            with TemporaryDirectory() as directory:
                mail = Mailbox(
                    at.room, Path(directory) / "outgoing", "scope", at.room_id, AGENT
                )
                try:
                    native = provider == "native"
                    with pytest.raises(ProviderError) as failed:
                        await mail.send(PEER, TEXT, request_id)
                    # Proven non-transmission is not_sent everywhere; a lost reply is
                    # outcome_unknown everywhere. Native uses the same vocabulary.
                    assert failed.value.code == (
                        "not_sent" if mode == "connect" else "outcome_unknown"
                    )
                    assert SECRET not in str(failed.value)
                    assert PAYLOAD not in str(failed.value)
                    # One attempt only: no automatic resend.
                    assert len(wire.attempts) == 1
                    assert len(wire.accepted) == (0 if mode == "connect" else 1)

                    wire.mode = "accept"
                    if mode == "connect":
                        # The reservation was released, so the caller's retry
                        # carries the same client request id and posts once.
                        receipt = await mail.send(PEER, TEXT, request_id)
                        if native:
                            assert receipt == {
                                "message_id": json.dumps(
                                    {"message_id": 42},
                                    sort_keys=True,
                                    separators=(",", ":"),
                                )
                            }
                        else:
                            assert receipt == {"message_id": "42"}
                        assert len(wire.attempts) == 2
                        assert len(wire.accepted) == 1
                        first, second = wire.attempts
                        if provider == "feishu":
                            assert first[1]["uuid"] == second[1]["uuid"]
                        elif provider == "native":
                            # The Mailbox derives one wire request id; the retry
                            # must carry the identical body and id.
                            assert first[1] == second[1]
                            assert first[1]["client_message_id"]
                        else:
                            # Slack carries no request id on the wire; the
                            # identical body plus one reservation key is the
                            # evidence that the retry reused the same request.
                            assert first == second
                    else:
                        # An uncertain outcome stays uncertain: a defined error
                        # and no second effect, never a resend.
                        with pytest.raises(ProviderError) as blocked:
                            await mail.send(PEER, TEXT, request_id)
                        assert blocked.value.code == "outcome_unknown"
                        assert len(wire.attempts) == 1
                        assert len(wire.accepted) == (0 if mode == "connect" else 1)
                finally:
                    mail.close()


async def check_duplicate_history(provider):
    """A repeated reference in one page, then the same page replayed."""
    native = provider == "native"
    if native:
        # Ascending ids with the second id repeated, so the refusal comes from
        # the duplicate and not from a descending page.
        rows = page_rows(
            provider,
            [
                (1, AUTHOR_A, wire_text("peer", AGENT, "first")),
                (2, AUTHOR_B, wire_text("peer", AGENT, "second")),
                (2, AUTHOR_B, wire_text("peer", AGENT, "second")),
            ],
        )
    else:
        rows = page_rows(
            provider,
            [
                ("2", AUTHOR_B, wire_text("peer", AGENT, "second")),
                ("1", AUTHOR_A, wire_text("peer", AGENT, "first")),
                ("1", AUTHOR_A, wire_text("peer", AGENT, "first")),
            ],
        )
    if native:
        # The unique (1, 2) prefix applies on its own from the same checkpoint,
        # which proves the later refusal is caused by the repeated id.
        prefix = Replay(
            provider,
            page_rows(
                provider,
                [
                    (1, AUTHOR_A, wire_text("peer", AGENT, "first")),
                    (2, AUTHOR_B, wire_text("peer", AGENT, "second")),
                ],
            ),
        )
        async with boundary(provider, prefix.http) as at_prefix:
            with TemporaryDirectory() as directory:
                mail = Mailbox(
                    at_prefix.room,
                    Path(directory) / "history",
                    "scope",
                    at_prefix.room_id,
                    AGENT,
                )
                try:
                    await mail.synchronize()
                    applied_prefix = rows_of(mail)
                    assert len(applied_prefix) == 2
                    # Both prefix events are applied, and the head is one of
                    # them. Which one is the head follows the Mailbox's
                    # newest-first assumption for a native ascending page, so
                    # the assertion does not pin that choice.
                    assert {str(row[1]) for row in applied_prefix} == {"1", "2"}
                    assert head_of(mail) in {
                        applied_prefix[0][1],
                        applied_prefix[-1][1],
                    }
                    assert prefix.reads == 1
                finally:
                    mail.close()
    wire = Replay(provider, rows)
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = Mailbox(
                at.room, Path(directory) / "history", "scope", at.room_id, AGENT
            )
            try:
                if native:
                    # The same page with the repeated id is refused by the
                    # adapter's monotonic guard at the duplicate, so nothing
                    # reaches the Mailbox.
                    with pytest.raises(ClientError) as failed:
                        await mail.synchronize()
                    assert failed.value.code == "unavailable"
                    assert rows_of(mail) == []
                    assert head_of(mail) is None
                    assert wire.reads == 1
                    return
                await mail.synchronize()
                applied = rows_of(mail)
                assert [row[1] for row in applied] == ["1", "2"]
                assert len(applied) == 2
                assert mail.unread_count(AGENT) == 2
                head = head_of(mail)
                assert head == "2"
                # The provider replays the same page.
                await mail.synchronize()
                assert rows_of(mail) == applied
                assert mail.unread_count(AGENT) == 2
                assert head_of(mail) == head
                assert wire.reads == 2
            finally:
                mail.close()


async def check_dropped_ack(provider):
    """A lost acknowledgment, redelivery, and the durable local checkpoint."""
    if provider == "native":
        event = {
            "event_id": 7,
            "kind": "mention",
            "message": {
                "message_id": 7,
                "room_id": NATIVE_ROOM,
                "sender_member_id": NATIVE_AUTHOR,
                "text": "ping",
            },
        }
        wire = AckWire([event])
        async with boundary(provider, wire.http) as at:
            with TemporaryDirectory() as directory:
                database = Path(directory) / "notices.sqlite3"
                connection = sqlite3.connect(database)
                store = NoticeStore(connection)
                delivery = _NoticeDelivery(store)
                # Private seam: InboxWatcher.delivery is the collaborator that
                # persists a notice before the acknowledgment.
                watcher = InboxWatcher(delivery, None, None, None, None)
                session = SimpleNamespace(scope="scope")
                inbox = NativeInbox(at.server.request, SECRET)
                try:
                    with pytest.raises(ClientError) as failed:
                        # Private seam: InboxWatcher._drain is the persist-then-ack
                        # loop; a refactor of it must update this case.
                        await watcher._drain(inbox, session, None, lambda room: None)
                    assert failed.value.code == "unavailable"
                    # The lost acknowledgment is not retried automatically.
                    assert len(wire.acks) == 1
                    assert len(wire.reads) == 1
                    # The next read redelivers the unacknowledged event.
                    # Private seam: the same InboxWatcher._drain loop, second pass.
                    await watcher._drain(inbox, session, None, lambda room: None)
                    assert len(wire.reads) == 2
                    assert wire.reads[0]["after"] == wire.reads[1]["after"] == "0"
                    # The acknowledgment is retried with the same ids.
                    assert len(wire.acks) == 2
                    assert wire.acks[0] == wire.acks[1]
                    assert wire.acks[0][0] == "/v1/inbox/7/ack"
                    # One stored notice, even though the redelivery offered it again.
                    assert delivery.calls == [7, 7]
                finally:
                    connection.close()
                audit = sqlite3.connect(database)
                try:
                    stored = audit.execute(
                        "SELECT binding_scope, event_id FROM notices"
                    ).fetchall()
                finally:
                    audit.close()
                assert stored == [("scope", 7)]
        return

    # Slack and Feishu have no acknowledgment protocol. The durable equivalent
    # is the Mailbox head and the local sequence, which must absorb a replay.
    rows = page_rows(provider, [("1", AUTHOR_A, wire_text("peer", AGENT, "once"))])
    wire = Replay(provider, rows)
    async with boundary(provider, wire.http) as at:
        assert not hasattr(at.room, "acknowledge")
        with TemporaryDirectory() as directory:
            mail = Mailbox(
                at.room, Path(directory) / "history", "scope", at.room_id, AGENT
            )
            try:
                await mail.synchronize()
                applied = rows_of(mail)
                head = head_of(mail)
                assert [row[0] for row in applied] == [1]
                assert head == "1"
                # Nothing was acknowledged, so the provider delivers the page again.
                await mail.synchronize()
                assert wire.reads == 2
                assert rows_of(mail) == applied
                assert head_of(mail) == head
                assert mail.unread_count(AGENT) == 1
                # No acknowledgment-shaped request was ever made: the only
                # requests are the authorize call and the history reads.
                allowed = (
                    {"/api/auth.test", "/api/conversations.history"}
                    if provider == "slack"
                    else {FEISHU_TOKEN, GROUP_POSTS["feishu"]}
                )
                assert {path for _, path in wire.requests} <= allowed
            finally:
                mail.close()


async def check_restart_retry(provider):
    """A durable reservation across a restart, and an uncertain one that blocks.

    Slack and Feishu keep the Mailbox reservation, which replays the original
    receipt after a restart with zero new posts.

    Native evidence is the client-side contract only. The Mailbox is
    external-provider-only and cannot persist a native receipt, so the native
    variant runs the real durable room-command path instead: a restart is a new
    ``NativeSender`` created after the first one is discarded, an uncertain
    reservation is never resent automatically and stays blocked until an
    explicit authorized same-operation-ID idempotent write recovers the original
    receipt, and an explicit caller retry after a proven not_sent failure makes
    exactly one upstream attempt with the same client request id and operation
    ID. The durable receipt recovery for native rests on Server idempotency by
    ``operation_id`` within the generation, which these adapter tests exercise
    at the client boundary only.
    """
    if provider == "native":
        await check_native_restart_retry()
        return

    wire = FaultWire(provider, "accept")
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "outgoing"
            first = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            try:
                receipt = await first.send(PEER, TEXT, REQUEST)
            finally:
                first.close()
            assert len(wire.accepted) == 1
            # The adapter carries no reservation state; the Mailbox database does.
            second = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            try:
                assert await second.send(PEER, TEXT, REQUEST) == receipt
                assert len(wire.accepted) == 1
                assert len(wire.attempts) == 1

                wire.mode = "timeout"
                with pytest.raises(ProviderError) as failed:
                    await second.send(PEER, TEXT, REQUEST + "-uncertain")
                assert failed.value.code == "outcome_unknown"
                assert len(wire.accepted) == 2
            finally:
                second.close()
            third = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            try:
                # The uncertain reservation stays blocked until an authoritative
                # negative lookup is possible: a defined error and zero posts.
                with pytest.raises(ProviderError) as blocked:
                    await third.send(PEER, TEXT, REQUEST + "-uncertain")
                assert blocked.value.code == "outcome_unknown"
                assert len(wire.attempts) == 2
                assert len(wire.accepted) == 2
            finally:
                third.close()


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
            async with boundary("native", wire.http) as at:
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
                async with boundary("native", wire.http) as at:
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
                async with boundary("native", wire.http) as at:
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
                async with boundary("native", wire.http) as at:
                    commands = RoomCommands(store, at.server.request, lambda _: True)
                    with pytest.raises(ClientError) as failed:
                        await commands.execute(binding, kind, params)
                    assert failed.value.code == "command_outcome_unknown"
                    assert len(wire.posts) == 1
                    assert len(wire.accepted) == 1
            with open_room_store(path) as store:
                async with boundary("native", wire.http) as at:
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


async def check_revoked(provider):
    """A revoked credential on the post, and for Feishu also on the read."""
    denials = ("token_revoked", "not_in_channel") if provider == "slack" else ("revoked",)
    for denial in denials:
        wire = RevokedWire(provider, denial)
        async with boundary(provider, wire.http) as at:
            with TemporaryDirectory() as directory:
                mail = Mailbox(
                    at.room, Path(directory) / "outgoing", "scope", at.room_id, AGENT
                )
                try:
                    native = provider == "native"
                    with pytest.raises(ProviderError) as failed:
                        await mail.send(PEER, TEXT, REQUEST)
                    # Native maps a rejected member credential to not_registered;
                    # the group adapters map a revoked app to access_denied.
                    assert failed.value.code == (
                        "not_registered" if native else "access_denied"
                    )
                    assert SECRET not in str(failed.value)
                    assert PAYLOAD not in str(failed.value)
                    assert repr(failed.value).count(SECRET) == 0
                    assert wire.accepted == []
                    assert len(wire.attempts) == 1

                    if provider == "feishu":
                        with pytest.raises(ProviderError) as unreadable:
                            await mail.read()
                        assert unreadable.value.code == "access_denied"
                        assert SECRET not in str(unreadable.value)

                    wire.denied = False
                    if native:
                        # Native has no releasable outcome: the reservation stays
                        # uncertain and an identical retry posts nothing.
                        with pytest.raises(ProviderError) as blocked:
                            await mail.send(PEER, TEXT, REQUEST)
                        assert blocked.value.code == "outcome_unknown"
                        assert wire.accepted == []
                        assert len(wire.attempts) == 1
                    else:
                        # The reservation was released, so the retry posts once.
                        assert await mail.send(PEER, TEXT, REQUEST) == {
                            "message_id": "42"
                        }
                        assert len(wire.accepted) == 1
                        assert len(wire.attempts) == 2
                finally:
                    mail.close()


async def _unused(*args, **kwargs):
    return None


async def check_private_send_no_leak(provider):
    """A private send never reaches the group conversation."""
    params = {"dm_id": DM, "client_message_id": REQUEST, "text": TEXT}
    if provider == "native":
        wire = PrivateWire()
    else:
        wire = GroupWire(provider)
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            mail = Mailbox(at.room, root / "history", "scope", at.room_id, AGENT)
            backend = RoomBackend(mail, "key", root, "Design", "workspace")
            try:
                with pytest.raises(ClientError) as denied:
                    await backend.execute("key", "send_dm", params)
                assert denied.value.code == "private_transport_unavailable"
                # The denial precedes every group read and every group post.
                assert wire.requests == []
            finally:
                await backend.shutdown()
                mail.close()

            if provider != "native":
                return

            # The same private send over the authorized native private path.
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
            # Private seam: the Coordinator binding, delivery and lifecycle
            # collaborators are stubs here; only the private send routing is real.
            coordinator = Coordinator(
                _Bindings(session),
                _Delivery(),
                None,
                SimpleNamespace(sync_retirement=_unused),
                at.server,
                None,
                sender=NativeSender,
                watcher=None,
                inbox_reader=NativeInbox,
            )
            receipt = await coordinator.execute(
                "key", "send_dm", params, session_ref={"kind": "codex", "id": "session"}
            )
            assert receipt == {"message_id": 42}
            assert wire.private == [
                ("POST", f"/v1/dms/{DM}/messages", "Bearer " + SECRET)
            ]
            # The authorized private path never touched the group conversation.
            assert wire.requests == []


class RacingWire(Replay):
    """A replay whose read yields, so two syncs really overlap."""

    async def http(self, request):
        await asyncio.sleep(0)
        return await super().http(request)


async def check_concurrent_read(provider):
    """Two racing syncs on the same boundary and the same durable mailbox."""
    ref = 1 if provider == "native" else "1"
    rows = page_rows(provider, [(ref, AUTHOR_A, wire_text("peer", AGENT, "once"))])
    wire = RacingWire(provider, rows)
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "history"
            first = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            second = Mailbox(at.room, path, "scope", at.room_id, AGENT)
            try:
                results = await asyncio.gather(
                    first.synchronize(), second.synchronize(), return_exceptions=True
                )
                # Both syncs succeed: the loser of the head compare-and-set
                # retries once after re-reading the first page and applies
                # nothing.
                assert len(results) == 2
                assert all(isinstance(result, str) for result in results)
                # One row per reference, and the head is unchanged.
                # The timeline and progress columns are TEXT, so a native event
                # id is stored as its decimal text.
                assert [row[1] for row in rows_of(first)] == ["1"]
                assert len(rows_of(second)) == 1
                assert head_of(first) == head_of(second) == "1"
                assert first.unread_count(AGENT) == 1
                # Two reads when the loser scanned after the winner committed,
                # three when its retry re-read the first page.
                assert wire.reads in (2, 3)
            finally:
                first.close()
                second.close()


async def check_continuation_loop(provider):
    """A repeated cursor and the 999-page cap."""
    for mode in ("repeat", "cap"):
        wire = CursorWire(provider, mode)
        async with boundary(provider, wire.http) as at:
            with TemporaryDirectory() as directory:
                mail = Mailbox(
                    at.room, Path(directory) / "history", "scope", at.room_id, AGENT
                )
                try:
                    if mode == "repeat" and provider == "native":
                        # The native adapter's monotonic guard refuses a page
                        # that repeats the boundary before the Mailbox sees a
                        # repeated cursor.
                        with pytest.raises(ClientError) as failed:
                            await mail.synchronize()
                        assert failed.value.code == "unavailable"
                    else:
                        with pytest.raises(ProviderError) as failed:
                            await mail.synchronize()
                        assert failed.value.code == "history_gap"
                    assert rows_of(mail) == []
                    assert head_of(mail) is None
                    if mode == "cap":
                        assert wire.reads == 1000
                finally:
                    mail.close()


async def check_duplicate_ref_first_wins(provider):
    """A repeated reference with a different body and author."""
    ref = 9 if provider == "native" else "9"
    other = 8 if provider == "native" else "8"
    wire = Replay(
        provider,
        page_rows(
            provider,
            [
                (ref, AUTHOR_A, wire_text("first", AGENT, "first body")),
                (ref, AUTHOR_B, wire_text("second", AGENT, "second body")),
                (other, AUTHOR_A, wire_text("first", AGENT, "other body")),
            ],
        ),
    )
    async with boundary(provider, wire.http) as at:
        with TemporaryDirectory() as directory:
            mail = Mailbox(
                at.room, Path(directory) / "history", "scope", at.room_id, AGENT
            )
            try:
                if provider == "native":
                    # A repeated Server event id never reaches the timeline.
                    with pytest.raises(ClientError) as failed:
                        await mail.synchronize()
                    assert failed.value.code == "unavailable"
                    assert rows_of(mail) == []
                    assert head_of(mail) is None
                    return
                # A stored reference that reappears with a different author is
                # an anomaly, not a supported shape: the first stored row wins
                # and the Mailbox refuses.
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                assert refused.value.code == "duplicate_reference"
                # The refusal rolls back the whole page, applies no other row
                # from it and leaves the cursor unchanged.
                assert rows_of(mail) == []
                assert mail.unread_count(AGENT) == 0
                assert head_of(mail) is None
                refusal = mail.status()["refusal"]
                assert refusal["code"] == "duplicate_reference"
                assert refusal["reference"] == "9"
                # It is sticky: an automatic retry repeats the same refusal.
                with pytest.raises(ProviderError) as repeated:
                    await mail.synchronize()
                assert repeated.value.code == "duplicate_reference"
                assert rows_of(mail) == []
                assert head_of(mail) is None
            finally:
                mail.close()


async def exercise(provider, case):
    await {
        "disconnect": check_disconnect,
        "duplicate_history": check_duplicate_history,
        "dropped_ack": check_dropped_ack,
        "restart_retry": check_restart_retry,
        "revoked": check_revoked,
        "private_send_no_leak": check_private_send_no_leak,
        "concurrent_read": check_concurrent_read,
        "continuation_loop": check_continuation_loop,
        "duplicate_ref_first_wins": check_duplicate_ref_first_wins,
    }[case](provider)


@pytest.mark.parametrize("case", FAULT_V1)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_v1(provider, case):
    asyncio.run(exercise(provider, case))
