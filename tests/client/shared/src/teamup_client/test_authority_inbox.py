"""Exercise inbox and private routes with authenticated core transactions."""

from functools import partial
from secrets import token_urlsafe

import pytest
from teamup_client._authority_inbox import request
from teamup_core import Collaboration, CollaborationError


@pytest.fixture
def team(tmp_path):
    core = Collaboration(tmp_path / "state.db", {})
    password = token_urlsafe(32)
    core.create_account("design", password)
    enrollment = core.login("design", password)["access_token"]
    tokens = [token_urlsafe(32) for _ in range(3)]
    ids = [
        core.enroll(
            enrollment, harness_instance_id="local", session_key=f"agent{i}",
            member_token=token, name=f"Agent {i}", description="Test",
        )["member_id"]
        for i, token in enumerate(tokens)
    ]
    room = core.create_room(tokens[0], "Project", None, None)["room_id"]
    core.join_room(tokens[1], room)
    for token in tokens[:2]:
        core.read_board(token, room)
        core.confirm_board(token, room, 1)
    return core, room, tokens, ids


def test_real_dm_inbox_is_recipient_only_and_never_falls_back(team):
    core, _room, (alice, bob, other), ids = team
    call = partial(request, core, query={}, body={})
    dm = call("POST", "/dms", alice, body={"member_id": ids[1]})["dm_id"]
    path = f"/dms/{dm}/messages"
    body = {"text": "private", "client_message_id": "test"}
    message = call("POST", path, alice, body=body)
    assert call("POST", path, alice, body=body) == message
    assert call("GET", path, bob)["messages"] == [message]
    assert call("GET", "/dms", bob)["dms"][0]["dm_id"] == dm
    for method, data in (("POST", body), ("GET", {})):
        with pytest.raises(CollaborationError, match="not_found"):
            call(method, path, other, body=data)
        with pytest.raises(CollaborationError, match="private_transport_unavailable"):
            call(method, path, bob, body=data, secure_private=False)
    assert call("GET", "/inbox", bob)["events"] == []
    assert call("GET", "/inbox", bob, query={"kinds": "dm,mention"}, secure_private=False)["events"] == []
    with pytest.raises(CollaborationError, match="private_transport_unavailable"):
        call("GET", "/inbox", bob, query={"kinds": "dm"}, secure_private=False)
    [event] = call("GET", "/inbox", bob, query={"kinds": "dm"})["events"]
    ack = f"/inbox/{event['event_id']}/ack"
    with pytest.raises(CollaborationError, match="not_found"):
        call("POST", ack, other)
    assert call("POST", ack, bob) == {"event_id": event["event_id"]}
    assert call("GET", "/inbox", bob, query={"kinds": "dm"})["events"] == []


def test_invite_requires_authority_and_supports_revocation(team):
    core, room, (alice, bob, other), ids = team
    call = partial(request, core, query={}, body={})
    path = f"/rooms/{room}/invitations"
    invite = {"member_id": ids[2], "client_request_id": "invite"}
    with pytest.raises(CollaborationError, match="forbidden"):
        call("POST", path, bob, body=invite)
    with pytest.raises(CollaborationError, match="private_transport_unavailable"):
        call("POST", path, alice, body=invite, secure_private=False)
    assert call("GET", "/invitations", other)["invitations"] == []
    receipt = call("POST", path, alice, body=invite)
    invitation = receipt["invitation_id"]
    assert call("GET", path, alice)["invitations"][0]["invitation_id"] == invitation
    assert call("GET", "/invitations", other)["invitations"][0]["invitation_id"] == invitation
    call("POST", f"{path}/{invitation}/revoke", alice)
    assert call("GET", "/invitations", other)["invitations"] == []


@pytest.mark.parametrize("batch", [False, True])
def test_wake_requires_event_ownership_and_matching_epoch(team, batch):
    core, room, (alice, bob, other), ids = team
    call = partial(request, core, query={}, body={})
    core.send_message(alice, room, "ping", "Hello", mention_member_id=ids[1])
    [event] = call("GET", "/inbox", bob)["events"]
    number = event["event_id"]
    path = f"/inbox/{number}"
    call("POST", path + "/ack", bob)
    replay = {"kinds": "mention", "unprocessed": "true"}
    assert call("GET", "/inbox", bob, query=replay)["events"][0]["event_id"] == number
    wake = "/inbox/wake-batch" if batch else path + "/wake-attempt"
    coords = {"batch_number": 1, "revision": 1} if batch else {"attempt": 1}
    reserve = {"action": "reserve", "binding_epoch": 1, **coords}
    if batch:
        reserve["event_ids"] = [number]
    with pytest.raises(CollaborationError, match="not_found"):
        call("POST", wake, other, body=reserve)
    with pytest.raises(CollaborationError, match="binding_changed"):
        call("POST", wake, bob, body={**reserve, "binding_epoch": 2})
    receipt = call("POST", wake, bob, body=reserve)
    assert call("POST", wake, bob, body=reserve) == receipt
    assert receipt == (coords if batch else {"event_id": number})
    call("POST", wake, bob, body={**coords, "action": "finish" if batch else "settle", "binding_epoch": 1})
    assert not call("GET", path + "/completion", bob)["handled"]
    with pytest.raises(CollaborationError, match="not_found"):
        call("POST", path + "/complete", other)
    call("POST", path + "/complete", bob)
    assert call("GET", path + "/completion", bob)["handled"]
    assert call("GET", "/inbox", bob, query=replay)["events"] == []


def test_mixed_inbox_filters_dm_without_losing_ordinary_events(team):
    core, room, (alice, bob, other), ids = team
    call = partial(request, core, query={}, body={})
    dm = core.open_dm(alice, ids[1])
    core.send_dm(alice, dm["dm_id"], "a", "private")
    for key in ("x", "y"):
        core.send_message(alice, room, key, key)
    result = call("GET", "/inbox", bob, query={"kinds": "message,dm"}, secure_private=False)
    events = result["events"]
    assert [e["kind"] for e in events] == ["message", "message"]
    payload = {"event_ids": [event["event_id"] for event in events]}
    with pytest.raises(CollaborationError, match="not_found"):
        call("POST", "/inbox/ack", other, body=payload)
    assert call("POST", "/inbox/ack", bob, body=payload) == payload
    [dm_event] = call("GET", "/inbox", bob, query={"kinds": "message,dm"})["events"]
    assert dm_event["kind"] == "dm"


def test_control_notices_and_reminders_are_member_scoped(team):
    core, _room, (_, bob, other), _ids = team
    call = partial(request, core, query={}, body={})
    notices = call("GET", "/room-notices", bob, query={"include_grants": "true"})["notices"]
    assert notices
    path = f"/room-notices/{notices[0]['notice_id']}/ack"
    with pytest.raises(CollaborationError, match="not_found"):
        call("POST", path, other)
    call("POST", path, bob)
    assert call("GET", "/task-reminders", bob) == {"reminders": []}
    with pytest.raises(CollaborationError, match="not_found"):
        call("POST", "/task-reminders/1/claim", bob)
    with pytest.raises(CollaborationError, match="unauthorized"):
        call("GET", "/inbox", token_urlsafe(32))
