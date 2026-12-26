"""Hidden rooms: reviving a closed room never widens who can see it.

Contract: docs/modules/room-visibility.md (Closure, purge, revival and archives).
A successor's list is never wider than the list of the old room's family at the moment
of revival, a rejoin fence survives revival, and a roster member whose account is not on
the successor's list is neither invited nor notified. Everything goes through the public
HTTP API.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError

from tests.server.src.teamup_server.visibility_world import (
    Member,
    World,
    unlisted_trusted_accounts,
)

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
    with closing(core), core.inbox_changes(family.dave.token)(lambda: signals.append(1)), \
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




# --- What a revival copies (room-visibility.md#what-a-revival-copies) ----------------


def _stored(world: World, table: str, room_id: str) -> set[str]:
    return {
        row[0] for row in world.rows(
            f"SELECT a.username FROM {table} AS t JOIN accounts AS a USING (owner_id) WHERE t.room_id = ?",
            room_id,
        )
    }


def _trust(world: World, human: Member, room_id: str, *accounts: Member, drop: tuple[Member, ...] = ()) -> None:
    ((revision,),) = world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)
    world.ok(
        human.account, "POST", f"/v1/account/rooms/{room_id}/trusted-pool",
        {
            "policy_revision": revision,
            "add_owner_ids": [member.account.owner_id for member in accounts],
            "remove_owner_ids": [member.account.owner_id for member in drop],
        },
    )


def _grant(world: World, who, room_id: str, member: Member) -> None:
    prefix = "/v1/rooms" if isinstance(who, Member) else "/v1/account/rooms"
    world.ok(who, "POST", f"{prefix}/{room_id}/visible-to", {"username": member.account.username})


def _revive_room(world: World, room_id: str, reviver: Member) -> dict:
    return world.ok(
        reviver.account, "POST", f"/v1/account/rooms/{room_id}/revive", {"member_id": reviver.member_id}
    )


def _close(world: World, room_id: str, leader: Member, *staying: Member) -> None:
    """``leader``'s room closes for lost leadership; the ``staying`` leaders keep theirs."""
    for member in (leader, *staying):
        world.core.record_leadership_heartbeat(member.token)
    for minutes in (1, 1, *(30 for _ in range(49))):
        world.clock.advance(minutes=minutes)
        for member in staying:
            world.core.record_leadership_heartbeat(member.token)
        world.core.sweep_private_rooms()
    assert world.rows("SELECT archive_reason, purged_at FROM rooms WHERE room_id = ?", room_id) == [
        ("trusted_leadership_lost", None)
    ]


def _task(world: World, creator: Member, room_id: str, title: str, *addressed: Member) -> None:
    world.ok(creator, "POST", f"/v1/rooms/{room_id}/tasks", {
        "client_task_id": str(uuid4()), "title": title,
        "addressed_member_ids": [member.member_id for member in addressed],
    })


def _addressees(world: World, room_id: str) -> dict[str, set[str]]:
    tasks: dict[str, set[str]] = {}
    for title, member_id in world.rows(
        "SELECT t.title, a.member_id FROM tasks AS t LEFT JOIN task_addressees AS a USING (task_id) "
        "WHERE t.room_id = ?", room_id,
    ):
        tasks.setdefault(title, set()).update({member_id} - {None})
    return tasks


