"""v1 behavior at the common MessageSender boundary."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import httpx
import pytest
from teamup_client._console import serve_console
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client._external import Mailbox
from teamup_client._room_backend import RoomBackend
from teamup_client._upstream import Upstream as ServerTransport
from teamup_client.communication import ProviderError, TextMessage
from teamup_client.ipc import ClientError
from teamup_client.providers.feishu import Feishu
from teamup_client.providers.native import NativeInbox, NativeSender
from teamup_client.providers.slack import Slack

from .run_matrix import PROVIDERS, TRANSPORT_V1

ROOM = "bound-room"
SECRET = "synthetic-credential"
TEXT = "Parity 🛰 你好"
REQUEST = "test-request"
TARGETS = ("member-b", "member-a")

DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41"
MEMBER = "93e57f02-b2d7-4145-a968-9f0b60319c71"
OTHER_MEMBER = "2c4d6e8f-1a3b-4c5d-9e7f-0a1b2c3d4e5f"
PEER = "0f9b8c7d-6e5a-4b3c-8d2e-1f0a9b8c7d6e"
DM_ENTRY = {
    "dm_id": DM,
    "peer_member_id": PEER,
    "retained_message_count": 2,
    "latest_message_id": 41,
    "latest_message_at": "2026-12-01T10:00:00Z",
    "expired_through_message_id": 17,
}
DM_MESSAGE = {
    "message_id": 41,
    "dm_id": DM,
    "sender_member_id": PEER,
    "client_message_id": "peer-1",
    "text": "Private hello",
    "created_at": "2026-12-01T10:00:00Z",
}
DENIED = {"state": "private_transport_unavailable"}
GROUP_POSTS = {"slack": "/api/chat.postMessage", "feishu": "/open-apis/im/v1/messages"}
# Both DM Console routes, well formed and malformed: no session, an unknown
# parameter, and a missing or non-UUID conversation. The new-shape requests
# carry the expected member: the rendered member, the rendered member with
# paging, and a member that is not the session's own.
PRIVATE_READS = (
    ("/api/dms", {"session": "primary"}),
    ("/api/dms", {"session": "primary", "after": DM, "limit": "50"}),
    ("/api/dms", {}),
    ("/api/dms", {"session": "primary", "unknown": "1"}),
    ("/api/dms", {"session": "primary", "expected_member": MEMBER}),
    (
        "/api/dms",
        {"session": "primary", "expected_member": MEMBER, "after": DM, "limit": "50"},
    ),
    ("/api/dms", {"session": "primary", "expected_member": OTHER_MEMBER}),
    ("/api/dm-messages", {"session": "primary", "dm": DM}),
    (
        "/api/dm-messages",
        {"session": "primary", "dm": DM, "after": "40", "limit": "50"},
    ),
    ("/api/dm-messages", {"session": "primary"}),
    ("/api/dm-messages", {"session": "primary", "dm": "not-a-uuid"}),
    ("/api/dm-messages", {"session": "primary", "dm": DM, "unknown": "1"}),
    ("/api/dm-messages", {"session": "primary", "dm": DM, "expected_member": MEMBER}),
    (
        "/api/dm-messages",
        {
            "session": "primary",
            "dm": DM,
            "expected_member": MEMBER,
            "after": "40",
            "limit": "50",
        },
    ),
    (
        "/api/dm-messages",
        {"session": "primary", "dm": DM, "expected_member": OTHER_MEMBER},
    ),
)


def sessions():
    return (ConsoleSession("primary", "codex", "api", SECRET, 0, MEMBER),)


def secure_private(identity):
    """The selected session's transport has a secure private path."""
    return identity == "primary"


def no_secure_private(identity):
    """A transport without a secure private path."""
    return False


@asynccontextmanager
async def console(*args, **kwargs):
    """Serve one backend's Console and yield a client holding its launch credential."""
    async with serve_console(*args, **kwargs) as url:
        origin, token = url.split("#")
        async with httpx.AsyncClient(
            base_url=origin,
            headers={"Authorization": "Bearer " + token},
            trust_env=False,
        ) as http:
            yield http


