"""A private room share is spent once. The resulting membership has no TTL."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from threading import Barrier
from uuid import uuid4

import pytest
from legacy_invitations import seed_legacy_invitation
from teamup_server.collaboration import Collaboration, CollaborationError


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


@pytest.fixture
def team(tmp_path):
    now = datetime(2026, 12, 19, tzinfo=UTC)

    def advance(**delta):
        nonlocal now
        now += timedelta(**delta)

    def reopen():
        return Collaboration(tmp_path / "shares.db", {}, clock=lambda: now)

    service = reopen()
    password = "a sufficiently long password"
    for name in ("alice", "bob"):
        service.create_account(name, password)
    alice, bob = (service.login(name, password)["access_token"] for name in ("alice", "bob"))
    leader, _ = enroll(service, alice, "Leader")
    room = service.create_room(leader, "Plans", "Rules", "Protocol", visibility="private")["room_id"]
    service.read_board(leader, room)
    service.confirm_board(leader, room, 1)
    return service, leader, room, alice, bob, advance, reopen


def test_member_bound_invitation_tokens_are_retired(team):
    service, leader, room, _, bob, _, _ = team
    _, member_id = enroll(service, bob, "Reader")
    with pytest.raises(CollaborationError, match="invitation_token_retired"):
        service.invite_to_room(leader, room, member_id, str(uuid4()), issue_token=True)
    assert service.list_room_invitations(leader, room)["invitations"] == []
    named = service.invite_to_room(leader, room, member_id, str(uuid4()))
    assert "invitation_token" not in named


def test_share_for_account_before_member_exists(team):
    service, leader, room, alice, bob, advance, reopen = team
    request = str(uuid4())
    first = service.create_room_share(leader, room, request, username="bob")
    share = first.pop("share_token")
    assert re.fullmatch(rf"tu1\.{room}\.[A-Za-z0-9_-]{{43}}", share)
    assert first["username"] == "bob"
    assert service.create_room_share(leader, room, request, username="bob") == first
    assert service.list_room_shares(leader, room)["shares"] == [first]
    with pytest.raises(CollaborationError, match="conflict"):
        service.create_room_share(leader, room, request)

    outsider, _ = enroll(service, alice, "Other")
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(outsider, room, share)
    claimant, _ = enroll(service, bob, "Later")
    sibling, _ = enroll(service, bob, "Sibling")
    assert service.inbox(claimant, 0, 50, ("dm",)) == []
    assert service.redeem_room_share(claimant, room, share)["room_id"] == room
    membership = service.list_rooms(claimant, include_membership=True)[0]["membership_id"]
    assert service.list_room_shares(leader, room)["shares"] == []
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(sibling, room, share)

    service = reopen()
    assert service.redeem_room_share(claimant, room, share)["room_id"] == room
    with pytest.raises(CollaborationError):
        service.revoke_room_share(leader, room, first["share_id"])
    notices = service.room_notices(claimant, include_grants=True)["notices"]
    assert sum(notice["kind"] == "room_joined" for notice in notices) == 1
    advance(days=2)
    assert service.read_board(claimant, room)["version"] == 1
    assert service.list_rooms(claimant, include_membership=True)[0]["membership_id"] == membership


def test_unrestricted_share_has_one_winner_across_connections(team):
    service, leader, room, alice, bob, _, reopen = team
    receipt = service.create_room_share(leader, room, str(uuid4()))
    assert receipt["username"] is None
    share = receipt["share_token"]
    with pytest.raises(CollaborationError, match="conflict"):
        service.redeem_room_share(leader, room, share)
    claimants = [enroll(service, account, name)[0] for account, name in ((alice, "One"), (bob, "Two"))]
    barrier = Barrier(2)

    def claim(client, token):
        barrier.wait(timeout=10)
        try:
            return client.redeem_room_share(token, room, share)["room_id"]
        except CollaborationError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, (service, reopen()), claimants))
    assert sorted(results) == sorted((room, "forbidden"))
    winner, loser = (claimants[results.index(result)] for result in (room, "forbidden"))
    assert service.list_rooms(loser) == []
    service.leave_room(winner, room)
    for token in claimants:
        with pytest.raises(CollaborationError, match="forbidden"):
            service.redeem_room_share(token, room, share)


def test_revoke_racing_a_claim_has_one_winner_across_connections(team):
    service, leader, room, _, bob, _, reopen = team
    claimant, _ = enroll(service, bob, "Later")
    receipt = service.create_room_share(leader, room, str(uuid4()))
    barrier = Barrier(2)

    def attempt(action):
        barrier.wait(timeout=10)
        try:
            action()
            return "ready"
        except CollaborationError as error:
            return error.code

    other = reopen()
    with ThreadPoolExecutor(max_workers=2) as pool:
        revoked, claimed = pool.map(attempt, (
            lambda: service.revoke_room_share(leader, room, receipt["share_id"]),
            lambda: other.redeem_room_share(claimant, room, receipt["share_token"]),
        ))
    assert (revoked, claimed) in {("ready", "forbidden"), ("conflict", "ready")}
    joined = [item["room_id"] for item in service.list_rooms(claimant)]
    assert joined == ([room] if claimed == "ready" else [])
    assert service.list_room_shares(leader, room)["shares"] == []


def test_removed_member_cannot_reuse_or_reenter_with_older_share(team):
    service, leader, room, _, bob, advance, _ = team
    claimant, member_id = enroll(service, bob, "Later")
    used, unused = (
        service.create_room_share(leader, room, str(uuid4()))["share_token"] for _ in range(2)
    )
    service.redeem_room_share(claimant, room, used)
    membership = service.list_rooms(claimant, include_membership=True)[0]["membership_id"]
    advance(seconds=1)
    service.remove_room_member(leader, room, member_id, membership)
    for share in (used, unused):
        with pytest.raises(CollaborationError, match="forbidden"):
            service.redeem_room_share(claimant, room, share)
    advance(seconds=1)
    fresh = service.create_room_share(leader, room, str(uuid4()))["share_token"]
    assert service.redeem_room_share(claimant, room, fresh)["room_id"] == room


def test_revoked_expired_and_reopened_shares_do_not_grant_access(team):
    service, leader, room, alice, bob, advance, _ = team
    claimant, _ = enroll(service, bob, "Later")
    revoked, reopened = (service.create_room_share(leader, room, str(uuid4())) for _ in range(2))
    assert service.revoke_room_share(leader, room, revoked["share_id"])["revoked"]
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(claimant, room, revoked["share_token"])
    service.update_room_visibility(alice, room, 1, "public")
    with pytest.raises(CollaborationError):
        service.create_room_share(leader, room, str(uuid4()))
    service.record_leadership_heartbeat(leader, {"state": "ready", "rooms": None})
    service.update_room_visibility(alice, room, 2, "private", retention_choice="ordinary_backups")
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(claimant, room, reopened["share_token"])
    expiring = service.create_room_share(leader, room, str(uuid4()))
    advance(hours=24)
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(claimant, room, expiring["share_token"])
    assert service.list_room_shares(leader, room)["shares"] == []
    assert service.list_rooms(claimant) == []


def test_bad_restriction_never_creates_unrestricted_share(team):
    service, leader, room, _, bob, _, _ = team
    claimant, _ = enroll(service, bob, "Later")
    for username in (None, "", " ", "unknown", "BOB"):
        with pytest.raises(CollaborationError, match="invalid_request"):
            service.create_room_share(leader, room, str(uuid4()), username=username)
    service.disable_account("bob")
    with pytest.raises(CollaborationError, match="invalid_request"):
        service.create_room_share(leader, room, str(uuid4()), username="bob")
    assert service.list_room_shares(leader, room)["shares"] == []
    share = service.create_room_share(leader, room, str(uuid4()))
    with pytest.raises(CollaborationError, match="unauthorized"):
        service.redeem_room_share(claimant, room, share["share_token"])
    assert service.list_room_shares(leader, room)["shares"][0]["share_id"] == share["share_id"]


def test_share_cannot_fall_back_to_named_invite_or_cross_rooms(team):
    service, leader, room, _, bob, _, _ = team
    claimant, member = enroll(service, bob, "Later")
    other_room = service.create_room(leader, "Other", "", "", visibility="private")["room_id"]
    first = service.create_room_share(leader, room, str(uuid4()))
    with pytest.raises(CollaborationError):
        service.join_room(claimant, room, invitation_token=first["share_token"])
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(claimant, other_room, first["share_token"])
    named = seed_legacy_invitation(
        service._db_path,
        room_id=room,
        invitee_member_id=member,
        issuer_token=leader,
        client_request_id=str(uuid4()),
        now=service._clock(),
    )
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(claimant, room, named["invitation_token"])
    assert service.list_rooms(claimant) == []
    service.archive_room(leader, room)
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(claimant, room, first["share_token"])


def test_ordinary_member_cannot_manage_shares(team):
    service, leader, room, _, bob, _, _ = team
    peer, _ = enroll(service, bob, "Peer")
    share = service.create_room_share(leader, room, str(uuid4()))
    service.redeem_room_share(peer, room, share["share_token"])
    pending = service.create_room_share(leader, room, str(uuid4()))
    with pytest.raises(CollaborationError, match="forbidden"):
        service.create_room_share(peer, room, str(uuid4()))
    with pytest.raises(CollaborationError, match="forbidden"):
        service.list_room_shares(peer, room)
    with pytest.raises(CollaborationError, match="forbidden"):
        service.revoke_room_share(peer, room, pending["share_id"])


def test_share_admission_retires_pending_named_grants_including_ledger(team, tmp_path):
    service, leader, room, _, bob, _, _ = team
    claimant, member_id = enroll(service, bob, "Later")
    grants = [
        seed_legacy_invitation(
            service._db_path,
            room_id=room,
            invitee_member_id=member_id,
            issuer_token=leader,
            client_request_id=str(uuid4()),
            now=service._clock(),
        )
        for _ in range(2)
    ]
    share = service.create_room_share(leader, room, str(uuid4()))
    ledger = tmp_path / "decisions.jsonl"
    service = Collaboration(
        tmp_path / "shares.db", {}, clock=lambda: datetime(2026, 12, 19, tzinfo=UTC),
        reconciliation_ledger_path=ledger,
    )
    service.redeem_room_share(claimant, room, share["share_token"])
    assert service.list_my_invitations(claimant)["invitations"] == []
    decisions = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert {
        row["payload"]["invitation_id"] for row in decisions
        if row["kind"] == "invitation_finalized" and row["payload"]["status"] == "revoked"
    } == {grant["invitation_id"] for grant in grants}
    service.leave_room(claimant, room)
    for grant in grants:
        with pytest.raises(CollaborationError, match="forbidden"):
            service.join_room(claimant, room, invitation_token=grant["invitation_token"])


def test_voluntary_departure_fences_older_shares_for_leaver_only(team):
    service, leader, room, _, bob, _, reopen = team
    leaver, member_id = enroll(service, bob, "Later")
    other, _ = enroll(service, bob, "Other")
    grant = service.invite_to_room(leader, room, member_id, str(uuid4()))
    service.join_room(leaver, room, invitation_id=grant["invitation_id"])
    old = service.create_room_share(leader, room, str(uuid4()))["share_token"]
    service.leave_room(leaver, room)
    service = reopen()
    with pytest.raises(CollaborationError, match="forbidden"):
        service.redeem_room_share(leaver, room, old)
    assert service.redeem_room_share(other, room, old)["room_id"] == room
    fresh = service.create_room_share(leader, room, str(uuid4()))["share_token"]
    assert service.redeem_room_share(leaver, room, fresh)["room_id"] == room


def test_forced_removal_blocks_old_shares_for_account_without_disturbing_siblings(team):
    service, leader, room, alice, bob, _, reopen = team
    removed, member_id = enroll(service, bob, "Removed")
    retained, _ = enroll(service, bob, "Retained")
    def issue(**options):
        return service.create_room_share(leader, room, str(uuid4()), **options)["share_token"]

    service.redeem_room_share(removed, room, issue())
    receipt = issue()
    service.redeem_room_share(retained, room, receipt)
    old, restricted = issue(), issue(username="bob")
    membership = service.list_rooms(removed, include_membership=True)[0]["membership_id"]
    service.remove_room_member(leader, room, member_id, membership)
    service = reopen()
    sibling, _ = enroll(service, bob, "NewSibling")
    for secret in (old, restricted):
        with pytest.raises(CollaborationError, match="forbidden"):
            service.redeem_room_share(sibling, room, secret)
    assert service.read_board(retained, room)["version"] == 1
    assert service.redeem_room_share(retained, room, receipt)["room_id"] == room
    other, _ = enroll(service, alice, "Other")
    assert service.redeem_room_share(other, room, old)["room_id"] == room
    assert service.redeem_room_share(sibling, room, issue(username="bob"))["room_id"] == room


@pytest.mark.parametrize("resolution", ["expired", "revoked", "claimed"])
def test_retry_create_requires_pending_share(team, resolution):
    service, leader, room, _, bob, advance, _ = team
    request = str(uuid4())
    share = service.create_room_share(leader, room, request)
    if resolution == "expired":
        advance(hours=24)
    elif resolution == "revoked":
        service.revoke_room_share(leader, room, share["share_id"])
    else:
        claimant, _ = enroll(service, bob, "Later")
        service.redeem_room_share(claimant, room, share["share_token"])
    with pytest.raises(CollaborationError, match="conflict"):
        service.create_room_share(leader, room, request)


def test_new_leader_controls_existing_room_shares(team):
    service, leader, room, alice, bob, _, _ = team
    successor, member_id = enroll(service, alice, "Successor")
    named = service.invite_to_room(leader, room, member_id, str(uuid4()))
    service.join_room(successor, room, invitation_id=named["invitation_id"])
    service.read_board(successor, room)
    service.confirm_board(successor, room, 1)
    service.record_leadership_heartbeat(successor)
    pending, valid = (service.create_room_share(leader, room, str(uuid4())) for _ in range(2))
    service.handoff_room_leadership(leader, room, 1, "auto")
    with pytest.raises(CollaborationError, match="forbidden"):
        service.revoke_room_share(leader, room, pending["share_id"])
    assert service.revoke_room_share(successor, room, pending["share_id"])["revoked"]
    peer, _ = enroll(service, bob, "Peer")
    assert service.redeem_room_share(peer, room, valid["share_token"])["room_id"] == room


def test_legacy_named_tokens_need_a_new_invitation_after_leave(team):
    service, leader, room, _, bob, _, _ = team
    peer, member_id = enroll(service, bob, "Peer")
    sibling, _ = enroll(service, bob, "Sibling")
    old, other = (
        seed_legacy_invitation(
            service._db_path,
            room_id=room,
            invitee_member_id=member_id,
            issuer_token=leader,
            client_request_id=str(uuid4()),
            now=service._clock(),
        )
        for _ in range(2)
    )
    with pytest.raises(CollaborationError, match="forbidden"):
        service.join_room(sibling, room, invitation_token=old["invitation_token"])
    service.join_room(peer, room, invitation_token=old["invitation_token"])
    service.leave_room(peer, room)
    for grant in (old, other):
        with pytest.raises(CollaborationError, match="forbidden"):
            service.join_room(peer, room, invitation_token=grant["invitation_token"])
    new = seed_legacy_invitation(
        service._db_path,
        room_id=room,
        invitee_member_id=member_id,
        issuer_token=leader,
        client_request_id=str(uuid4()),
        now=service._clock(),
    )
    assert service.join_room(peer, room, invitation_token=new["invitation_token"])["room_id"] == room