@pytest.mark.parametrize("placement", ["root", "child"])
def test_everything_a_revival_copies_leaves_a_held_out_account_behind(world: World, placement: str) -> None:
    """Every row of the contract's table, for both kinds of successor, over two revivals."""
    def fill(family: Family) -> None:
        # Carol gets every kind of standing the child can hold.
        _trust(world, family.bob, family.child, family.carol)
        ((epoch,),) = world.rows(
            "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", family.child
        )
        ((membership,),) = world.rows(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            family.child, family.carol.member_id,
        )
        world.ok(family.bob, "POST", f"/v1/rooms/{family.child}/leadership/deputy", {
            "leadership_epoch": epoch, "member_id": family.carol.member_id, "membership_id": membership,
        })
        _task(world, family.bob, family.child, "for carol", family.carol)
        _task(world, family.bob, family.child, "for both", family.carol, family.dave)
        _task(world, family.bob, family.child, "for all")

    family = _family(world, before_closure=fill)
    carol_two = world.member(family.carol.account, "Carol Two")
    dave_two = world.member(family.dave.account, "Dave Two")
    assert _stored(world, "room_trusted_pool", family.child) == {"bobby", "carol"}
    world.remove(family.lead, family.root, family.carol)  # fenced
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to/revoke",
        {"username": "carol"},
    )
    as_root = placement == "root"
    reviver = family.bob_two if as_root else family.bob
    before = _seen(world, family.carol)

    # First revival: carol was revoked and fenced in the family's root.
    revived = _revive_room(world, family.child, reviver)
    first = revived["successor_room_id"]

    assert revived["parent_room_id"] == (None if as_root else family.root)
    assert _listed(world, first) == ({"alice", "bobby", "dave"} if as_root else set())
    assert _stored(world, "room_visible_to_fences", first) == ({"carol"} if as_root else set())
    assert _stored(world, "room_trusted_pool", first) == {"bobby"}
    assert world.rows(
        "SELECT leader_member_id, deputy_member_id FROM room_leadership WHERE room_id = ?", first
    ) == [(reviver.member_id, None)]
    assert revived["invited_member_ids"] == sorted(_invited(world, first), key=revived["invited_member_ids"].index)
    assert family.carol.member_id not in _invited(world, first)
    assert family.dave.member_id in _invited(world, first)
    # A task that only carol could read does not become a task that everybody can read.
    assert _addressees(world, first) == {
        "for carol": {reviver.member_id}, "for both": {family.dave.member_id}, "for all": set(),
    }
    for table in (
        "room_pool_proposals", "room_shares", "room_control_notices", "messages", "retired_room_access",
    ):
        assert world.rows(f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", first) == [(0,)], table
    assert _seen(world, family.carol) == before
    _assert_absent(world, family.carol, first)

    # An agent lists carol again: no trust and no way in comes back with the listing.
    world.ack(reviver, first)
    _grant(world, reviver if as_root else family.lead, first if as_root else family.root, family.carol)
    for member in (family.carol, carol_two):
        assert _error(world.post(member, f"/v1/rooms/{first}/join")) == (403, "forbidden", None)
        assert world.post(
            member.account, f"/v1/account/rooms/{first}/recover-leadership", {"member_id": member.member_id}
        ).status_code in (403, 404)

    # Second revival: dave was trusted in the first successor and is then removed.
    world.join(family.dave, first)
    _trust(world, reviver, first, family.dave)
    if as_root:
        world.remove(reviver, first, family.dave)
    else:
        world.remove(family.lead, family.root, family.dave)
    _close(world, first, reviver, family.lead)
    revived = _revive_room(world, first, reviver)
    second = revived["successor_room_id"]

    assert revived["parent_room_id"] == (None if as_root else family.root)
    assert _listed(world, second) == ({"alice", "bobby", "carol", "dave"} if as_root else set())
    assert _stored(world, "room_visible_to_fences", second) == ({"carol", "dave"} if as_root else set())
    assert _stored(world, "room_trusted_pool", second) == {"bobby"}
    assert _invited(world, second) == set()
    assert _addressees(world, second) == {
        "for carol": {reviver.member_id}, "for both": {reviver.member_id}, "for all": set(),
    }
    for member in (family.carol, carol_two, family.dave, dave_two):
        assert _error(world.post(member, f"/v1/rooms/{second}/join")) == (403, "forbidden", None)
    assert unlisted_trusted_accounts(world) == []


def _both_closed(world: World) -> Family:
    """The child closes, then the root; carol is trusted in the child, both can be revived."""
    def trust_carol(family: Family) -> None:
        _trust(world, family.bob, family.child, family.carol)

    family = _family(world, before_closure=trust_carol, lead_stays_for=10)
    world.clock.advance(hours=6)
    world.core.sweep_private_rooms()
    assert world.rows("SELECT archive_reason FROM rooms WHERE room_id = ?", family.root) == [
        ("trusted_leadership_lost",)
    ]
    return family


def _child_views(world: World, family: Family, member: Member) -> tuple:
    """What ``member`` is told about reviving the closed child, by every route that says."""
    guidance = world.get(member, f"/v1/rooms/{family.child}/revive")
    archived = [
        room for room in world.ok(member, "GET", "/v1/rooms/archive")["rooms"]
        if room["room_id"] == family.child
    ]
    attempt = world.post(
        member.account, f"/v1/account/rooms/{family.child}/revive", {"member_id": member.member_id}
    )
    return guidance.status_code, guidance.content, archived, attempt.status_code, attempt.content


def test_a_child_revived_after_its_root_follows_the_revived_root(world: World) -> None:
    family = _both_closed(world)
    root_two = _revive_room(world, family.root, family.lead)["successor_room_id"]
    world.ack(family.lead, root_two)
    world.join(family.carol, root_two)
    world.remove(family.lead, root_two, family.carol)
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{root_two}/visible-to/revoke", {"username": "carol"}
    )
    before = _child_views(world, family, family.carol)
    assert before[3] == 403  # trusted in the old child, revoked in the revived root
    assert world.ok(family.carol, "GET", f"/v1/rooms/{family.child}/revive")["revivable"] is False
    # An account listed only after the child closed was never on the child's list.
    erin = world.member(world.account("erin"), "Erin")
    _grant(world, family.lead.account, root_two, erin)

    revived = _revive_room(world, family.child, family.bob)

    child_two = revived["successor_room_id"]
    # The child's own parent has closed, so the successor is a root room of its own.
    assert revived["parent_room_id"] is None
    assert _listed(world, child_two) == {"alice", "bobby", "dave"}
    assert _stored(world, "room_visible_to_fences", child_two) == {"carol"}
    assert _stored(world, "room_trusted_pool", child_two) == {"bobby"}
    assert _invited(world, child_two) == {family.dave.member_id}
    _assert_absent(world, family.carol, child_two)
    # Carol can still read the old child. It tells her nothing of a successor.
    assert _child_views(world, family, family.carol) == before
    assert child_two in str(_child_views(world, family, family.dave))
    # Listed again in the revived root, she is still not listed in the child's successor.
    _grant(world, family.lead.account, root_two, family.carol)
    attempt = world.post(
        family.carol.account, f"/v1/account/rooms/{family.child}/revive",
        {"member_id": family.carol.member_id},
    )
    assert _error(attempt) == (403, "forbidden", None)
    _assert_absent(world, family.carol, child_two)
    assert unlisted_trusted_accounts(world) == []


