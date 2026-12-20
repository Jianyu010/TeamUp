"""Identity step 2: handoff, confirm and invitation room-command kinds."""

import sqlite3
from datetime import UTC, datetime
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
PASSWORD = "a sufficiently long password"


def enroll(service, account, name):
    token = token_urlsafe(32)
    profile = service.enroll(
        account,
        harness_instance_id=f"h-{name}",
        session_key=f"s-{name}",
        member_token=token,
        name=name,
        description=f"{name} role",
    )
    return token, profile["member_id"]


def setup(tmp_path, name):
    service = Collaboration(tmp_path / f"{name}.db", {}, clock=lambda: NOW)
    for username in ("alice", "bob"):
        service.create_account(username, PASSWORD)
    alice = service.login("alice", PASSWORD)["access_token"]
    bob = service.login("bob", PASSWORD)["access_token"]
    leader, leader_id = enroll(service, alice, "Leader")
    successor, successor_id = enroll(service, alice, "Successor")
    peer, peer_id = enroll(service, bob, "Peer")
    peer2, peer2_id = enroll(service, bob, "Peer2")
    room = service.create_room(leader, "Room", "Rules", "Protocol", visibility="private")["room_id"]
    service.read_board(leader, room)
    service.confirm_board(leader, room, 1)
    service.record_leadership_heartbeat(leader, {"state": "ready", "rooms": None})
    invite = service.invite_to_room(leader, room, successor_id, "successor")
    service.join_room(successor, room, invitation_id=invite["invitation_id"])
    service.read_board(successor, room)
    service.confirm_board(successor, room, 1)
    service.record_leadership_heartbeat(successor, {"state": "ready", "rooms": None})
    return service, {
        "alice": alice,
        "bob": bob,
        "leader": leader,
        "leader_id": leader_id,
        "successor": successor,
        "successor_id": successor_id,
        "peer": peer,
        "peer_id": peer_id,
        "peer2": peer2,
        "peer2_id": peer2_id,
        "room": room,
    }


def membership(service, token, room):
    return service.list_rooms(token, include_membership=True)[0]["membership_id"]


def generation(service, token):
    return service.sync_capabilities(token)["server_generation"]


def command(service, token, room, kind, parameters, member_id):
    actor = (
        None
        if kind in {"join_room", "accept_invitation"}
        else membership(service, token, room)
    )
    result = service.submit_room_command(
        token,
        str(uuid4()),
        member_id,
        generation(service, token),
        kind,
        room,
        parameters if actor is None else {"membership_id": actor, **parameters},
    )
    return {key: value for key, value in result["receipt"].items() if key != "kind"}


def test_handoff_command_matches_direct_call(tmp_path):
    direct, d = setup(tmp_path, "direct")
    queued, q = setup(tmp_path, "queued")
    target_membership = membership(direct, d["successor"], d["room"])
    direct_result = direct.handoff_room_leadership(
        d["leader"], d["room"], 1, "choose",
        member_id=d["successor_id"], membership_id=target_membership,
    )
    queued_result = command(
        queued, q["leader"], q["room"], "handoff_leadership",
        {
            "leadership_epoch": 1,
            "mode": "choose",
            "target_member_id": q["successor_id"],
            "target_membership_id": membership(queued, q["successor"], q["room"]),
            "leave": False,
        },
        q["leader_id"],
    )
    assert queued_result["room_id"] == q["room"]
    assert queued_result["leader_member_id"] == q["successor_id"]
    assert queued_result["leadership_epoch"] == direct_result["leadership_epoch"]
    assert queued_result["pending"] == direct_result["pending"]
    assert queued_result["left"] == direct_result["left"]


