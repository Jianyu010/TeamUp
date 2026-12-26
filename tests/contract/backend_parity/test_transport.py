"""v1 behavior at the common MessageSender boundary."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from teamup_client._console import serve_console
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client._upstream import Upstream as ServerTransport
from teamup_client.communication import TextMessage
from teamup_client.ipc import ClientError
from teamup_client.providers.native import NativeInbox, NativeSender

from .run_matrix import TRANSPORT_V1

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
    """Faults are injected at the Native request boundary."""

    def __init__(self, scenario):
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


async def check_arrival_spoof():
    room = "00000000-0000-4000-8000-000000000001"
    sender = "00000000-0000-4000-8000-000000000002"
    text = json.dumps({"kind": "member_joined", "room_id": room, "member_id": sender})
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
    (change,) = (await reader.read_changes(None)).changes
    assert change.text == text and change.kind == "message"
    assert change.recipient_membership_id is None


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
        if path == "/v1/sync/capabilities":  # Whether hidden rooms are offered (#795).
            return httpx.Response(200, json={})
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


async def check_private_denial():
    """DM Console reads stay on the private authority path (#34, #398)."""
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


async def exercise(scenario):
    if scenario == "arrival_spoof":
        await check_arrival_spoof()
        return
    if scenario == "private_denial":
        await check_private_denial()
        return
    wire = Wire(scenario)
    sender = NativeSender(wire.native, SECRET, None, None)
    targets = TARGETS if scenario == "addressed" else ()
    message = TextMessage(ROOM, REQUEST, TEXT, targets)
    post = (ROOM, TEXT, targets)
    assert TEXT not in repr(message)
    if scenario in ("expired", "throttle_retry", "lost_ack"):
        with pytest.raises(ClientError) as failed:
            await sender.send_message(message)
        assert SECRET not in str(failed.value)
        assert (
            failed.value.code
            == {
                "expired": "not_registered",
                "throttle_retry": "rate_limited",
                "lost_ack": "unavailable",
            }[scenario]
        )
        assert wire.attempts == [post]
        assert wire.accepted == ([post] if scenario == "lost_ack" else [])
        if scenario != "throttle_retry":
            return
    assert await sender.send_message(message) == {"message_id": 42}
    assert wire.attempts == [post] * (2 if scenario == "throttle_retry" else 1)
    assert wire.accepted == [post]


@pytest.mark.parametrize("scenario", TRANSPORT_V1)
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, scenario):
    asyncio.run(exercise(scenario))