def test_a_child_revived_after_two_revivals_of_its_root_follows_the_newest_root(world: World) -> None:
    family = _both_closed(world)
    # Today a revived root cannot close before the child's 24 hours are over. The rule must
    # not depend on that, so the test keeps the closed family for two days longer.
    root_two = _revive_room(world, family.root, family.lead)["successor_room_id"]
    world.ack(family.lead, root_two)
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute(
            "UPDATE rooms SET production_expires_us = production_expires_us + 172800000000 "
            "WHERE room_id IN (?, ?)",
            (family.child, family.root),
        )
    _close(world, root_two, family.lead)
    root_three = _revive_room(world, root_two, family.lead)["successor_room_id"]
    world.ack(family.lead, root_three)
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{root_three}/visible-to/revoke", {"username": "dave"}
    )
    world.join(family.carol, root_three)
    world.remove(family.lead, root_three, family.carol)

    child_two = _revive_room(world, family.child, family.bob)["successor_room_id"]

    assert _listed(world, child_two) == {"alice", "bobby", "carol"}
    assert _stored(world, "room_visible_to_fences", child_two) == {"carol"}
    assert _stored(world, "room_trusted_pool", child_two) == {"bobby"}
    assert _invited(world, child_two) == set()


def test_a_fence_lifted_on_the_revived_root_does_not_come_back_with_the_child(world: World) -> None:
    def remove_carol_from_the_root(family: Family) -> None:
        world.remove(family.lead, family.root, family.carol)

    family = _family(world, before_closure=remove_carol_from_the_root, lead_stays_for=10)
    world.clock.advance(hours=6)
    world.core.sweep_private_rooms()
    root_two = _revive_room(world, family.root, family.lead)["successor_room_id"]
    assert _stored(world, "room_visible_to_fences", root_two) == {"carol"}
    _grant(world, family.lead.account, root_two, family.carol)  # a trusted human lifts it

    child_two = _revive_room(world, family.child, family.bob)["successor_room_id"]

    assert _stored(world, "room_visible_to_fences", child_two) == set()
    assert family.carol.member_id in _invited(world, child_two)
    world.join(family.carol, child_two)


