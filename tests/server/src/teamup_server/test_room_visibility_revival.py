"""Hidden rooms: reviving a closed room never widens who can see it.

Contract: docs/modules/room-visibility.md (Closure, purge, revival and archives).
A successor's list is never wider than the list of the old room's family at the moment
of revival, a rejoin fence survives revival, and a roster member whose account is not on
the successor's list is neither invited nor notified. Everything goes through the public
HTTP API.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration

from tests.server.src.teamup_server.visibility_world import Member, World

WATCHED = (
    "/v1/invitations", "/v1/inbox", "/v1/room-notices?include_grants=true", "/v1/dms",
    "/v1/rooms/archive", "/v1/room-directory", "/v1/task-reminders", "/v1/rooms",
)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@dataclass
class Family:
    """A hidden root led by alice, and a child led by bobby that has closed."""

    lead: Member       # alice, leads the root
    bob: Member        # bobby, trusted in the root, leads the child, is in the root
    bob_two: Member    # bobby, in no room: revives the child as a root room
    carol: Member
    dave: Member
    root: str
    child: str


def _error(response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    return response.status_code, error["code"], error.get("reason")


def _family(world: World, *, before_closure=None, lead_stays_for: int = 49) -> Family:
    accounts = {name: world.account(name) for name in ("alice", "bobby", "carol", "dave")}
    lead = world.member(accounts["alice"], "Lead")
    bob, bob_two = world.member(accounts["bobby"], "Bob"), world.member(accounts["bobby"], "Bob Two")
    carol, dave = world.member(accounts["carol"], "Carol"), world.member(accounts["dave"], "Dave")
    root = world.hidden_room(lead, name="Root plan", visible_to=["bobby", "carol", "dave"])
    for member in (bob, carol, dave):
        world.join(member, root)
    pool = world.ok(lead, "GET", f"/v1/rooms/{root}/trusted-pool")
    world.ok(
        accounts["alice"], "POST", f"/v1/account/rooms/{root}/trusted-pool",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [accounts["bobby"].owner_id]},
    )
    child = world.ok(
        bob, "POST", f"/v1/rooms/{root}/children",
        {"name": "Root plan child", "client_request_id": str(uuid4())},
    )["room_id"]
    world.ack(bob, child)
    for member in (carol, dave):
        world.join(member, child)
    family = Family(lead, bob, bob_two, carol, dave, root, child)
    if before_closure is not None:
        before_closure(family)
    _close_child(world, family, lead_stays_for)
    return family


def _close_child(world: World, family: Family, lead_stays_for: int) -> None:
    """The child's only trusted leader goes away; the root's leader stays.

    ``lead_stays_for`` counts half hours: below 49 the root's leader goes away too,
    later than the child's, so the root closes while the child can still be revived.
    """
    world.core.record_leadership_heartbeat(family.bob.token)
    world.core.record_leadership_heartbeat(family.lead.token)
    for _ in range(2):
        world.clock.advance(minutes=1)
        world.core.record_leadership_heartbeat(family.lead.token)
    world.core.sweep_private_rooms()
    for half_hour in range(49):
        world.clock.advance(minutes=30)
        if half_hour < lead_stays_for:
            world.core.record_leadership_heartbeat(family.lead.token)
        world.core.sweep_private_rooms()
    assert world.rows("SELECT archive_reason FROM rooms WHERE room_id = ?", family.child) == [
        ("trusted_leadership_lost",)
    ]
    assert world.rows("SELECT archived_at FROM rooms WHERE room_id = ?", family.root) == [(None,)]


def _revoke(world: World, family: Family, member: Member) -> None:
    world.ok(member, "POST", f"/v1/rooms/{family.root}/leave")
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to/revoke",
        {"username": member.account.username},
    )


def _revive(world: World, family: Family, reviver: Member) -> dict:
    return world.ok(
        reviver.account, "POST", f"/v1/account/rooms/{family.child}/revive",
        {"member_id": reviver.member_id},
    )


def _seen(world: World, member: Member) -> dict[str, bytes]:
    return {path: world.get(member, path).content for path in WATCHED}


def _listed(world: World, room_id: str) -> set[str]:
    return {
        row[0] for row in world.rows(
            "SELECT a.username FROM room_visible_to AS v JOIN accounts AS a USING (owner_id) "
            "WHERE v.room_id = ?", room_id,
        )
    }


def _invited(world: World, room_id: str) -> set[str]:
    return {
        row[0] for row in world.rows(
            "SELECT invitee_member_id FROM room_invitations WHERE room_id = ? AND status = 'pending'",
            room_id,
        )
    }


def _assert_absent(world: World, member: Member, room_id: str) -> None:
    """``room_id`` answers ``member`` exactly as an unused room ID does."""
    unused = str(uuid4())
    for path in ("/v1/rooms/{id}", "/v1/rooms/{id}/members", "/v1/rooms/{id}/visible-to"):
        real, fake = world.get(member, path.format(id=room_id)), world.get(member, path.format(id=unused))
        assert (real.status_code, real.content.replace(room_id.encode(), b"")) == (
            fake.status_code, fake.content.replace(unused.encode(), b"")
        ), path
    real, fake = world.post(member, f"/v1/rooms/{room_id}/join"), world.post(member, f"/v1/rooms/{unused}/join")
    assert (real.status_code, real.content) == (fake.status_code, fake.content)
    assert real.status_code == 404
    assert room_id not in world.directory_ids(member)


def test_reviving_a_child_as_a_root_room_does_not_put_a_revoked_account_back(world: World) -> None:
    family = _family(world)
    _revoke(world, family, family.dave)
    before = _seen(world, family.dave)

    revived = _revive(world, family, family.bob_two)  # not in the root: the successor is a root

    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] is None
    # The child's list was frozen with dave on it. The root's list no longer has him.
    assert _listed(world, successor) == {"alice", "bobby", "carol"}
    assert family.dave.member_id not in revived["invited_member_ids"]
    assert family.dave.member_id not in _invited(world, successor)
    assert _seen(world, family.dave) == before
    _assert_absent(world, family.dave, successor)
    # Accounts that are still listed come along as before.
    assert family.carol.member_id in _invited(world, successor)
    world.join(family.carol, successor)


def test_reviving_a_child_under_its_parent_neither_invites_nor_notifies_a_revoked_account(
    world: World,
) -> None:
    family = _family(world)
    _revoke(world, family, family.dave)
    before = _seen(world, family.dave)
    signals: list[int] = []
    control: list[int] = []

    # Change hints are delivered inside one Server process, so this revival runs on a
    # Server object the test can listen on (the same database and ledger file).
    core = Collaboration(
        world.db_path, {}, clock=world.clock,
        reconciliation_ledger_path=world.root / "reconciliation.jsonl",
    )
    with core.inbox_changes(family.dave.token)(lambda: signals.append(1)), \
            core.inbox_changes(family.carol.token)(lambda: control.append(1)):
        # bob is in the root, so the successor stays a child.
        revived = core.revive_private_room(family.bob.account.session, family.child, family.bob.member_id)

    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] == family.root
    assert _listed(world, successor) == set()  # a child has no rows; it uses the root's list
    assert family.dave.member_id not in revived["invited_member_ids"]
    # No row at all for dave's member: a later grant must not find a stale invitation.
    assert world.rows(
        "SELECT COUNT(*) FROM room_invitations WHERE room_id = ? AND invitee_member_id = ?",
        successor, family.dave.member_id,
    ) == [(0,)]
    assert signals == [] and control != []
    assert _seen(world, family.dave) == before
    _assert_absent(world, family.dave, successor)
    assert family.carol.member_id in _invited(world, successor)

    # Granting dave's account again does not turn anything from the revival live.
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to", {"username": "dave"}
    )
    assert world.ok(family.dave, "GET", "/v1/invitations")["invitations"] == []


def test_reviving_a_child_after_its_root_closed_uses_the_roots_frozen_list(world: World) -> None:
    # The root's leader goes away five hours after the child's, so the root closes five
    # hours after the child and well inside the child's 24 hour revival window.
    family = _family(world, lead_stays_for=10)
    _revoke(world, family, family.dave)  # the root is still open, dave leaves its list
    world.clock.advance(hours=6)
    world.core.sweep_private_rooms()
    assert world.rows(
        "SELECT archive_reason, purged_at FROM rooms WHERE room_id IN (?, ?) ORDER BY room_id = ?",
        family.root, family.child, family.root,
    ) == [("trusted_leadership_lost", None), ("trusted_leadership_lost", None)]
    # The root froze its list without dave; the child had frozen it with him.
    frozen = dict(world.rows(
        "SELECT room_id, frozen_visible_to FROM rooms WHERE room_id IN (?, ?)", family.root, family.child
    ))
    assert family.dave.account.owner_id in frozen[family.child]
    assert family.dave.account.owner_id not in frozen[family.root]

    revived = _revive(world, family, family.bob_two)

    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] is None
    assert _listed(world, successor) == {"alice", "bobby", "carol"}
    assert family.dave.member_id not in _invited(world, successor)
    _assert_absent(world, family.dave, successor)


def test_a_revival_is_not_a_way_round_a_fence_set_on_the_root(world: World) -> None:
    def remove_carol_from_the_root(family: Family) -> None:
        world.remove(family.lead, family.root, family.carol)  # she keeps her child membership

    family = _family(world, before_closure=remove_carol_from_the_root)
    carol_two = world.member(family.carol.account, "Carol Two")
    assert _error(world.post(carol_two, f"/v1/rooms/{family.root}/join")) == (403, "forbidden", None)

    revived = _revive(world, family, family.bob_two)

    successor = revived["successor_room_id"]
    # Carol's account is still listed, so it comes along, and so does its fence.
    assert _listed(world, successor) == {"alice", "bobby", "carol", "dave"}
    assert world.rows(
        "SELECT owner_id FROM room_visible_to_fences WHERE room_id = ?", successor
    ) == [(family.carol.account.owner_id,)]
    assert family.carol.member_id not in revived["invited_member_ids"]
    assert family.carol.member_id not in _invited(world, successor)
    for member in (family.carol, carol_two):
        assert _error(world.post(member, f"/v1/rooms/{successor}/join")) == (403, "forbidden", None)
    listing = world.ok(family.bob_two, "GET", f"/v1/rooms/{successor}/visible-to")
    assert {a["username"]: a["fenced"] for a in listing["accounts"]} == {
        "alice": False, "bobby": False, "carol": True, "dave": False
    }
    # An unfenced roster member is invited as before; a trusted human lifts the fence.
    assert family.dave.member_id in _invited(world, successor)
    world.ok(family.bob.account, "POST", f"/v1/account/rooms/{successor}/visible-to", {"username": "carol"})
    world.join(carol_two, successor)


def test_a_fence_set_on_the_child_follows_it_into_the_successor_under_the_parent(world: World) -> None:
    def remove_carol_from_the_child(family: Family) -> None:
        world.remove(family.bob, family.child, family.carol)

    family = _family(world, before_closure=remove_carol_from_the_child)

    revived = _revive(world, family, family.bob)

    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] == family.root
    assert world.rows(
        "SELECT owner_id FROM room_visible_to_fences WHERE room_id = ?", successor
    ) == [(family.carol.account.owner_id,)]
    assert _error(world.post(family.carol, f"/v1/rooms/{successor}/join")) == (403, "forbidden", None)
    world.join(family.dave, successor)


def test_an_account_deleted_after_closure_is_not_carried_into_the_successor(world: World) -> None:
    family = _family(world)
    world.core.disable_account("carol")

    successor = _revive(world, family, family.bob_two)["successor_room_id"]

    assert _listed(world, successor) == {"alice", "bobby", "dave"}
    assert family.carol.member_id not in _invited(world, successor)


def test_a_membership_kept_in_a_closed_child_opens_nothing_after_a_revoke(world: World) -> None:
    family = _family(world)
    child = f"/v1/rooms/{family.child}"
    reads = (child, f"{child}/messages", f"{child}/members", f"{child}/board", f"{child}/visible-to")
    open_before = [path for path in reads if world.get(family.dave, path).status_code == 200]
    assert f"{child}/messages" in open_before and child in open_before

    _revoke(world, family, family.dave)

    # The membership row is still there; it no longer opens the room.
    assert world.rows(
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?",
        family.child, family.dave.member_id,
    ) == [(1,)]
    for path in reads:
        assert world.get(family.dave, path).status_code == 404, path
    for path in open_before:
        assert world.get(family.carol, path).status_code == 200, path


def test_a_server_without_its_ledger_refuses_to_revive_a_hidden_room(world: World) -> None:
    family = _family(world)
    world.ledger = False
    world.start()
    rooms_before = world.rows("SELECT COUNT(*) FROM rooms")

    for reviver in (family.bob, family.bob_two):
        refused = world.post(
            reviver.account, f"/v1/account/rooms/{family.child}/revive", {"member_id": reviver.member_id}
        )
        assert _error(refused) == (409, "conflict", "reconciliation_ledger_required")
    assert world.rows("SELECT COUNT(*) FROM rooms") == rooms_before
    assert world.rows(
        "SELECT revived_into_room_id FROM rooms WHERE room_id = ?", family.child
    ) == [(None,)]
    # An account that cannot see the room still learns nothing, ledger or not.
    outsider = world.member(world.account("erin"), "Erin")
    assert _error(world.post(
        outsider.account, f"/v1/account/rooms/{family.child}/revive", {"member_id": outsider.member_id}
    )) == (404, "not_found", None)

    world.ledger = True
    world.start()
    assert _revive(world, family, family.bob)["parent_room_id"] == family.root