def test_handoff_command_preserves_the_refusal_reason(tmp_path):
    direct, d = setup(tmp_path, "direct-reason")
    queued, q = setup(tmp_path, "queued-reason")
    with pytest.raises(CollaborationError) as direct_stale:
        direct.handoff_room_leadership(d["leader"], d["room"], 2, "auto")
    with pytest.raises(CollaborationError) as queued_stale:
        command(
            queued, q["leader"], q["room"], "handoff_leadership",
            {"leadership_epoch": 2, "mode": "auto"}, q["leader_id"],
        )
    assert (queued_stale.value.code, queued_stale.value.reason) == (
        direct_stale.value.code, direct_stale.value.reason,
    ) == ("conflict", "stale_epoch")

    direct_invite = direct.invite_to_room(d["leader"], d["room"], d["peer2_id"], "peer2")
    direct.join_room(d["peer2"], d["room"], invitation_id=direct_invite["invitation_id"])
    queued_invite = queued.invite_to_room(q["leader"], q["room"], q["peer2_id"], "peer2")
    queued.join_room(q["peer2"], q["room"], invitation_id=queued_invite["invitation_id"])
    direct_peer = membership(direct, d["peer2"], d["room"])
    queued_peer = membership(queued, q["peer2"], q["room"])
    with pytest.raises(CollaborationError) as direct_unavailable:
        direct.handoff_room_leadership(
            d["leader"], d["room"], 1, "choose",
            member_id=d["peer2_id"], membership_id=direct_peer,
        )
    with pytest.raises(CollaborationError) as queued_unavailable:
        command(
            queued, q["leader"], q["room"], "handoff_leadership",
            {
                "leadership_epoch": 1,
                "mode": "choose",
                "target_member_id": q["peer2_id"],
                "target_membership_id": queued_peer,
                "leave": False,
            },
            q["leader_id"],
        )
    assert (queued_unavailable.value.code, queued_unavailable.value.reason) == (
        direct_unavailable.value.code, direct_unavailable.value.reason,
    ) == ("conflict", "successor_unavailable")


def test_confirm_command_returns_the_same_conflict(tmp_path):
    service, d = setup(tmp_path, "confirm")
    with pytest.raises(CollaborationError, match="conflict"):
        service.confirm_room_leadership(d["leader"], d["room"], 1)
    with pytest.raises(CollaborationError, match="conflict"):
        command(
            service, d["leader"], d["room"], "confirm_room_leadership",
            {"leadership_epoch": 1}, d["leader_id"],
        )


def test_invite_accept_revoke_commands_match_direct_calls(tmp_path):
    direct, d = setup(tmp_path, "direct-invite")
    queued, q = setup(tmp_path, "queued-invite")
    direct_invite = direct.invite_to_room(d["leader"], d["room"], d["peer_id"], "peer")
    queued_invite = command(
        queued, q["leader"], q["room"], "invite",
        {"member_id": q["peer_id"], "client_request_id": "peer", "issue_token": False},
        q["leader_id"],
    )
    assert queued_invite["room_id"] == q["room"]
    assert queued_invite["status"] == direct_invite["status"]
    assert "invitation_id" in queued_invite and "invitation_id" in direct_invite
    direct_accepted = direct.join_room(
        d["peer"], d["room"], invitation_id=direct_invite["invitation_id"]
    )
    queued_accepted = command(
        queued, q["peer"], q["room"], "accept_invitation",
        {
            "invitation_id": queued_invite["invitation_id"],
            "invitation_token": None,
            "membership_revision": 0,
        },
        q["peer_id"],
    )
    assert queued_accepted["room_id"] == q["room"]
    assert direct_accepted["room_id"] == d["room"]
    direct_revoked = direct.invite_to_room(d["leader"], d["room"], d["peer2_id"], "revoke")
    direct.revoke_room_invitation(d["leader"], d["room"], direct_revoked["invitation_id"])
    queued_revoked = command(
        queued, q["leader"], q["room"], "invite",
        {"member_id": q["peer2_id"], "client_request_id": "revoke", "issue_token": False},
        q["leader_id"],
    )
    assert command(
        queued, q["leader"], q["room"], "revoke_invitation",
        {"invitation_id": queued_revoked["invitation_id"]},
        q["leader_id"],
    )["status"] == "revoked"


def test_retired_invitation_token_is_refused_through_the_command(tmp_path):
    service, d = setup(tmp_path, "retired")
    with pytest.raises(CollaborationError, match="invitation_token_retired"):
        command(
            service, d["leader"], d["room"], "invite",
            {"member_id": d["peer_id"], "client_request_id": "retired", "issue_token": True},
            d["leader_id"],
        )


