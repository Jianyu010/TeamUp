"""Strict reordered-history regression for Native delivery (issues #415 and #459).

It must never be marked skip, xfail or expected-failure.

The Native adapter declares ``order none``. This cell calls
``NativeInbox.read_changes`` directly and asserts event-ID monotonicity: an
ascending page is returned in event-ID order with no ``ordered_at``. A reordered
or repeated event ID is refused with ``unavailable``, no partial changes and no
acknowledgment. It makes no ordering parity claim.
"""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from teamup_client.ipc import ClientError
from teamup_client.main import NativeInbox

CASE = "reordered_history"
NATIVE_ROOM = "00000000-0000-4000-8000-000000000003"
NATIVE_AUTHOR = "00000000-0000-4000-8000-00000000000a"
NATIVE_TOKEN = "C" * 42 + "A"


def native_mention(event_id):
    return {
        "event_id": event_id,
        "kind": "mention",
        "message": {
            "room_id": NATIVE_ROOM,
            "message_id": event_id,
            "sender_member_id": NATIVE_AUTHOR,
            "text": f"mention {event_id}",
        },
    }


class NativeInboxWire:
    """Scripted `/inbox` payloads for the direct Native adapter twin."""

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


async def check_native_reordered_history():
    """Direct `NativeInbox.read_changes` twin: event-ID monotonicity, `order none`."""
    wire = NativeInboxWire(
        [
            {"events": [native_mention(5), native_mention(6), native_mention(7)]},
            {"events": [native_mention(10), native_mention(12), native_mention(11)]},
            {"events": [native_mention(10), native_mention(10)]},
            {"events": [native_mention(8), native_mention(9)]},
        ]
    )
    async with native_inbox(wire) as inbox:
        # (a) An ascending page is returned in event-ID order, with no ordered_at.
        page = await inbox.read_changes(None)
        assert [change.event_id for change in page.changes] == [5, 6, 7]
        assert page.order == "none"
        assert page.continuation is None
        assert all(change.ordered_at is None for change in page.changes)
        # (b) Negative twins: a reordered and a repeated event ID are refused
        # with `unavailable`, no partial changes and no acknowledgment.
        for _ in range(2):
            with pytest.raises(ClientError) as refused:
                await inbox.read_changes(None)
            assert refused.value.code == "unavailable"
        assert wire.acks == []
        # The refusal changed no adapter or drain state: a later valid page
        # still succeeds with its own event IDs.
        later = await inbox.read_changes(None)
        assert [change.event_id for change in later.changes] == [8, 9]
        assert later.order == "none"
        assert later.continuation is None
        assert all(change.ordered_at is None for change in later.changes)
        assert wire.acks == []


@pytest.mark.parametrize("case", [CASE])
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, case):
    assert case == CASE
    asyncio.run(check_native_reordered_history())