def test_an_ordinary_private_room_is_revived_as_before(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    carol = world.member(world.account("carol"), "Carol")
    room_id = world.ok(lead, "POST", "/v1/rooms", {"name": "Plain", "visibility": "private"})["room_id"]
    world.ack(lead, room_id)
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/invitations", {
        "member_id": carol.member_id, "client_request_id": str(uuid4()),
    })
    world.join(carol, room_id)
    _trust(world, lead, room_id, carol)
    _task(world, lead, room_id, "for carol", carol)
    world.remove(lead, room_id, carol)
    _close(world, room_id, lead)

    successor = _revive_room(world, room_id, lead)["successor_room_id"]

    assert _stored(world, "room_trusted_pool", successor) == {"alice", "carol"}
    assert _addressees(world, successor) == {"for carol": {carol.member_id}}


# --- A revoke ends the trust that closed rooms still record ---------------------------


def _frozen_pool(world: World, room_id: str) -> set[str]:
    return {
        row[0] for row in world.rows(
            "SELECT a.username FROM rooms AS r, json_each(r.frozen_trusted_pool) AS p "
            "JOIN accounts AS a ON a.owner_id = p.value WHERE r.room_id = ?", room_id,
        )
    }


def _snapshot(world: World, name: str) -> Path:
    target = world.root / name
    with closing(sqlite3.connect(world.db_path)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
    return target


def _restore(world: World, snapshot: Path) -> None:
    """Put ``snapshot`` in the Server's place, reconciled with the surviving ledger."""
    world.core.close()
    for suffix in ("", "-wal", "-shm"):
        world.db_path.with_name(world.db_path.name + suffix).unlink(missing_ok=True)
    shutil.copyfile(snapshot, world.db_path)
    ledger = world.root / "reconciliation.jsonl"
    core = Collaboration(world.db_path, {}, clock=world.clock)
    core.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    core.close()
    world.start()


def _assert_no_trust_comes_back(world: World, family: Family, member: Member) -> None:
    """The leader's agent lists ``member``'s account again; the closed child gives it nothing."""
    username = member.account.username
    assert username not in _frozen_pool(world, family.child)
    assert "bobby" in _frozen_pool(world, family.child)
    _grant(world, family.lead, family.root, member)
    assert username in _listed(world, family.root)
    refused = world.post(
        member.account, f"/v1/account/rooms/{family.child}/revive", {"member_id": member.member_id}
    )
    assert _error(refused) == (403, "forbidden", None)

    child_two = _revive(world, family, family.bob)["successor_room_id"]

    assert _stored(world, "room_trusted_pool", child_two) == {"bobby"}
    world.ack(family.bob, child_two)
    world.join(member, child_two)  # listed again, so it may take part ...
    seat = world.post(
        member.account, f"/v1/account/rooms/{child_two}/visible-to", {"username": "dave"}
    )
    assert _error(seat)[:2] == (403, "forbidden")  # ... without any authority
    # A trusted human trusts the account anew, and that works.
    _trust(world, family.bob, child_two, member)
    assert _stored(world, "room_trusted_pool", child_two) == {"bobby", username}


@pytest.mark.parametrize(
    "then",
    ["", "restart", "before listing", "before trust", "before closure", "before revoke", "after revoke"],
)
def test_an_agent_grant_gives_a_revoked_account_no_trust_back(world: World, then: str) -> None:
    """Live, after a restart, and after a restore from a snapshot of every earlier moment."""
    erin = world.member(world.account("erin"), "Erin")
    snapshots: dict[str, Path] = {}

    def trust_erin(family: Family) -> None:
        snapshots["before listing"] = _snapshot(world, "1.db")
        _grant(world, family.lead, family.root, erin)
        snapshots["before trust"] = _snapshot(world, "2.db")
        _trust(world, family.bob, family.child, erin)
        snapshots["before closure"] = _snapshot(world, "3.db")

    family = _family(world, before_closure=trust_erin)
    snapshots["before revoke"] = _snapshot(world, "4.db")
    assert _frozen_pool(world, family.child) == {"bobby", "erin"}
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to/revoke",
        {"username": "erin"},
    )
    snapshots["after revoke"] = _snapshot(world, "5.db")
    if then == "restart":
        world.start()
    elif then:
        _restore(world, snapshots[then])

    _assert_no_trust_comes_back(world, family, erin)


