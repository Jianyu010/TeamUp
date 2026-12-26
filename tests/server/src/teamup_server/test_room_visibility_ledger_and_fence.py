"""Hidden rooms: the ledger requirement and the family rules of the rejoin fence.

Contract: docs/modules/room-visibility.md (A Server without the ledger; Removal and the
rejoin fence). Everything goes through the public HTTP API.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from tests.server.src.teamup_server.visibility_world import (
    Account,
    Member,
    World,
    table_digests,
)

LEDGER_REQUIRED = (409, "conflict", "reconciliation_ledger_required")


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _cast(world: World) -> tuple[Member, Member, Member, Member]:
    alice, bobby, carol = world.account("alice"), world.account("bobby"), world.account("carol")
    return (
        world.member(alice, "Lead"), world.member(bobby, "Bob"),
        world.member(bobby, "Bob Two"), world.member(carol, "Carol"),
    )


def _error(response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    return response.status_code, error["code"], error.get("reason")


def _grant(world: World, who: Member | Account, room_id: str, username: str):
    prefix = "/v1/account/rooms" if isinstance(who, Account) else "/v1/rooms"
    return world.post(who, f"{prefix}/{room_id}/visible-to", {"username": username})


def _revoke(world: World, who: Account, room_id: str, username: str):
    return world.post(who, f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": username})


def _child(world: World, creator: Member, room_id: str, **extra):
    return world.post(
        creator, f"/v1/rooms/{room_id}/children",
        {"name": "Side room", "client_request_id": str(uuid4()), **extra},
    )


def _invite(world: World, inviter: Member, room_id: str, invitee: Member):
    return world.post(
        inviter, f"/v1/rooms/{room_id}/invitations",
        {"member_id": invitee.member_id, "client_request_id": str(uuid4())},
    )


def _trust(world: World, lead: Member, room_id: str, account: Account) -> None:
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/trusted-pool",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [account.owner_id]},
    )


def _fences(world: World) -> set[tuple[str, str]]:
    return set(world.rows("SELECT room_id, owner_id FROM room_visible_to_fences"))


# --- A Server without the reconciliation ledger -------------------------------------------


def test_a_server_without_the_ledger_does_not_offer_hidden_rooms(tmp_path: Path) -> None:
    world = World(tmp_path, ledger=False)
    lead, bob, _, _ = _cast(world)

    assert "room_visibility" not in world.ok(lead, "GET", "/v1/sync/capabilities")
    assert "room_visibility" not in world.ok(lead.account, "GET", "/v1/auth/capabilities")

    # The answer an older Server gives for the unknown field, and nothing is created.
    for body in ({"name": "Plan", "visible_to": []}, {"name": "Plan", "visible_to": ["bobby"]}):
        assert _error(world.post(lead, "/v1/rooms", body)) == (422, "invalid_request", None)
    assert world.rows("SELECT COUNT(*) FROM rooms") == [(0,)]

    # Ordinary and private rooms are exactly as before.
    public = world.ok(lead, "POST", "/v1/rooms", {"name": "Open"})
    private = world.ok(lead, "POST", "/v1/rooms", {"name": "Closed", "visibility": "private"})
    assert "visible_to_enabled" not in public and "visible_to_enabled" not in private
    world.ack(lead, public["room_id"])
    world.join(bob, public["room_id"])
    assert _error(_child(world, lead, public["room_id"], visible_to=[])) == (422, "invalid_request", None)


def test_a_server_with_the_ledger_offers_hidden_rooms(world: World) -> None:
    lead, _, _, _ = _cast(world)
    assert world.ok(lead, "GET", "/v1/sync/capabilities")["room_visibility"] is True
    assert world.ok(lead.account, "GET", "/v1/auth/capabilities")["room_visibility"] is True


def test_hidden_rooms_stay_hidden_and_closed_to_change_when_the_ledger_is_missing(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/messages",
             {"client_message_id": str(uuid4()), "text": "the plan"})

    world.ledger = False
    world.start()  # the same database, started without its ledger
    stored = world.rows("SELECT room_id, owner_id FROM room_visible_to ORDER BY 2")

    # Nothing fails open: the room is as hidden as before, and its members still read it.
    assert "room_visibility" not in world.ok(lead, "GET", "/v1/sync/capabilities")
    assert _error(world.post(carol, f"/v1/rooms/{room_id}/join")) == (404, "not_found", None)
    assert world.get(carol, f"/v1/rooms/{room_id}").status_code == 404
    assert room_id not in world.directory_ids(carol)
    assert world.ok(bob, "GET", f"/v1/rooms/{room_id}")["visible_to_enabled"] is True
    assert world.ok(bob, "GET", f"/v1/rooms/{room_id}/visible-to")["visible_to"] == ["alice", "bobby"]
    world.join(bob_two, room_id)  # a listed account still joins

    # Every change that the ledger would have to record is refused, and says why.
    assert _error(world.post(lead, "/v1/rooms", {"name": "Next", "visible_to": []})) == (
        422, "invalid_request", None
    )
    assert _error(_child(world, lead, room_id)) == LEDGER_REQUIRED
    assert _error(_grant(world, lead, room_id, "carol")) == LEDGER_REQUIRED
    assert _error(_grant(world, lead.account, room_id, "carol")) == LEDGER_REQUIRED
    assert _error(_grant(world, lead, room_id, "bobby")) == LEDGER_REQUIRED
    assert _error(_revoke(world, lead.account, room_id, "carol")) == LEDGER_REQUIRED
    ((membership_id,),) = world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        room_id, bob.member_id,
    )
    removal = world.post(
        lead, f"/v1/rooms/{room_id}/members/{bob.member_id}/remove", {"membership_id": membership_id}
    )
    assert _error(removal) == LEDGER_REQUIRED
    assert world.rows(
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?", room_id, bob.member_id
    ) == [(1,)]
    # Trusting an account would list it, so that is refused too, by either route.
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    assert _error(world.post(
        lead.account, f"/v1/account/rooms/{room_id}/trusted-pool",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [carol.account.owner_id]},
    )) == LEDGER_REQUIRED
    proposal = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/trusted-pool/proposals",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [carol.account.owner_id]},
    )  # a proposal lists nobody; confirming it would
    assert _error(world.post(
        lead.account,
        f"/v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal['proposal_id']}/confirm",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [carol.account.owner_id]},
    )) == LEDGER_REQUIRED
    assert world.rows("SELECT COUNT(*) FROM room_trusted_pool WHERE room_id = ?", room_id) == [(1,)]
    # A room that is not hidden is unaffected.
    plain = world.ok(lead, "POST", "/v1/rooms", {"name": "Plain", "visibility": "private"})["room_id"]
    world.ack(lead, plain)
    _trust(world, lead, plain, carol.account)
    assert world.rows("SELECT room_id, owner_id FROM room_visible_to ORDER BY 2") == stored
    assert _fences(world) == set()

    # With the ledger back, the same requests go through.
    world.ledger = True
    world.start()
    assert _grant(world, lead, room_id, "carol").status_code == 200
    world.remove(lead, room_id, bob)


# --- The fence and the room family --------------------------------------------------------


def test_a_repeated_creation_says_whether_it_took_effect_when_the_ledger_is_missing(world: World) -> None:
    """A Client whose first answer was lost finds out with the same operation ID."""
    lead, _, _, _ = _cast(world)
    committed, never = str(uuid4()), str(uuid4())
    request = {"name": "Plan", "visible_to": ["bobby"]}
    first = world.command(lead, committed, "create_room", request)
    assert first.status_code == 200, first.text
    world.ledger = False
    world.start()

    again = world.command(lead, committed, "create_room", request)
    assert (again.status_code, again.content) == (200, first.content)
    assert _error(world.command(lead, never, "create_room", request)) == (422, "invalid_request", None)
    assert world.rows("SELECT COUNT(*) FROM rooms") == [(1,)]


def test_a_fence_on_the_root_room_covers_its_children(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    child_id = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, child_id)
    world.join(bob, room_id)
    world.join(bob, child_id)
    assert _invite(world, lead, child_id, bob_two).status_code == 200  # pending in the child

    world.remove(lead, room_id, bob)

    # One fence, on the root, and it also holds at the child's door.
    assert _fences(world) == {(room_id, bob.account.owner_id)}
    for target in (room_id, child_id):
        assert _error(world.post(bob_two, f"/v1/rooms/{target}/join")) == (403, "forbidden", None)
    # The invitation that was pending in the child went with it, in the same transaction.
    assert world.ok(bob_two, "GET", "/v1/invitations")["invitations"] == []
    assert world.rows(
        "SELECT status FROM room_invitations WHERE room_id = ? AND invitee_member_id = ?",
        child_id, bob_two.member_id,
    ) == [("revoked",)]
    # The removed member keeps the child membership it already had, as in any room.
    assert world.rows(
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?", child_id, bob.member_id
    ) == [(1,)]
    # A child made afterwards is covered too, and other accounts are not affected.
    second = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, second)
    assert _error(world.post(bob_two, f"/v1/rooms/{second}/join")) == (403, "forbidden", None)
    world.join(carol, second)

    # An invitation issued after the fence admits its invitee to that room only.
    assert _invite(world, lead, child_id, bob_two).status_code == 200
    world.join(bob_two, child_id)
    assert _error(world.post(bob_two, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)

    # A grant by a trusted human on the root lifts the fence everywhere.
    assert _grant(world, lead.account, room_id, "bobby").status_code == 200
    assert _fences(world) == set()
    world.join(bob_two, room_id)
    world.join(bob_two, second)


def test_a_fence_set_in_a_child_covers_that_child_only_and_a_root_grant_lifts_it(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    first = _child(world, lead, room_id).json()["room_id"]
    second = _child(world, lead, room_id).json()["room_id"]
    for child in (first, second):
        world.ack(lead, child)
    world.join(bob, room_id)
    world.join(bob, first)

    world.remove(lead, first, bob)

    assert _fences(world) == {(first, bob.account.owner_id)}
    assert _error(world.post(bob_two, f"/v1/rooms/{first}/join")) == (403, "forbidden", None)
    world.join(bob_two, second)
    world.join(bob_two, room_id)
    assert _grant(world, lead.account, room_id, "bobby").status_code == 200
    assert _fences(world) == set()
    world.join(bob, first)


def test_a_fence_does_not_bind_a_trusted_account_and_is_not_lifted_by_its_own_human(
    world: World,
) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    _trust(world, lead, room_id, bob.account)

    world.remove(lead, room_id, bob)

    # The fence is recorded, and a trusted account's members still walk in.
    assert _fences(world) == {(room_id, bob.account.owner_id)}
    world.join(bob_two, room_id)
    # The account's own human cannot lift it; another trusted human can.
    assert _grant(world, bob.account, room_id, "bobby").status_code == 200
    assert _fences(world) == {(room_id, bob.account.owner_id)}
    assert _grant(world, lead.account, room_id, "bobby").status_code == 200
    assert _fences(world) == set()


def test_a_revoke_keeps_the_fence_so_an_agent_grant_cannot_let_a_removed_account_back(
    world: World,
) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    child_id = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, child_id)
    world.join(bob, room_id)
    world.remove(lead, room_id, bob)
    fence = {(room_id, bob.account.owner_id)}
    assert _fences(world) == fence

    # A trusted human removes the account from the list. The fence stays.
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200
    assert _fences(world) == fence
    assert world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")["visible_to"] == ["alice"]

    # The leader agent lists the account again. That is a grant, not a lift.
    assert _grant(world, lead, room_id, "bobby").status_code == 200
    assert _fences(world) == fence
    listing = world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")
    assert {a["username"]: a["fenced"] for a in listing["accounts"]} == {"alice": False, "bobby": True}
    for member in (bob, bob_two):
        for target in (room_id, child_id):
            assert _error(world.post(member, f"/v1/rooms/{target}/join")) == (403, "forbidden", None)

    # A second revoke and agent grant change nothing either.
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200
    assert _grant(world, lead, room_id, "bobby").status_code == 200
    assert _fences(world) == fence
    assert _error(world.post(bob_two, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)

    # Only a trusted human's grant lifts it.
    assert _grant(world, lead.account, room_id, "bobby").status_code == 200
    assert _fences(world) == set()
    world.join(bob_two, room_id)


def test_an_invitation_past_a_fence_admits_one_member_and_leaves_the_rest_out(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.remove(lead, room_id, bob)
    fence = {(room_id, bob.account.owner_id)}
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200
    # While the account is not listed, not even an invitation gets past the revoke.
    assert _error(_invite(world, lead, room_id, bob)) == (409, "conflict", "account_not_visible")
    assert _grant(world, lead, room_id, "bobby").status_code == 200

    # The leader agent names the removed member: a deliberate readmission of that one member.
    assert _invite(world, lead, room_id, bob).status_code == 200
    world.join(bob, room_id)

    assert _fences(world) == fence
    bob_three = world.member(bob.account, "Bob Three")  # enrolled after the readmission
    for other in (bob_two, bob_three):
        assert _error(world.post(other, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)
    # The invitation was good once: having left, the member is held out like the others.
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/leave")
    assert _error(world.post(bob, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)
    assert _fences(world) == fence


def _readmitted(world: World) -> tuple[Member, Member, Member, str]:
    """bobby was removed from the hidden room, and an agent let one of his members back in."""
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    world.join(bob, room_id)
    world.remove(lead, room_id, bob)
    invitation = _invite(world, lead, room_id, bob).json()
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/join", {"invitation_id": invitation["invitation_id"]})
    world.ack(bob, room_id)
    return lead, bob, bob_two, room_id


def test_a_readmitted_member_of_a_removed_account_creates_no_child_room(world: World) -> None:
    lead, bob, _, room_id = _readmitted(world)
    before = table_digests(world.db_path)

    assert _error(_child(world, bob, room_id)) == (403, "forbidden", None)

    assert table_digests(world.db_path) == before
    # Nobody else is held: another account's member, and bobby in a room without the fence.
    carol = world.member(world.account("carol"), "Carol Two")
    world.join(carol, room_id)
    assert _child(world, carol, room_id).status_code == 200
    ordinary = world.ok(bob, "POST", "/v1/rooms", {"name": "Bob's", "visibility": "private"})["room_id"]
    world.ack(bob, ordinary)
    assert _child(world, bob, ordinary).status_code == 200
    # So the people of the room can be rid of him.
    world.remove(lead, room_id, bob)
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200


def test_a_member_that_stayed_when_another_was_removed_creates_no_child_room(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.join(bob_two, room_id)
    assert _child(world, bob_two, room_id).status_code == 200  # nothing against it yet
    world.remove(lead, room_id, bob)
    assert _error(_child(world, bob_two, room_id)) == (403, "forbidden", None)


@pytest.mark.parametrize("way", ["fence lifted", "trusted in the root"])
def test_a_removed_account_creates_a_child_room_again_once_people_let_it(world: World, way: str) -> None:
    lead, bob, _, room_id = _readmitted(world)
    assert _grant(world, lead, room_id, "bobby").status_code == 200  # an agent lifts nothing
    assert _error(_child(world, bob, room_id)) == (403, "forbidden", None)
    if way == "fence lifted":
        assert _grant(world, lead.account, room_id, "bobby").status_code == 200
    else:
        _trust(world, lead, room_id, bob.account)
        assert _fences(world) == {(room_id, bob.account.owner_id)}
    assert _child(world, bob, room_id).status_code == 200


def test_a_child_room_created_before_the_removal_is_still_the_answer_to_a_retry(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    request = {"name": "Side room", "client_request_id": str(uuid4())}
    path = f"/v1/rooms/{room_id}/children"
    created = world.ok(bob, "POST", path, request)
    world.remove(lead, room_id, bob)
    invitation = _invite(world, lead, room_id, bob).json()
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/join", {"invitation_id": invitation["invitation_id"]})

    again = world.ok(bob, "POST", path, request)

    assert again["room_id"] == created["room_id"]
    assert _error(_child(world, bob, room_id)) == (403, "forbidden", None)  # a new request is not a retry


def test_a_human_grant_of_a_revoked_fenced_account_lists_it_and_lifts_the_fence(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.remove(lead, room_id, bob)
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200
    assert _fences(world) == {(room_id, bob.account.owner_id)}

    granted = _grant(world, lead.account, room_id, "bobby")

    assert granted.status_code == 200
    assert {a["username"]: a["fenced"] for a in granted.json()["accounts"]} == {
        "alice": False, "bobby": False
    }
    assert _fences(world) == set()
    world.join(bob_two, room_id)
    # One log entry for the grant, and it says the fence went with it.
    details = [
        json.loads(detail) for (detail,) in world.rows(
            "SELECT detail FROM room_log WHERE room_id = ? AND kind = 'visible_to_granted' ORDER BY rowid",
            room_id,
        )
    ]
    assert [d.get("fence_lifted", False) for d in details if d["owner_id"] == bob.account.owner_id] == [True]
    # The log says that this first grant after the revoke lifted the fence.
    granted = [
        json.loads(detail) for (detail,) in world.rows(
            "SELECT detail FROM room_log WHERE room_id = ? AND kind = 'visible_to_granted' ORDER BY log_id",
            room_id,
        )
    ]
    assert granted[-1]["fence_lifted"] is True, granted


def test_only_an_account_that_may_lift_a_fence_is_shown_it(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    world.join(bob, room_id)
    world.join(carol, room_id)
    world.remove(lead, room_id, bob)

    trusted_view = world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")["accounts"]
    assert {a["username"]: a["fenced"] for a in trusted_view} == {
        "alice": False, "bobby": True, "carol": False
    }
    member_view = world.ok(carol, "GET", f"/v1/rooms/{room_id}/visible-to")
    assert member_view["visible_to"] == ["alice", "bobby", "carol"]
    assert all("fenced" not in account for account in member_view["accounts"])
    human_view = _grant(world, lead.account, room_id, "carol").json()["accounts"]
    assert all("fenced" in account for account in human_view)


def test_an_account_trusted_only_in_a_child_is_not_shown_a_fence_set_on_the_root(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    dave = world.member(world.account("dave"), "Dave")
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol", "dave"])
    for member in (bob, carol, dave):
        world.join(member, room_id)
    # Carol makes a child, so her account is trusted there and nowhere else.
    child_id = _child(world, carol, room_id).json()["room_id"]
    world.ack(carol, child_id)
    world.join(bob, child_id)
    world.join(dave, child_id)
    world.remove(lead, room_id, bob)      # a fence on the root: only alice may lift it
    world.remove(carol, child_id, dave)   # a fence on the child, set by carol's member

    def fenced(viewer: Member, target: str) -> dict[str, bool | None]:
        accounts = world.ok(viewer, "GET", f"/v1/rooms/{target}/visible-to")["accounts"]
        return {a["username"]: a.get("fenced") for a in accounts}

    # Carol, in the child: the child's fence, not the root's.
    assert fenced(carol, child_id) == {"alice": False, "bobby": False, "carol": False, "dave": True}
    # Carol, in the root, where her account is not trusted: no key at all.
    assert fenced(carol, room_id) == {"alice": None, "bobby": None, "carol": None, "dave": None}
    # Alice is trusted in the root only: the root's fence, in either room.
    assert fenced(lead, room_id) == {"alice": False, "bobby": True, "carol": False, "dave": False}
    # The stored fences are as set; only the display differs.
    assert _fences(world) == {(room_id, bob.account.owner_id), (child_id, dave.account.owner_id)}


def test_a_fence_is_written_to_the_ledger(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.remove(lead, room_id, bob)
    entries = [
        json.loads(line)
        for line in (world.root / "reconciliation.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    fenced = [entry for entry in entries if entry.get("kind") == "visible_to_fenced"]
    assert len(fenced) == 1
    assert {fenced[0]["payload"]["room_id"], fenced[0]["payload"]["owner_id"]} == {
        room_id, bob.account.owner_id
    }


# --- Notices and the archive export -------------------------------------------------------


def test_revoke_deletes_the_accounts_closed_room_notices_in_the_family(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    child_id = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, child_id)
    world.join(bob, child_id)
    world.join(carol, child_id)
    world.ok(lead, "POST", f"/v1/rooms/{child_id}/archive")
    assert [n["room_id"] for n in world.ok(bob, "GET", "/v1/room-notices")["notices"]
            if n["kind"] == "private_room_closed"] == [child_id]

    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200

    left = {row[0] for row in world.rows(
        "SELECT member_id FROM room_control_notices WHERE kind = 'private_room_closed'"
    )}
    assert carol.member_id in left and bob.member_id not in left
    assert world.ok(bob, "GET", "/v1/room-notices")["notices"] == []