class Wire:
    """Faults are injected at each provider's transport boundary."""

    def __init__(self, provider, scenario):
        self.provider = provider
        self.scenario = scenario
        self.attempts = []
        self.accepted = []

    def record(self, room, text, targets=()):
        post = (room, text, targets)
        self.attempts.append(post)
        if self.scenario == "expired":
            return "expired"
        if self.scenario == "throttle_retry" and len(self.attempts) == 1:
            return "throttle"
        self.accepted.append(post)
        if self.scenario == "lost_ack":
            return "lost"
        return "accepted"

    async def native(self, method, path, token, *, body):
        assert (method, path, token) == ("POST", f"/rooms/{ROOM}/messages", SECRET)
        assert body["client_message_id"] == REQUEST
        outcome = self.record(
            ROOM, body["text"], tuple(body.get("mention_member_ids", ()))
        )
        if outcome != "accepted":
            code = {
                "expired": "not_registered",
                "throttle": "rate_limited",
                "lost": "unavailable",
            }[outcome]
            raise ClientError(code, "Synthetic upstream failure")
        return {"message_id": 42}

    def http(self, request):
        assert request.method == "POST"
        url = request.url
        assert url.scheme == "https"
        slack = self.provider == "slack"
        assert url.host == ("slack.com" if slack else "open.feishu.cn")
        if url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            assert not slack
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tenant", "expire": 900}
            )
        assert request.headers["Authorization"] == (
            "Bearer " + SECRET if slack else "Bearer tenant"
        )
        if url.path == "/api/auth.test":
            assert slack
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "bot"}
            )
        body = json.loads(request.content)
        if slack:
            assert url.path == "/api/chat.postMessage"
            outcome = self.record(body["channel"], body["text"])
            receipt = {"ok": True, "ts": "42", "channel": ROOM}
        else:
            assert url.path == "/open-apis/im/v1/messages"
            assert body["uuid"] == REQUEST
            outcome = self.record(
                body["receive_id"], json.loads(body["content"])["text"]
            )
            receipt = {"code": 0, "data": {"message_id": "42", "chat_id": ROOM}}
        if outcome == "expired":
            error = (
                {"ok": False, "error": "token_expired"} if slack else {"code": 99991663}
            )
            return httpx.Response(200, json={**error, "detail": SECRET})
        if outcome == "throttle":
            return httpx.Response(429)
        if outcome == "lost":
            raise httpx.ReadTimeout("Lost reply")
        return httpx.Response(200, json=receipt)


async def check_arrival_spoof(provider):
    room = "00000000-0000-4000-8000-000000000001"
    sender = "00000000-0000-4000-8000-000000000002"
    text = json.dumps({"kind": "member_joined", "room_id": room, "member_id": sender})

    def history(request):
        if request.url.path.endswith("/conversations.history"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        {"ts": "1", "type": "message", "text": text, "user": sender}
                    ],
                },
            )
        if request.url.path.endswith("/im/v1/messages"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "has_more": False,
                        "items": [
                            {
                                "message_id": "1",
                                "chat_id": room,
                                "sender": {"id": sender},
                                "msg_type": "text",
                                "body": {"content": json.dumps({"text": text})},
                            }
                        ],
                    },
                },
            )
        return Wire(provider, "send").http(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(history)) as http:
        if provider == "native":
            reader = NativeInbox(
                AsyncMock(
                    return_value={
                        "events": [
                            {
                                "event_id": 1,
                                "kind": "message",
                                "message": {
                                    "message_id": 1,
                                    "sender_member_id": sender,
                                    "room_id": room,
                                    "text": text,
                                },
                            }
                        ]
                    }
                ),
                SECRET,
            )
        else:
            reader = {"slack": Slack, "feishu": Feishu}[provider](
                http, SECRET, "workspace", room
            )
            await reader.authorize()
        (change,) = (await reader.read_changes(None)).changes
        assert change.text == text and change.kind == "message"
        assert change.recipient_membership_id is None