def test_a_repeated_revoke_and_restore_change_no_frozen_pool(world: World) -> None:
    family = _family(world, before_closure=lambda f: _trust(world, f.bob, f.child, f.carol, f.dave))
    _revoke(world, family, family.carol)
    assert _frozen_pool(world, family.child) == {"bobby", "dave"}
    before = world.rows("SELECT * FROM rooms ORDER BY room_id")
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to/revoke",
        {"username": "carol"},
    )
    assert world.rows("SELECT * FROM rooms ORDER BY room_id") == before
    for name in ("once.db", "twice.db"):
        _restore(world, _snapshot(world, name))
        assert _frozen_pool(world, family.child) == {"bobby", "dave"}


def test_a_revoke_in_a_revived_root_ends_the_trust_in_the_old_roots_child(world: World) -> None:
    family = _both_closed(world)
    root_two = _revive_room(world, family.root, family.lead)["successor_room_id"]
    world.ack(family.lead, root_two)
    assert "carol" in _frozen_pool(world, family.child)
    snapshot = _snapshot(world, "revived.db")
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{root_two}/visible-to/revoke", {"username": "carol"}
    )
    live = _frozen_pool(world, family.child)
    _restore(world, snapshot)
    assert live == _frozen_pool(world, family.child) == {"bobby"}
    _grant(world, family.lead, root_two, family.carol)  # by the leader agent
    refused = world.post(
        family.carol.account, f"/v1/account/rooms/{family.child}/revive",
        {"member_id": family.carol.member_id},
    )
    assert _error(refused) == (403, "forbidden", None)
    child_two = _revive_room(world, family.child, family.bob)["successor_room_id"]
    assert _stored(world, "room_trusted_pool", child_two) == {"bobby"}


def test_a_revoke_reaches_no_other_familys_closed_child(world: World) -> None:
    family = _family(world, before_closure=lambda f: _trust(world, f.bob, f.child, f.carol))
    other = world.hidden_room(family.lead, name="Other plan", visible_to=["carol"])
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{other}/visible-to/revoke", {"username": "carol"}
    )
    assert _frozen_pool(world, family.child) == {"bobby", "carol"}


def test_a_forced_removal_keeps_trust_that_only_a_human_can_free(world: World) -> None:
    """The fence, not the frozen pool, holds the account out, and no agent lifts it."""
    family = _family(world, before_closure=lambda f: _trust(world, f.bob, f.child, f.carol))
    world.remove(family.lead, family.root, family.carol)
    _grant(world, family.lead, family.root, family.carol)
    assert _frozen_pool(world, family.child) == {"bobby", "carol"}
    assert _stored(world, "room_visible_to_fences", family.root) == {"carol"}
    snapshot = _snapshot(world, "fenced.db")
    child_two = _revive(world, family, family.bob)["successor_room_id"]
    assert _stored(world, "room_trusted_pool", child_two) == {"bobby"}

    _restore(world, snapshot)
    _grant(world, family.lead.account, family.root, family.carol)  # a trusted human lifts it
    child_two = _revive(world, family, family.bob)["successor_room_id"]
    assert _stored(world, "room_trusted_pool", child_two) == {"bobby", "carol"}


