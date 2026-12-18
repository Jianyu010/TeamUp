"""v1 behavior at the common MessageSender boundary."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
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


async def exercise(provider, scenario):
    if scenario == "arrival_spoof":
        await check_arrival_spoof(provider)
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
