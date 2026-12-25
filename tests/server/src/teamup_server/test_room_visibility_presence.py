"""Hidden rooms: presence and reachability follow the list.

Contract: docs/modules/room-visibility.md (Other surfaces). A shared hidden room counts
for ``GET /v1/presence`` and for the ``reachability.rooms`` echo only while the caller's
account may still be told about that room. The case that matters is a revoked account
whose member keeps a membership in an archived child: the membership row is still
there, the right to see through it is not.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from tests.server.src.teamup_server.test_room_visibility_revival import _family, _revoke
from tests.server.src.teamup_server.visibility_world import Member, World


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _heartbeat(world: World, member: Member, rooms: list[str]) -> None:
    world.ok(member, "POST", "/v1/presence/heartbeat", {"reachability": {"state": "ready", "rooms": rooms}})


def _presence(world: World, member: Member) -> dict[str, dict]:
    return {entry["member_id"]: entry for entry in world.ok(member, "GET", "/v1/presence")["members"]}


def _rooms(entry: dict) -> list[str]:
    return (entry.get("reachability") or {}).get("rooms", [])


def test_a_revoked_account_sees_no_presence_through_an_archived_hidden_child(world: World) -> None:
    family = _family(world)
    root, child, bob, carol, dave = family.root, family.child, family.bob, family.carol, family.dave
    _heartbeat(world, bob, [child, root])
    _heartbeat(world, carol, [child, root])
    # Before the revoke dave shares the root and the archived child with the others.
    _heartbeat(world, dave, [child, root])
    before = _presence(world, dave)
    assert {bob.member_id, carol.member_id, family.lead.member_id} <= set(before)

    _revoke(world, family, dave)  # he leaves the root; the archived child membership stays
    assert world.rows(
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?", child, dave.member_id
    ) == [(1,)]
    unused = str(uuid4())
    _heartbeat(world, dave, [child, root, unused])
    seen = _presence(world, dave)

    # Nobody is visible through the child any more, and his own echo names no room:
    # an echoed room ID would tell him that the ID exists.
    assert set(seen) == {dave.member_id}
    assert _rooms(seen[dave.member_id]) == []
    # The answer is the one a member who shares nothing gets.
    stranger = world.member(world.account("erin"), "Erin")
    _heartbeat(world, stranger, [child, root, unused])
    stranger_view = _presence(world, stranger)
    assert set(stranger_view) == {stranger.member_id}
    assert _rooms(stranger_view[stranger.member_id]) == []
    # The others no longer see him through it either.
    assert dave.member_id not in _presence(world, bob)

    # Listed accounts are unaffected: carol still sees bob through both rooms.
    carol_view = _presence(world, carol)
    assert sorted(_rooms(carol_view[bob.member_id])) == sorted([child, root])


def test_presence_in_rooms_that_are_not_hidden_is_unchanged(world: World) -> None:
    alice, bobby = world.account("alice"), world.account("bobby")
    lead, bob = world.member(alice, "Lead"), world.member(bobby, "Bob")
    plain = world.ok(lead, "POST", "/v1/rooms", {"name": "Open room"})["room_id"]
    private = world.ok(
        lead, "POST", "/v1/rooms",
        {"name": "Private room", "visibility": "private", "retention_choice": "ordinary_backups"},
    )["room_id"]
    world.ack(lead, plain)
    world.ack(lead, private)
    world.join(bob, plain)
    invitation = world.ok(
        lead, "POST", f"/v1/rooms/{private}/invitations",
        {"member_id": bob.member_id, "client_request_id": str(uuid4())},
    )
    world.ok(bob, "POST", f"/v1/rooms/{private}/join", {"invitation_id": invitation["invitation_id"]})
    _heartbeat(world, lead, [plain, private])
    _heartbeat(world, bob, [plain, private])

    assert sorted(_rooms(_presence(world, bob)[lead.member_id])) == sorted([plain, private])
    assert sorted(_rooms(_presence(world, lead)[bob.member_id])) == sorted([plain, private])