def test_a_revoke_leaves_a_child_alone_whose_purge_has_begun(world: World, monkeypatch) -> None:
    family = _family(world, before_closure=lambda f: _trust(world, f.bob, f.child, f.carol))
    world.ok(family.carol, "POST", f"/v1/rooms/{family.root}/leave")
    ((deadline,),) = world.rows("SELECT production_expires_us FROM rooms WHERE room_id = ?", family.child)
    while world.clock.now.timestamp() * 1_000_000 <= deadline:
        world.clock.advance(minutes=30)
        world.core.record_leadership_heartbeat(family.lead.token)
    monkeypatch.setattr("teamup_core.collaboration._PURGE_BATCH_ROWS", 3)
    with world.core._transaction(write=True) as connection:
        assert not world.core._purge_private_room_batch(connection, family.child, world.clock.now)
    before = world.rows("SELECT * FROM rooms WHERE room_id = ?", family.child)
    assert world.rows("SELECT production_expires_us FROM rooms WHERE room_id = ?", family.child) == [(-deadline,)]

    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to/revoke", {"username": "carol"}
    )

    assert world.rows("SELECT * FROM rooms WHERE room_id = ?", family.child) == before
    while world.core.sweep_private_rooms():
        pass
    assert world.rows(
        "SELECT purged_at IS NOT NULL, frozen_trusted_pool, frozen_visible_to FROM rooms WHERE room_id = ?",
        family.child,
    ) == [(1, None, None)]


def test_the_room_log_says_that_a_revived_room_is_hidden(world: World) -> None:
    family = _family(world)
    child_two = _revive(world, family, family.bob)["successor_room_id"]
    ((detail,),) = world.rows(
        "SELECT detail FROM room_log WHERE room_id = ? AND kind = 'room_created'", child_two
    )
    assert json.loads(detail) == {
        "revived_from_room_id": family.child, "parent_room_id": family.root, "visible_to_enabled": True,
    }


def test_an_account_revoked_in_the_revived_root_is_refused_by_the_list_alone(world: World) -> None:
    """Two checks refuse it. This one must hold even if the frozen pool still named the account."""
    family = _both_closed(world)
    root_two = _revive_room(world, family.root, family.lead)["successor_room_id"]
    world.ack(family.lead, root_two)
    ((frozen,),) = world.rows("SELECT frozen_trusted_pool FROM rooms WHERE room_id = ?", family.child)
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{root_two}/visible-to/revoke", {"username": "carol"}
    )
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute("UPDATE rooms SET frozen_trusted_pool = ? WHERE room_id = ?", (frozen, family.child))
    assert "carol" in _frozen_pool(world, family.child)
    refused = world.post(
        family.carol.account, f"/v1/account/rooms/{family.child}/revive",
        {"member_id": family.carol.member_id},
    )
    assert _error(refused) == (403, "forbidden", None)
    assert world.ok(family.carol, "GET", f"/v1/rooms/{family.child}/revive")["revivable"] is False


# --- A removed account that is still trusted in the closed child --------------------------


def _trust_carol_in_the_child(world: World):
    return lambda family: _trust(world, family.bob, family.child, family.carol)


def _readmit(world: World, family: Family, member: Member) -> None:
    """The leader's agent lets one member of a removed account back in by name."""
    invitation = world.ok(family.lead, "POST", f"/v1/rooms/{family.root}/invitations", {
        "member_id": member.member_id, "client_request_id": str(uuid4()),
    })
    world.ok(
        member, "POST", f"/v1/rooms/{family.root}/join", {"invitation_id": invitation["invitation_id"]}
    )


def _assert_the_root_is_rid_of_carol(world: World, family: Family, inside: Member) -> None:
    """Nothing about the revived room keeps alice from removing, revoking and closing."""
    world.remove(family.lead, family.root, inside)
    world.ok(
        family.lead.account, "POST", f"/v1/account/rooms/{family.root}/visible-to/revoke", {"username": "carol"}
    )
    _assert_absent(world, inside, family.root)
    world.ok(family.lead, "POST", f"/v1/rooms/{family.root}/archive")


