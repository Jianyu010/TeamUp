"""Forced-order race tests for private-room authority and lifecycle (#323).

Each test forces both commit orderings through the public ``Collaboration``
interface so concurrency-sensitive transitions are verified deterministically:
1. Invitation acceptance vs. revocation
2. Invitation issuance vs. leadership handoff
3. Trusted-pool confirmation vs. concurrent pool revision change / expiry
4. Competing revival requests from two trusted humans
5. Revival vs. 24-hour production expiry
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe

import pytest
from legacy_invitations import seed_legacy_invitation
from teamup_server.collaboration import Collaboration, CollaborationError


class ControlledClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now += timedelta(**kwargs)
        return self.now


def _service(tmp_path, name: str, clock: ControlledClock) -> Collaboration:
    return Collaboration(str(tmp_path / f"{name}.db"), {}, clock=clock)


def _token() -> str:
    return token_urlsafe(32)


def _setup_account_and_member(
    service: Collaboration,
    username: str,
    name: str,
    *,
    session: str = "s1",
) -> tuple[str, str, str, str]:
    """Create account, sign in for human token, enroll & register a ready member."""
    password = f"Pass!{username}-long-123"
    service.create_account(username, password)
    account_token = service.login(username, password, purpose="enrollment")["access_token"]
    member_token = _token()
    prof = service.enroll(
        account_token,
        harness_instance_id=f"h-{username}",
        session_key=session,
        member_token=member_token,
        name=name,
        description=f"{name} role",
    )
    member_id = prof["member_id"]
    service.record_leadership_heartbeat(member_token, {"state": "ready", "rooms": None})
    owner_id = next(
        row["owner_id"]
        for row in service.list_accounts()
        if row["username"] == username
    )
    return owner_id, account_token, member_id, member_token


def _create_private_room(
    service: Collaboration,
    leader_token: str,
    name: str = "Private Race Room",
) -> str:
    room = service.create_room(leader_token, name, "", "", visibility="private")
    room_id = room["room_id"]
    board = service.read_board(leader_token, room_id)
    service.confirm_board(leader_token, room_id, board["version"])
    return room_id


def _close_private_room_via_grace(
    service: Collaboration,
    clock: ControlledClock,
    room_id: str,
    *leader_tokens: str,
) -> None:
    """Force a private room into closed-private grace expiry via public liveness."""
    for tok in leader_tokens:
        service.record_leadership_heartbeat(tok, {"state": "no_driver", "rooms": None})
    service.sweep_private_rooms()
    clock.advance(hours=24, minutes=1)
    service.sweep_private_rooms()


# ---------------------------------------------------------------------------
# 1. Acceptance vs. Revocation (both orderings)
# ---------------------------------------------------------------------------


def test_race_acceptance_before_revocation(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_accept_first", clock)
    _, _, _, lead_tok = _setup_account_and_member(service, "alice", "Alice Lead")
    _, _, bob_id, bob_tok = _setup_account_and_member(service, "bob", "Bob Member")
    room_id = _create_private_room(service, lead_tok)

    inv = seed_legacy_invitation(
        service._db_path,
        room_id=room_id,
        invitee_member_id=bob_id,
        issuer_token=lead_tok,
        client_request_id="inv-accept-first",
        now=clock.now,
    )
    invitation_id = inv["invitation_id"]
    raw_token = inv["invitation_token"]

    # Order A: Bob accepts first, then Alice tries to revoke.
    joined = service.join_room(bob_tok, room_id, invitation_token=raw_token)
    assert joined["room_id"] == room_id

    with pytest.raises(CollaborationError) as exc:
        service.revoke_room_invitation(lead_tok, room_id, invitation_id)
    assert exc.value.code == "conflict"

    # Bob remains a joined member and can read the board.
    assert service.read_board(bob_tok, room_id)["room_id"] == room_id


def test_race_revocation_before_acceptance(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_revoke_first", clock)
    _, _, _, lead_tok = _setup_account_and_member(service, "alice", "Alice Lead")
    _, _, bob_id, bob_tok = _setup_account_and_member(service, "bob", "Bob Member")
    room_id = _create_private_room(service, lead_tok)

    inv = seed_legacy_invitation(
        service._db_path,
        room_id=room_id,
        invitee_member_id=bob_id,
        issuer_token=lead_tok,
        client_request_id="inv-revoke-first",
        now=clock.now,
    )
    invitation_id = inv["invitation_id"]
    raw_token = inv["invitation_token"]

    # Order B: Alice revokes first, then Bob tries to accept (with and without token).
    revoked = service.revoke_room_invitation(lead_tok, room_id, invitation_id)
    assert revoked["status"] == "revoked"

    with pytest.raises(CollaborationError) as exc:
        service.join_room(bob_tok, room_id, invitation_token=raw_token)
    assert exc.value.code in {"not_found", "forbidden", "conflict"}

    with pytest.raises(CollaborationError) as exc2:
        service.join_room(bob_tok, room_id)
    assert exc2.value.code in {"not_found", "forbidden"}

    # Bob has no access to the room.
    with pytest.raises(CollaborationError) as exc3:
        service.read_board(bob_tok, room_id)
    assert exc3.value.code == "not_found"


# ---------------------------------------------------------------------------
# 2. Issuance vs. Leadership Handoff (both orderings)
# ---------------------------------------------------------------------------


def test_race_issuance_before_handoff(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_issue_first", clock)
    _, alice_acct, _, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    bob_owner, _, bob_id, bob_tok = _setup_account_and_member(
        service, "bob", "Bob Deputy"
    )
    _, _, carol_id, carol_tok = _setup_account_and_member(
        service, "carol", "Carol Guest"
    )
    room_id = _create_private_room(service, alice_tok)

    # Add Bob to trusted pool and join him so he is eligible for handoff.
    service.update_trusted_pool_directly(
        alice_acct, room_id, 1, add_owner_ids=[bob_owner]
    )
    inv_bob = service.invite_to_room(alice_tok, room_id, bob_id, "inv-bob")
    assert inv_bob["status"] == "pending"
    service.join_room(bob_tok, room_id)
    service.confirm_board(bob_tok, room_id, service.read_board(bob_tok, room_id)["version"])

    # Order A: Alice issues Carol's invitation before handing off to Bob.
    inv_carol = service.invite_to_room(alice_tok, room_id, carol_id, "inv-carol")
    assert inv_carol["status"] == "pending"

    candidates = service.room_leadership_candidates(alice_tok, room_id)
    bob_cand = next(c for c in candidates["candidates"] if c["member_id"] == bob_id)
    receipt = service.handoff_room_leadership(
        alice_tok,
        room_id,
        candidates["leadership_epoch"],
        "choose",
        member_id=bob_id,
        membership_id=bob_cand["membership_id"],
    )
    assert receipt["leader_member_id"] == bob_id

    # Bob (new leader) can see the already-issued invitation, and Carol can accept it.
    listed = service.list_room_invitations(bob_tok, room_id)["invitations"]
    assert any(row["invitation_id"] == inv_carol["invitation_id"] for row in listed)
    assert service.join_room(carol_tok, room_id)["room_id"] == room_id


def test_race_handoff_before_issuance(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_handoff_first", clock)
    _, alice_acct, _, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    bob_owner, _, bob_id, bob_tok = _setup_account_and_member(
        service, "bob", "Bob Deputy"
    )
    _, _, carol_id, _ = _setup_account_and_member(service, "carol", "Carol Guest")
    room_id = _create_private_room(service, alice_tok)

    service.update_trusted_pool_directly(
        alice_acct, room_id, 1, add_owner_ids=[bob_owner]
    )
    service.invite_to_room(alice_tok, room_id, bob_id, "inv-bob")
    service.join_room(bob_tok, room_id)
    service.confirm_board(bob_tok, room_id, service.read_board(bob_tok, room_id)["version"])

    # Order B: Alice hands off leadership to Bob and leaves before attempting issuance.
    candidates = service.room_leadership_candidates(alice_tok, room_id)
    bob_cand = next(c for c in candidates["candidates"] if c["member_id"] == bob_id)
    receipt = service.handoff_room_leadership(
        alice_tok,
        room_id,
        candidates["leadership_epoch"],
        "choose",
        member_id=bob_id,
        membership_id=bob_cand["membership_id"],
        leave=True,
    )
    assert receipt["leader_member_id"] == bob_id

    # Alice can no longer issue invitations; Bob can.
    with pytest.raises(CollaborationError) as exc:
        service.invite_to_room(alice_tok, room_id, carol_id, "inv-carol-late")
    assert exc.value.code in {"forbidden", "not_found"}

    inv_by_bob = service.invite_to_room(bob_tok, room_id, carol_id, "inv-carol-bob")
    assert inv_by_bob["status"] == "pending"


# ---------------------------------------------------------------------------
# 3. Stale Confirmations (both orderings)
# ---------------------------------------------------------------------------


def test_race_confirmation_before_competing_change(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_confirm_first", clock)
    _, alice_acct, _, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    bob_owner, _, _, _ = _setup_account_and_member(service, "bob", "Bob")
    carol_owner, _, _, _ = _setup_account_and_member(service, "carol", "Carol")
    room_id = _create_private_room(service, alice_tok)

    p1 = service.propose_trusted_pool_change(
        alice_tok, room_id, 1, add_owner_ids=[bob_owner]
    )
    p2 = service.propose_trusted_pool_change(
        alice_tok, room_id, 1, add_owner_ids=[carol_owner]
    )

    # Order A: Confirm p1 first; policy_revision advances to 2; p2 is now stale.
    confirmed = service.confirm_trusted_pool_change(
        alice_acct, room_id, p1["proposal_id"], 1, add_owner_ids=[bob_owner]
    )
    assert confirmed["policy_revision"] == 2

    with pytest.raises(CollaborationError) as exc:
        service.confirm_trusted_pool_change(
            alice_acct, room_id, p2["proposal_id"], 1, add_owner_ids=[carol_owner]
        )
    assert exc.value.code == "conflict"

    pool_ids = {
        entry["owner_id"]
        for entry in service.room_trusted_pool(alice_tok, room_id)["accounts"]
    }
    assert bob_owner in pool_ids
    assert carol_owner not in pool_ids


def test_race_direct_change_or_expiry_before_confirmation(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_stale_confirm", clock)
    _, alice_acct, _, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    bob_owner, _, _, _ = _setup_account_and_member(service, "bob", "Bob")
    carol_owner, _, _, _ = _setup_account_and_member(service, "carol", "Carol")
    room_id = _create_private_room(service, alice_tok)

    proposal = service.propose_trusted_pool_change(
        alice_tok, room_id, 1, add_owner_ids=[bob_owner]
    )

    # Order B1: Direct update advances policy_revision first -> proposal confirmation fails.
    service.update_trusted_pool_directly(
        alice_acct, room_id, 1, add_owner_ids=[carol_owner]
    )
    with pytest.raises(CollaborationError) as exc:
        service.confirm_trusted_pool_change(
            alice_acct, room_id, proposal["proposal_id"], 1, add_owner_ids=[bob_owner]
        )
    assert exc.value.code == "conflict"

    # Order B2: New proposal at revision 2 expires before confirmation -> fails.
    expiring = service.propose_trusted_pool_change(
        alice_tok, room_id, 2, add_owner_ids=[bob_owner]
    )
    clock.advance(minutes=16)
    with pytest.raises(CollaborationError) as exc2:
        service.confirm_trusted_pool_change(
            alice_acct, room_id, expiring["proposal_id"], 2, add_owner_ids=[bob_owner]
        )
    assert exc2.value.code == "conflict"


# ---------------------------------------------------------------------------
# 4. Two Revival Requests (both orderings)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("first_winner", ["alice", "bob"])
def test_race_two_revival_requests(tmp_path, first_winner: str) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, f"race_revive_{first_winner}", clock)
    _, alice_acct, alice_id, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    bob_owner, bob_acct, bob_id, bob_tok = _setup_account_and_member(
        service, "bob", "Bob Co-Lead"
    )
    room_id = _create_private_room(service, alice_tok)

    # Both Alice and Bob are in the trusted pool and joined the room.
    service.update_trusted_pool_directly(
        alice_acct, room_id, 1, add_owner_ids=[bob_owner]
    )
    service.invite_to_room(alice_tok, room_id, bob_id, "inv-bob-revive")
    service.join_room(bob_tok, room_id)
    service.confirm_board(bob_tok, room_id, service.read_board(bob_tok, room_id)["version"])

    # Both go unavailable so 24-hour grace expires and room closes.
    _close_private_room_via_grace(service, clock, room_id, alice_tok, bob_tok)

    # Both return ready and race to revive with their own successor.
    service.record_leadership_heartbeat(alice_tok, {"state": "ready", "rooms": None})
    service.record_leadership_heartbeat(bob_tok, {"state": "ready", "rooms": None})

    actors = {
        "alice": (alice_acct, alice_id, alice_tok),
        "bob": (bob_acct, bob_id, bob_tok),
    }
    second_loser = "bob" if first_winner == "alice" else "alice"
    w_acct, w_member, w_tok = actors[first_winner]
    l_acct, l_member, _ = actors[second_loser]

    revived = service.revive_private_room(w_acct, room_id, w_member)
    successor_id = revived["successor_room_id"]
    assert successor_id != room_id
    assert revived.get("already_revived") is not True

    # Second revival request returns already_revived pointing at the same single successor.
    second = service.revive_private_room(l_acct, room_id, l_member)
    assert second["successor_room_id"] == successor_id
    assert second["already_revived"] is True

    # Exactly one active successor room exists with the winner leading.
    room_view = service.list_rooms(w_tok)
    successors = [r for r in room_view if r["room_id"] == successor_id]
    assert len(successors) == 1
    assert successors[0]["leadership"]["leader"]["member_id"] == w_member


# ---------------------------------------------------------------------------
# 5. Revival vs. 24-hour Production Expiry (both orderings)
# ---------------------------------------------------------------------------


def test_race_revival_before_production_expiry(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_revive_before_expiry", clock)
    _, alice_acct, alice_id, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    room_id = _create_private_room(service, alice_tok)
    _close_private_room_via_grace(service, clock, room_id, alice_tok)

    # Order A: Advance to 23h59m (just before 24h expiry), revive succeeds.
    clock.advance(hours=23, minutes=59)
    service.record_leadership_heartbeat(alice_tok, {"state": "ready", "rooms": None})
    revived = service.revive_private_room(alice_acct, room_id, alice_id)
    successor_id = revived["successor_room_id"]
    assert successor_id != room_id

    # Crossing past the closed room's 24h expiry purges the old room, NOT the live successor.
    clock.advance(minutes=5)
    service.record_leadership_heartbeat(alice_tok, {"state": "ready", "rooms": None})
    service.sweep_private_rooms()
    assert service.read_board(alice_tok, successor_id)["room_id"] == successor_id


def test_race_production_expiry_before_revival(tmp_path) -> None:
    clock = ControlledClock()
    service = _service(tmp_path, "race_expiry_before_revive", clock)
    _, alice_acct, alice_id, alice_tok = _setup_account_and_member(
        service, "alice", "Alice Lead"
    )
    room_id = _create_private_room(service, alice_tok)
    _close_private_room_via_grace(service, clock, room_id, alice_tok)

    # Order B: Clock reaches 24h expiry before revival -> revival denied, room purged.
    clock.advance(hours=24, seconds=1)
    service.record_leadership_heartbeat(alice_tok, {"state": "ready", "rooms": None})
    with pytest.raises(CollaborationError) as exc:
        service.revive_private_room(alice_acct, room_id, alice_id)
    assert exc.value.code in {"not_found", "conflict"}

    service.sweep_private_rooms()
    with pytest.raises(CollaborationError) as exc2:
        service.read_board(alice_tok, room_id)
    assert exc2.value.code == "not_found"