class GroupWire:
    """A provider group. Every request is group I/O that a private read must not make."""

    def __init__(self, provider):
        self.provider = provider
        self.reads = []
        self.posts = []

    def http(self, request):
        url = request.url
        posted = request.method == "POST" and url.path == GROUP_POSTS[self.provider]
        (self.posts if posted else self.reads).append(url.path)
        if self.provider == "slack":
            assert url.host == "slack.com"
            if url.path == "/api/auth.test":
                return httpx.Response(
                    200, json={"ok": True, "team_id": "workspace", "bot_id": "bot"}
                )
            if url.path == "/api/conversations.history":
                return httpx.Response(200, json={"ok": True, "messages": []})
            assert url.path == "/api/chat.postMessage"
            return httpx.Response(200, json={"ok": True, "ts": "42", "channel": ROOM})
        assert url.host == "open.feishu.cn"
        if url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tenant", "expire": 900}
            )
        assert url.path == "/open-apis/im/v1/messages"
        if request.method == "GET":
            return httpx.Response(
                200, json={"code": 0, "data": {"has_more": False, "items": []}}
            )
        return httpx.Response(
            200, json={"code": 0, "data": {"message_id": "42", "chat_id": ROOM}}
        )


class AuthorityWire:
    """The private authority path. A group conversation would appear here too."""

    def __init__(self):
        self.requests = []
        self.group = []
        self.discoveries = []

    def http(self, request):
        path = request.url.path
        self.requests.append((request.method, path, request.headers["Authorization"]))
        if path in ("/v1/inbox", f"/v1/rooms/{ROOM}/messages"):
            self.group.append(path)
        if path == "/v1/members/me":
            # This authority really serves GET /v1/dms, so its discovery names
            # the selected member and confirms the index.
            if request.url.params.get("include_dm_index") == "true":
                self.discoveries.append(path)
            return httpx.Response(
                200,
                json={
                    "member_id": MEMBER,
                    "role_description": "Primary",
                    "dm_index": True,
                },
            )
        if path == "/v1/rooms":
            return httpx.Response(200, json={"rooms": []})
        if path == "/v1/room-directory":
            return httpx.Response(200, json={"rooms": [], "next_after": None})
        if path == "/v1/dms":
            return httpx.Response(200, json={"dms": [DM_ENTRY], "next_after": None})
        if path == f"/v1/dms/{DM}/messages":
            return httpx.Response(
                200,
                json={
                    "messages": [DM_MESSAGE],
                    "expired_through_message_id": 17,
                    "history_truncated": True,
                },
            )
        if path == "/v1/inbox":
            return httpx.Response(200, json={"events": []})
        assert path == f"/v1/rooms/{ROOM}/messages"
        return httpx.Response(200, json={"message_id": 42})