@pytest.mark.parametrize("way_in", ["named invitation", "another member stayed"])
def test_a_removed_account_revives_a_child_only_as_a_room_of_its_own(world: World, way_in: str) -> None:
    extra: list[Member] = []

    def set_up(family: Family) -> None:
        _trust(world, family.bob, family.child, family.carol)
        if way_in == "another member stayed":
            extra.append(world.member(family.carol.account, "Carol Two"))
            world.join(extra[0], family.root)

    family = _family(world, before_closure=set_up)
    world.remove(family.lead, family.root, family.carol)
    if way_in == "named invitation":
        _readmit(world, family, family.carol)
    reviver = extra[0] if extra else family.carol
    about_root = (
        "SELECT * FROM room_log WHERE room_id = ?", "SELECT * FROM messages WHERE room_id = ?",
        "SELECT * FROM room_control_notices WHERE room_id = ?", "SELECT * FROM child_rooms WHERE parent_room_id = ?",
        "SELECT * FROM room_activity WHERE room_id = ?",
    )
    before = [world.rows(sql, family.root) for sql in about_root]
    outsider = world.member(world.account("erin"), "Erin")
    seen = _seen(world, outsider)

    revived = _revive_room(world, family.child, reviver)

    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] is None
    assert _listed(world, successor) == {"alice", "bobby", "carol", "dave"}
    assert _stored(world, "room_visible_to_fences", successor) == {"carol"}
    assert _stored(world, "room_trusted_pool", successor) == {"bobby", "carol"}
    # The room carol was removed from is told nothing, and an account outside sees nothing.
    assert [world.rows(sql, family.root) for sql in about_root] == before
    children = world.ok(family.lead, "GET", f"/v1/rooms/{family.root}/children")["rooms"]
    assert successor not in {child["room_id"] for child in children}
    assert _seen(world, outsider) == seen
    _assert_absent(world, outsider, successor)
    # A repeated request gives the same placement, and no reason.
    again = _revive_room(world, family.child, reviver)
    assert again == {**revived, "invited_member_ids": [], "already_revived": True}
    # Who may see the successor is told of it as after any revival.
    assert world.ok(family.bob, "GET", f"/v1/rooms/{family.child}/revive")["revived_into_room_id"] == successor

    _assert_the_root_is_rid_of_carol(world, family, reviver)
    # Her own room goes on, and later decisions in the old family do not reach it.
    assert _listed(world, successor) == {"alice", "bobby", "carol", "dave"}
    assert unlisted_trusted_accounts(world) == []


def test_a_lifted_fence_restores_the_normal_placement(world: World) -> None:
    second: list[str] = []

    def another_child(family: Family) -> None:
        _trust(world, family.bob, family.child, family.carol)
        second.append(world.ok(
            family.bob, "POST", f"/v1/rooms/{family.root}/children",
            {"name": "Second child", "client_request_id": str(uuid4())},
        )["room_id"])
        world.ack(family.bob, second[0])
        world.join(family.carol, second[0])
        _trust(world, family.bob, second[0], family.carol)

    family = _family(world, before_closure=another_child)
    world.remove(family.lead, family.root, family.carol)
    _readmit(world, family, family.carol)
    assert _revive_room(world, family.child, family.carol)["parent_room_id"] is None

    _grant(world, family.lead, family.root, family.carol)  # an agent lifts nothing
    assert _stored(world, "room_visible_to_fences", family.root) == {"carol"}
    _grant(world, family.lead.account, family.root, family.carol)
    assert _stored(world, "room_visible_to_fences", family.root) == set()

    assert _revive_room(world, second[0], family.carol)["parent_room_id"] == family.root


