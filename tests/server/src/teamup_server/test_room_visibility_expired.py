"""Hidden rooms: nothing writes a list, a fence or a decision for a closed room.

Contract: docs/modules/room-visibility.md (Closure, purge and revival). A room is closed
from its archive on, expired from its deadline on, and purged by the maintenance sweep. No sweep runs
here until the test runs it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from tests.server.src.teamup_server.visibility_world import Member, World

TABLES = ("room_visible_to", "room_visible_to_fences", "room_visible_to_decisions")
STATES = ("closed", "expired", "purged")
KINDS = ("visible_to_revoked", "visible_to_fenced")


@dataclass
class Family:
    world: World
    lead: Member
    bob: Member
    carol: Member
    root: str
    child: str
    membership: str
    revision: int
    proposal: str

    def stored(self) -> dict[str, list[tuple]]:
        return {
            table: sorted(self.world.rows(
                f"SELECT * FROM {table} WHERE room_id IN (?, ?)", self.root, self.child
            ), key=repr)
            for table in TABLES
        }

    def ledger(self) -> list[str]:
        lines = (self.world.root / "reconciliation.jsonl").read_text(encoding="utf-8").splitlines()
        return [line for line in lines if any(f'"{kind}"' in line for kind in KINDS)]

    def pool(self, suffix: str = "") -> str:
        return f"/v1/account/rooms/{self.root}/trusted-pool{suffix}"

    def addition(self) -> dict:
        return {"policy_revision": self.revision, "add_owner_ids": [self.carol.account.owner_id]}


def _family(world: World, *, close: bool = True) -> Family:
    """A root and child, closed by default, with a list, two fences and their decisions; dave is revoked."""
    accounts = {name: world.account(name) for name in ("alice", "bobby", "carol", "dave")}
    lead = world.member(accounts["alice"], "Lead")
    bob, carol = world.member(accounts["bobby"], "Bob"), world.member(accounts["carol"], "Carol")
    fenced = world.member(accounts["bobby"], "Bob Two")
    root = world.hidden_room(lead, visible_to=["bobby", "carol", "dave"])
    child = world.ok(
        lead, "POST", f"/v1/rooms/{root}/children",
        {"name": "Side room", "client_request_id": str(uuid4())},
    )["room_id"]
    world.ack(lead, child)
    for member in (bob, fenced):
        for room_id in (root, child):
            world.join(member, room_id)
    for room_id in (root, child):
        world.remove(lead, room_id, fenced)
    world.ok(accounts["alice"], "POST", f"/v1/account/rooms/{root}/visible-to/revoke", {"username": "dave"})
    pool = world.ok(lead, "GET", f"/v1/rooms/{root}/trusted-pool")
    proposal = world.ok(lead, "POST", f"/v1/rooms/{root}/trusted-pool/proposals", {
        "policy_revision": pool["policy_revision"], "add_owner_ids": [carol.account.owner_id],
    })["proposal_id"]
    ((membership,),) = world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?", root, bob.member_id
    )
    for room_id in (child, root) if close else ():
        world.ok(lead, "POST", f"/v1/rooms/{room_id}/archive")
    family = Family(
        world, lead, bob, carol, root, child, membership, pool["policy_revision"], proposal
    )
    assert all(family.stored().values()) and len(family.ledger()) == 3
    return family


#: Every way in to a statement that writes one of the three tables or its ledger entry.
WRITERS: dict[str, Callable[[Family], object]] = {
    "grant by the leader": lambda f: f.world.post(
        f.lead, f"/v1/rooms/{f.root}/visible-to", {"username": "dave"}),
    "grant by a human, which lifts a fence": lambda f: f.world.post(
        f.lead.account, f"/v1/account/rooms/{f.root}/visible-to", {"username": "bobby"}),
    "revoke": lambda f: f.world.post(
        f.lead.account, f"/v1/account/rooms/{f.root}/visible-to/revoke", {"username": "carol"}),
    "forced removal": lambda f: f.world.post(
        f.lead, f"/v1/rooms/{f.root}/members/{f.bob.member_id}/remove", {"membership_id": f.membership}),
    "trusted pool, directly": lambda f: f.world.post(f.lead.account, f.pool(), f.addition()),
    "trusted pool, by proposal": lambda f: f.world.post(
        f.lead.account, f.pool(f"/proposals/{f.proposal}/confirm"), f.addition()),
    "invitation": lambda f: f.world.post(f.lead, f"/v1/rooms/{f.root}/invitations", {
        "member_id": f.carol.member_id, "client_request_id": str(uuid4())}),
    "join": lambda f: f.world.post(f.carol, f"/v1/rooms/{f.root}/join"),
    "new child": lambda f: f.world.post(f.lead, f"/v1/rooms/{f.root}/children", {
        "name": "Another", "client_request_id": str(uuid4())}),
    "revival": lambda f: f.world.post(
        f.lead.account, f"/v1/account/rooms/{f.root}/revive", {"member_id": f.lead.member_id}),
}


@pytest.mark.parametrize("name", [name for name in WRITERS if name != "revival"])
def test_the_same_request_is_accepted_while_the_room_is_open(tmp_path: Path, name: str) -> None:
    """So a refusal below is about the room, and not about a request that never worked."""
    response = WRITERS[name](_family(World(tmp_path), close=False))
    assert response.status_code == 200, response.text


def _bring_to(world: World, state: str) -> bool:
    """Leave the closed family in its last 24 hours, expired, or purged; return whether it is purged."""
    if state != "closed":
        world.clock.advance(hours=24, minutes=1)
    if state == "purged":
        world.core.sweep_private_rooms()
    return state == "purged"


@pytest.mark.parametrize("state", STATES)
def test_no_request_writes_visibility_for_a_closed_room(tmp_path: Path, state: str) -> None:
    world = World(tmp_path)
    family = _family(world)
    purged = _bring_to(world, state)
    closed = "SELECT archived_at IS NOT NULL, purged_at IS NOT NULL FROM rooms WHERE room_id IN (?, ?)"
    assert world.rows(closed, family.root, family.child) == [(1, int(purged))] * 2
    stored, ledger = family.stored(), family.ledger()
    rooms = world.rows("SELECT COUNT(*) FROM rooms")
    if purged:
        # Nothing of the family is left, and no trigger wrote anything back.
        assert stored == {table: [] for table in TABLES}

    for name, write in WRITERS.items():
        response = write(family)
        assert response.status_code in (403, 404, 409), (name, response.status_code, response.text)
        assert "ledger" not in response.text, name  # refused for the room, not for the ledger
        assert (family.stored(), family.ledger()) == (stored, ledger), name
    assert world.rows("SELECT COUNT(*) FROM rooms") == rooms


@pytest.mark.parametrize("state", STATES)
def test_a_member_or_account_that_ends_writes_no_visibility_for_a_closed_room(
    tmp_path: Path, state: str
) -> None:
    """Retirement and account removal reach every room of the member, closed ones too."""
    world = World(tmp_path)
    family = _family(world)
    _bring_to(world, state)
    stored, ledger = family.stored(), family.ledger()

    world.ok(family.bob.account, "POST", f"/v1/members/{family.bob.member_id}/retire")
    assert (family.stored(), family.ledger()) == (stored, ledger)

    # Deleting an account takes its own rows with it, and adds none.
    world.core.disable_account("bobby")
    gone = family.bob.account.owner_id
    assert family.stored() == {
        table: [row for row in rows if gone not in row] for table, rows in stored.items()
    }
    assert family.ledger() == ledger


def test_no_trigger_watches_the_visibility_tables(tmp_path: Path) -> None:
    """A trigger there could write rows for a room while the purge deletes them."""
    watched = {table for (table,) in World(tmp_path).rows("SELECT tbl_name FROM sqlite_master WHERE type = 'trigger'")}
    assert watched and not watched & set(TABLES)
