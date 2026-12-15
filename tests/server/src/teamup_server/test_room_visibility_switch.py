"""Tests for switching active rooms between public and private (#322)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def _enroll(svc: Collaboration, enroll_tok: str, name: str) -> dict[str, str]:
    tok = token_urlsafe(32)
    prof = svc.enroll(
        enroll_tok,
        harness_instance_id=f"h-{name}",
        session_key=f"s-{name}",
        member_token=tok,
        name=name,
        description=f"{name} role",
    )
    return {"member_id": prof["member_id"], "token": tok}


def test_public_to_private_and_back_preserves_id_memberships_and_enforces_invariants(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC))
    svc = Collaboration(tmp_path / "teamup.db", {}, clock=clock)
    for user in ("alice", "bob", "carol", "dave"):
        svc.create_account(user, "a sufficiently long password")
    alice_e = svc.login("alice", "a sufficiently long password", purpose="enrollment")["access_token"]
    bob_e = svc.login("bob", "a sufficiently long password", purpose="enrollment")["access_token"]
    carol_e = svc.login("carol", "a sufficiently long password", purpose="enrollment")["access_token"]
    dave_e = svc.login("dave", "a sufficiently long password", purpose="enrollment")["access_token"]

    alice = _enroll(svc, alice_e, "Alice")
    bob = _enroll(svc, bob_e, "Bob")
    carol = _enroll(svc, carol_e, "Carol")
    dave = _enroll(svc, dave_e, "Dave")

    # 1. Start as a public room with Alice (leader) and Bob (member).
    room_id = svc.create_room(alice["token"], "Project", rules="R", protocol="P", visibility="public")["room_id"]
    svc.read_board(alice["token"], room_id)
    svc.confirm_board(alice["token"], room_id, 1)
    svc.join_room(bob["token"], room_id)
    svc.read_board(bob["token"], room_id)
    svc.confirm_board(bob["token"], room_id, 1)
    svc.send_message(alice["token"], room_id, "m1", "Early public message")

    # Unauthorized non-trusted human (bob) cannot switch visibility.
    with pytest.raises(CollaborationError) as exc_info:
        svc.update_room_visibility(bob_e, room_id, 1, "private")
    assert exc_info.value.code == "forbidden"

    # Public child under public parent blocks public -> private switch!
    pub_child = svc.create_linked_room(
        alice["token"], room_id, "Public Child", "R", "P", "since_joining", "c-pub", visibility="public"
    )["room_id"]
    with pytest.raises(CollaborationError) as exc_info:
        svc.update_room_visibility(alice_e, room_id, 1, "private")
    assert exc_info.value.code == "conflict"

    # Close public child so parent can become private.
    svc.archive_room(alice["token"], pub_child)

    # 2. Switch Public -> Private!
    res = svc.update_room_visibility(alice_e, room_id, 1, "private", retention_choice="ordinary_backups")
    assert res["room_id"] == room_id
    assert res["visibility"] == "private"
    assert res["policy_revision"] == 2

    # Stale policy_revision is rejected.
    with pytest.raises(CollaborationError) as exc_info:
        svc.update_room_visibility(alice_e, room_id, 1, "public")
    assert exc_info.value.code == "conflict"

    # Existing member Bob keeps access and sees the system line about prior copies.
    hist = svc.history(bob["token"], room_id, 0, 20)["messages"]
    assert any("copies already received cannot be retrieved" in m["text"] for m in hist)

    # Non-member Carol is now blocked without an invitation.
    with pytest.raises(CollaborationError) as exc_info:
        svc.join_room(carol["token"], room_id)
    assert exc_info.value.code == "forbidden"

    # Private child under private parent cannot be switched to public!
    priv_child = svc.create_linked_room(
        alice["token"], room_id, "Private Child", "R", "P", "since_joining", "c-priv",
        visibility="private", retention_choice="ordinary_backups",
    )["room_id"]
    with pytest.raises(CollaborationError) as exc_info:
        svc.update_room_visibility(alice_e, priv_child, 1, "public")
    assert exc_info.value.code == "conflict"

    # Issue a pending invitation to Dave before switching back to public.
    svc.invite_to_room(alice["token"], room_id, dave["member_id"], "inv-dave")
    svc.send_message(alice["token"], room_id, "m2", "Private period message")

    # 3. Switch Private -> Public (defaults new joiners to since_joining and revokes pending invites).
    res2 = svc.update_room_visibility(alice_e, room_id, 2, "public")
    assert res2["visibility"] == "public"
    assert res2["history_policy"] == "since_joining"
    assert res2["policy_revision"] == 3
    assert res2["revoked_invitations"] == 1

    # Carol can now self-service join and only sees history from after her join (since_joining).
    svc.join_room(carol["token"], room_id)
    svc.read_board(carol["token"], room_id)
    svc.confirm_board(carol["token"], room_id, 1)
    carol_hist = svc.history(carol["token"], room_id, 0, 20)["messages"]
    assert all("Private period message" not in m["text"] for m in carol_hist)

    # Archived room cannot switch visibility.
    svc.archive_room(alice["token"], priv_child)
    svc.archive_room(alice["token"], room_id)
    with pytest.raises(CollaborationError) as exc_info:
        svc.update_room_visibility(alice_e, room_id, 3, "private")
    assert exc_info.value.code == "room_archived"


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_switch_respects_grace_deadline_between_sweeps(tmp_path: Path, offset: int) -> None:
    clock = _Clock(datetime(2026, 12, 13, tzinfo=UTC))
    svc = Collaboration(tmp_path / "teamup.db", {}, clock=clock)
    svc.create_account("alice", "a sufficiently long password")
    account = svc.login("alice", "a sufficiently long password")["access_token"]
    agent = _enroll(svc, account, "Alice")
    room_id = svc.create_room(agent["token"], "Offline", None, None, visibility="private")["room_id"]
    svc.sweep_private_rooms()
    clock.advance(hours=24, microseconds=offset)

    if offset < 0:
        assert svc.update_room_visibility(account, room_id, 1, "public")["visibility"] == "public"
        return

    with pytest.raises(CollaborationError) as error:
        svc.update_room_visibility(account, room_id, 1, "public")
    assert error.value.code == "room_archived"
    svc.sweep_private_rooms()
    archived = svc.list_archived_rooms(agent["token"], None, 10)["rooms"]
    assert archived[0]["archive_reason"] == "trusted_leadership_lost"