def test_a_fence_on_the_parent_also_counts_when_the_child_is_revived_again(world: World) -> None:
    family = _family(world, before_closure=_trust_carol_in_the_child(world))
    world.remove(family.lead, family.root, family.carol)
    # Somebody else revives the child first: it stays under the parent, without carol's trust.
    revived = _revive_room(world, family.child, family.bob)
    first = revived["successor_room_id"]
    assert revived["parent_room_id"] == family.root
    assert _stored(world, "room_trusted_pool", first) == {"bobby"}
    world.ack(family.bob, first)
    _trust(world, family.bob, first, family.carol)  # a trusted human trusts her anew
    _readmit(world, family, family.carol)
    _close(world, first, family.bob, family.lead)

    revived = _revive_room(world, first, family.carol)

    assert revived["parent_room_id"] is None
    assert _stored(world, "room_visible_to_fences", revived["successor_room_id"]) == {"carol"}
    _assert_the_root_is_rid_of_carol(world, family, family.carol)


# --- The removal races what the account does with the member that is still inside ---------


class _TwoServers:
    """Two Collaborations on one database, so that only its write lock orders their work.

    ``run`` holds the first operation inside its transaction until the second one is
    asking for its own, and then lets both finish.
    """

    def __init__(self, world: World) -> None:
        self.cores = [
            Collaboration(
                world.db_path, {}, clock=world.clock,
                reconciliation_ledger_path=world.root / "reconciliation.jsonl",
            )
            for _ in range(2)
        ]

    def close(self) -> None:
        for core in self.cores:
            core.close()

    def run(self, first, second) -> tuple:
        inside, waiting = threading.Event(), threading.Event()
        holder, follower = self.cores
        hold, follow = holder._transaction, follower._transaction

        @contextmanager
        def held(*, write: bool = False):
            with hold(write=write) as connection:
                yield connection
                if write:  # everything is decided and written, and nothing is committed
                    inside.set()
                    assert waiting.wait(20), "the second operation never asked for its turn"

        @contextmanager
        def followed(*, write: bool = False):
            if write:
                waiting.set()
            with follow(write=write) as connection:
                yield connection

        holder._transaction, follower._transaction = held, followed

        def outcome(operation, core):
            try:
                return operation(core)
            except CollaborationError as error:
                return error.code

        with ThreadPoolExecutor(2) as pool:
            one = pool.submit(outcome, first, holder)
            assert inside.wait(20), "the first operation never got to its end"
            two = pool.submit(outcome, second, follower)
            return one.result(30), two.result(30)


@pytest.mark.parametrize("removal_first", [True, False], ids=["removal first", "removal second"])
@pytest.mark.parametrize("act", ["create", "revive"])
def test_a_removal_races_a_child_room_of_the_same_account(world: World, act: str, removal_first: bool) -> None:
    """Commit order decides: after the removal, no new child of that account is in the family."""
    extra: list[Member] = []

    def set_up(family: Family) -> None:
        _trust(world, family.bob, family.child, family.carol)
        extra.append(world.member(family.carol.account, "Carol Two"))
        world.join(extra[0], family.root)

    family = _family(world, before_closure=set_up)
    ((membership,),) = world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        family.root, family.carol.member_id,
    )

    def remove(core: Collaboration):
        return core.remove_room_member(family.lead.token, family.root, family.carol.member_id, membership)

    def child(core: Collaboration):
        if act == "create":
            return core.create_linked_room(
                extra[0].token, family.root, "Carol's own", None, None, "retained", str(uuid4())
            )
        return core.revive_private_room(family.carol.account.session, family.child, extra[0].member_id)

    with closing(_TwoServers(world)) as servers:
        results = servers.run(*((remove, child) if removal_first else (child, remove)))
    removed, made = results if removal_first else results[::-1]

    assert isinstance(removed, dict), removed
    assert _stored(world, "room_visible_to_fences", family.root) == {"carol"}
    if act == "revive":
        # Before the removal the child stays a child; after it, a room of its own.
        assert made["parent_room_id"] == (None if removal_first else family.root)
    else:
        assert made == "forbidden" if removal_first else made["parent_room_id"] == family.root
    live = world.rows(
        "SELECT COUNT(*) FROM child_rooms JOIN rooms USING (room_id) "
        "WHERE parent_room_id = ? AND archived_at IS NULL", family.root,
    )
    assert live == [(0 if removal_first else 1,)]
    assert unlisted_trusted_accounts(world) == []