def test_invite_command_retry_returns_the_original_receipt(tmp_path):
    service, d = setup(tmp_path, "retry")
    operation_id = str(uuid4())
    body = {
        "membership_id": membership(service, d["leader"], d["room"]),
        "member_id": d["peer_id"],
        "client_request_id": "retry-invite",
        "issue_token": False,
    }
    first = service.submit_room_command(
        d["leader"],
        operation_id,
        d["leader_id"],
        generation(service, d["leader"]),
        "invite",
        d["room"],
        body,
    )
    second = service.submit_room_command(
        d["leader"],
        operation_id,
        d["leader_id"],
        generation(service, d["leader"]),
        "invite",
        d["room"],
        body,
    )
    assert second == first


def test_concurrent_handoff_has_exactly_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    service, d = setup(tmp_path, "concurrent-handoff")
    other = Collaboration(service._db_path, {}, clock=lambda: NOW)
    generation_id = generation(service, d["leader"])
    parameters = {
        "membership_id": membership(service, d["leader"], d["room"]),
        "leadership_epoch": 1,
        "mode": "choose",
        "target_member_id": d["successor_id"],
        "target_membership_id": membership(service, d["successor"], d["room"]),
        "leave": False,
    }
    barrier = Barrier(2)

    def submit(actor, operation_id):
        barrier.wait(timeout=5)
        try:
            return actor.submit_room_command(
                d["leader"],
                operation_id,
                d["leader_id"],
                generation_id,
                "handoff_leadership",
                d["room"],
                parameters,
            )
        except CollaborationError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda pair: submit(*pair),
                ((service, str(uuid4())), (other, str(uuid4()))),
            )
        )
    assert sum(isinstance(result, dict) for result in results) == 1
    assert [result for result in results if isinstance(result, str)] == ["conflict"]
    with sqlite3.connect(service._db_path) as connection:
        epoch = connection.execute(
            "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?",
            (d["room"],),
        ).fetchone()[0]
    assert epoch == 2


def test_handoff_and_revoke_retries_return_original_receipts(tmp_path):
    service, d = setup(tmp_path, "retry-handoff-revoke")
    generation_id = generation(service, d["leader"])
    handoff = {
        "membership_id": membership(service, d["leader"], d["room"]),
        "leadership_epoch": 1,
        "mode": "choose",
        "target_member_id": d["successor_id"],
        "target_membership_id": membership(service, d["successor"], d["room"]),
        "leave": False,
    }
    operation_id = str(uuid4())
    first = service.submit_room_command(
        d["leader"], operation_id, d["leader_id"], generation_id,
        "handoff_leadership", d["room"], handoff,
    )
    second = service.submit_room_command(
        d["leader"], operation_id, d["leader_id"], generation_id,
        "handoff_leadership", d["room"], handoff,
    )
    assert second == first

    invite = service.invite_to_room(
        d["successor"], d["room"], d["peer_id"], "retry-revoke"
    )
    revoke_id = str(uuid4())
    revoke = {
        "membership_id": membership(service, d["successor"], d["room"]),
        "invitation_id": invite["invitation_id"],
    }
    first_revoke = service.submit_room_command(
        d["successor"], revoke_id, d["successor_id"], generation_id,
        "revoke_invitation", d["room"], revoke,
    )
    second_revoke = service.submit_room_command(
        d["successor"], revoke_id, d["successor_id"], generation_id,
        "revoke_invitation", d["room"], revoke,
    )
    assert second_revoke == first_revoke


def test_receipts_never_carry_text_or_tokens(tmp_path):
    service, d = setup(tmp_path, "receipt-privacy")
    invite = command(
        service, d["leader"], d["room"], "invite",
        {"member_id": d["peer_id"], "client_request_id": "privacy", "issue_token": False},
        d["leader_id"],
    )
    assert "text" not in invite
    assert not any(key.endswith("_token") for key in invite)
