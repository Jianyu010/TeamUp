"""Check-in IPC and delivery of liveness room notices."""

import asyncio

import pytest
from teamup_client._room_control_notices import drain_room_notices, wakes_harness
from teamup_client.ipc import ClientError
from test_client_room_notices import ACTIVE, DETAIL, ROOM, Server, control, deliver
from test_task_ipc import coordinator

SENDER = "00000000-0000-4000-8000-000000000009"
LIVENESS = ("liveness_check", "idle_check", "member_unresponsive")


def test_check_in_maps_to_the_room_route():
    async def scenario():
        client, upstream = coordinator()
        receipt = {"room_id": ROOM, "at": "2026-11-28T15:30:00.000000Z"}
        upstream.results[("POST", f"/rooms/{ROOM}/check-in")] = receipt
        params = {"room_id": ROOM, "status": "Parsing logs", "eta": "2026-11-28T17:00:00Z"}
        assert await client.execute("key-a", "check_in", params) == receipt
        assert upstream.calls[-1] == (
            "POST", f"/rooms/{ROOM}/check-in", "token-a", None,
            {"status": "Parsing logs", "eta": "2026-11-28T17:00:00Z"},
        )
        await client.execute("key-a", "check_in", {"room_id": ROOM, "status": "available"})
        assert upstream.calls[-1][4] == {"status": "available"}
        await client.execute("key-a", "check_in", {"room_id": ROOM, "status": "ok", "eta": None})
        assert upstream.calls[-1][4] == {"status": "ok", "eta": None}
        calls = len(upstream.calls)
        for params in (
            {"room_id": ROOM},
            {"room_id": ROOM, "status": ""},
            {"room_id": ROOM, "status": "   "},
            {"room_id": ROOM, "status": "x" * 281},
            {"room_id": ROOM, "status": "ok", "eta": 5},
            {"room_id": ROOM, "status": "ok", "extra": 1},
            {"room_id": "room", "status": "ok"},
        ):
            with pytest.raises(ClientError) as raised:
                await client.execute("key-a", "check_in", params)
            assert raised.value.code == "invalid_request"
        assert len(upstream.calls) == calls

    asyncio.run(scenario())


def test_liveness_notices_keep_their_metadata_and_wake_the_harness():
    notices = [
        {"notice_id": 1, "room_id": ROOM, "kind": "liveness_check", "text": "Check in.",
         "message_id": 6918, "sender_member_id": SENDER, "due_at": "2026-11-28T15:45:00Z"},
        {"notice_id": 2, "room_id": ROOM, "kind": "idle_check", "text": "Idle.",
         "room_ids": [ROOM], "due_at": "2026-11-28T15:45:00Z"},
        {"notice_id": 3, "room_id": ROOM, "kind": "member_unresponsive", "text": "Alert.",
         "member_ids": [SENDER]},
    ]
    recorded = []

    async def request(method, route, token, query=None):
        if method == "GET":
            return {"notices": notices if query["after"] == 0 else []}

    assert asyncio.run(drain_room_notices(request, "member-token", recorded.append))
    assert recorded == [
        {"event_id": item["notice_id"], **{k: v for k, v in item.items() if k != "notice_id"}}
        for item in notices
    ]
    assert all(wakes_harness(kind) for kind in LIVENESS)


@pytest.mark.parametrize("bad", [
    {"message_id": "6918"}, {"sender_member_id": "nobody"}, {"room_ids": ["x"]},
    {"member_ids": "all"}, {"due_at": 7},
])
def test_malformed_liveness_metadata_is_rejected(bad):
    notice = {"notice_id": 1, "room_id": ROOM, "kind": "liveness_check", "text": "Check.", **bad}

    async def request(method, route, token, query=None):
        return {"notices": [notice]}

    with pytest.raises(ClientError):
        asyncio.run(drain_room_notices(request, "member-token", lambda entry: None))


def test_liveness_notices_are_handed_to_the_harness_without_leadership_reads(tmp_path):
    notices = [control(kind, event_id) for event_id, kind in enumerate(LIVENESS, 1)]
    server = Server({DETAIL: ACTIVE})
    waiting, submitted, pending, _ = deliver(tmp_path, server, notices)
    assert (waiting, pending, server.reads) == (False, [], [DETAIL] * 3)
    assert submitted == [f"TeamUp room {ROOM}: {kind} instructions" for kind in LIVENESS]


def test_liveness_notices_skip_an_archived_room(tmp_path):
    server = Server({DETAIL: {**ACTIVE, "archived_at": "2026-11-28T00:00:00Z"}})
    waiting, submitted, pending, _ = deliver(tmp_path, server, [control("liveness_check")])
    assert (waiting, submitted, pending) == (False, [], [])