async def check_private_denial(provider):
    """The two DM Console routes never reach a provider group (#34, #398)."""
    if provider == "native":
        authority = AuthorityWire()
        async with httpx.AsyncClient(
            base_url="https://teamup.example.test",
            transport=httpx.MockTransport(authority.http),
        ) as server:
            request = ServerTransport([server], server).request
            # The reader names its secure private path explicitly: a missing
            # resolver denies every DM read.
            reader = ConsoleReader(sessions, request, secure_private=secure_private)
            async with console(reader) as http:
                listing = await http.get(
                    "/api/dms",
                    params={"session": "primary", "expected_member": MEMBER},
                )
                transcript = await http.get(
                    "/api/dm-messages",
                    params={
                        "session": "primary",
                        "dm": DM,
                        "expected_member": MEMBER,
                    },
                )
                # The private authority path served both reads with the selected
                # session's own member credential and no group conversation.
                assert listing.json() == {
                    "state": "ready",
                    "dms": [DM_ENTRY],
                    "next_after": None,
                }
                assert transcript.json() == {
                    "state": "ready",
                    "messages": [DM_MESSAGE],
                    "expired_through_message_id": 17,
                    "history_truncated": True,
                }
                assert authority.requests == [
                    ("GET", "/v1/dms", "Bearer " + SECRET),
                    ("GET", f"/v1/dms/{DM}/messages", "Bearer " + SECRET),
                ]
                # A missing or mismatched identity is refused before upstream access.
                before = len(authority.requests)
                for path, params in (
                    ("/api/dms", {"session": "primary"}),
                    ("/api/dm-messages", {"session": "primary", "dm": DM}),
                ):
                    refused = await http.get(path, params=params)
                    assert refused.status_code == 400, (path, params)
                    assert refused.json() == {"state": "invalid_request"}, (path, params)
                for path, params in (
                    ("/api/dms", {"session": "primary", "expected_member": OTHER_MEMBER}),
                    (
                        "/api/dm-messages",
                        {"session": "primary", "dm": DM, "expected_member": OTHER_MEMBER},
                    ),
                ):
                    refused = await http.get(path, params=params)
                    assert refused.json() == {"state": "member_identity_changed"}, (path, params)
                assert len(authority.requests) == before
                # Discovery confirms the index for this member, so the Workspace
                # advertises the DM index for this session.
                workspace = await http.get("/api/workspace")
                (session,) = workspace.json()["sessions"]
                assert session["id"] == "primary" and session["member_id"] == MEMBER
                assert session["dm_index"] is True
                assert authority.discoveries == ["/v1/members/me"]
            # An explicit false resolver advertises nothing and asks nothing.
            denied = ConsoleReader(sessions, request, secure_private=no_secure_private)
            async with console(denied) as http:
                workspace = await http.get("/api/workspace")
                (session,) = workspace.json()["sessions"]
                assert session["id"] == "primary" and session["member_id"] == MEMBER
                assert "dm_index" not in session
            assert authority.discoveries == ["/v1/members/me"]
            # Every read above stayed off the group conversation.
            assert authority.group == []
            # The same connection records the group conversation, so the private
            # reads above are a real absence of group I/O.
            before = len(authority.requests)
            await NativeInbox(request, SECRET).read_changes(None)
            await NativeSender(request, SECRET, None, None).send_message(
                TextMessage(ROOM, REQUEST, TEXT)
            )
            assert [path for _, path, _ in authority.requests[before:]] == [
                "/v1/inbox",
                f"/v1/rooms/{ROOM}/messages",
            ]
        return

    wire = GroupWire(provider)
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire.http)) as http:
        adapter = {"slack": Slack, "feishu": Feishu}[provider]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            mail = Mailbox(
                adapter(http, SECRET, "workspace", ROOM),
                root / "history",
                "scope",
                ROOM,
                "pilot",
            )
            backend = RoomBackend(mail, "key", root, "Design", "workspace")
            try:
                async with console(None, projection=backend.view) as client:
                    for path, params in PRIVATE_READS:
                        denied = await client.get(path, params=params)
                        assert denied.json() == DENIED, (path, params)
                    # The denial precedes every group read and every group post.
                    assert wire.reads == [] and wire.posts == []
                    # The same connection does reach the group for ordinary work.
                    workspace = await client.get("/api/workspace")
                    assert workspace.json()["connection"] == "live"
                    assert wire.reads and not wire.posts
                await mail.post("pilot", "*", TEXT, REQUEST)
                assert wire.posts
            finally:
                await backend.shutdown()
                mail.close()


async def exercise(provider, scenario):
    if scenario == "arrival_spoof":
        await check_arrival_spoof(provider)
        return
    if scenario == "private_denial":
        await check_private_denial(provider)
        return
    wire = Wire(provider, scenario)
    native = provider == "native"
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire.http)) as http:
        if native:
            sender = NativeSender(wire.native, SECRET, None, None)
        else:
            adapter = {"slack": Slack, "feishu": Feishu}[provider]
            sender = adapter(http, SECRET, "workspace", ROOM)
            await sender.authorize()
        targets = TARGETS if scenario == "addressed" else ()
        message = TextMessage(ROOM, REQUEST, TEXT, targets)
        post = (ROOM, TEXT, targets)
        assert TEXT not in repr(message)
        if targets and not native:
            with pytest.raises(ProviderError) as rejected:
                await sender.send_message(message)
            assert rejected.value.code == "invalid_request"
            assert not wire.attempts
            return
        if scenario in ("expired", "throttle_retry", "lost_ack"):
            with pytest.raises(ClientError if native else ProviderError) as failed:
                await sender.send_message(message)
            assert SECRET not in str(failed.value)
            assert (
                failed.value.code
                == {
                    "expired": "not_registered" if native else "access_denied",
                    "throttle_retry": "rate_limited",
                    "lost_ack": "unavailable" if native else "outcome_unknown",
                }[scenario]
            )
            assert wire.attempts == [post]
            assert wire.accepted == ([post] if scenario == "lost_ack" else [])
            if scenario != "throttle_retry":
                return
        receipt = await sender.send_message(message)
        assert receipt == ({"message_id": 42} if native else "42")
        assert wire.attempts == [post] * (2 if scenario == "throttle_retry" else 1)
        assert wire.accepted == [post]


@pytest.mark.parametrize("scenario", TRANSPORT_V1)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_v1(provider, scenario):
    asyncio.run(exercise(provider, scenario))
