"""Hidden rooms: a room's `visible_to` list is bound to accounts (docs/modules/room-visibility.md)."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from tests.server.src.teamup_server.visibility_world import Account, Member, World


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _cast(world: World) -> tuple[Member, Member, Member, Member]:
    """Lead (alice), two members of bobby, and one member of carol."""
    alice, bobby, carol = world.account("alice"), world.account("bobby"), world.account("carol")
    return (
        world.member(alice, "Lead"),
        world.member(bobby, "Bob"),
        world.member(bobby, "Bob Two"),
        world.member(carol, "Carol"),
    )


def _visible(world: World, member: Member, room_id: str) -> list[str]:
    return world.ok(member, "GET", f"/v1/rooms/{room_id}/visible-to")["visible_to"]


def _grant(world: World, who: Member | Account, room_id: str, username: str):
    prefix = "/v1/account/rooms" if isinstance(who, Account) else "/v1/rooms"
    return world.post(who, f"{prefix}/{room_id}/visible-to", {"username": username})


def _revoke(world: World, who: Account, room_id: str, username: str):
    return world.post(who, f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": username})


def _error(response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    return response.status_code, error["code"], error.get("reason")


def _invite(world: World, inviter: Member, room_id: str, invitee: Member):
    return world.post(
        inviter, f"/v1/rooms/{room_id}/invitations",
        {"member_id": invitee.member_id, "client_request_id": str(uuid4())},
    )


# --- 1. The creator's account is visible from creation --------------------------------


def test_creator_account_is_listed_at_creation_and_the_room_is_private(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    created = world.ok(lead, "POST", "/v1/rooms", {"name": "Launch plan", "visible_to": []})

    assert created["visibility"] == "private"
    assert created["visible_to_enabled"] is True
    assert created["visible_to"] == ["alice"]
    listing = world.ok(lead, "GET", f"/v1/rooms/{created['room_id']}/visible-to")
    assert listing["visible_to"] == ["alice"]
    assert [(a["username"], a["source"], a["fenced"]) for a in listing["accounts"]] == [
        ("alice", "creator", False)
    ]
    assert listing["accounts"][0]["owner_id"] == lead.account.owner_id
    assert listing["can_grant"] is True
    # Nobody else can find or reach it.
    for outsider in (bob, carol):
        assert created["room_id"] not in world.directory_ids(outsider)
        assert world.post(outsider, f"/v1/rooms/{created['room_id']}/join").status_code == 404


def test_creation_names_more_accounts_and_never_needs_the_creator_named(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    created = world.ok(
        lead, "POST", "/v1/rooms", {"name": "Launch plan", "visible_to": ["carol", "alice"]}
    )
    assert created["visible_to"] == ["alice", "carol"]
    assert created["room_id"] in world.directory_ids(carol)
    assert created["room_id"] not in world.directory_ids(bob)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "Room", "visible_to": [], "visibility": "public"},
        {"name": "Room", "visible_to": ["nobody-here"]},
        {"name": "Room", "visible_to": ["bobby", "bobby"]},
        {"name": "Room", "visible_to": "bobby"},
        {"name": "Room", "visible_to": [7]},
        {"name": "Room", "visible_to": [f"user{n:03}" for n in range(51)]},
    ],
)
def test_a_bad_visible_to_creates_nothing(world: World, body: dict) -> None:
    lead, *_ = _cast(world)
    rooms_before = world.rows("SELECT COUNT(*) FROM rooms")
    response = world.post(lead, "/v1/rooms", body)
    assert response.status_code == 422, response.text
    assert world.rows("SELECT COUNT(*) FROM rooms") == rooms_before
    assert world.rows("SELECT COUNT(*) FROM room_visible_to") == [(0,)]


def test_a_null_visible_to_is_the_same_as_leaving_it_out(world: World) -> None:
    lead, *_ = _cast(world)
    for extra in ({}, {"visibility": "public"}):
        room = world.ok(lead, "POST", "/v1/rooms", {"name": "Room", "visible_to": None, **extra})
        assert "visible_to_enabled" not in room and room["visibility"] == "public"
    private = world.ok(lead, "POST", "/v1/rooms", {"name": "Room", "visible_to": None, "visibility": "private"})
    assert "visible_to_enabled" not in private and private["visibility"] == "private"
    world.ack(lead, private["room_id"])
    child = world.ok(lead, "POST", f"/v1/rooms/{private['room_id']}/children", {
        "name": "Side", "client_request_id": str(uuid4()), "visible_to": None,
    })
    assert "visible_to_enabled" not in child
    assert world.rows("SELECT COUNT(*) FROM rooms WHERE visible_to_enabled = 1") == [(0,)]
    # The durable command: a retry that spells the null out matches the original, both ways.
    for first, second in (({}, {"visible_to": None}), ({"visible_to": None}, {})):
        operation_id = str(uuid4())
        created = _command(world, lead, operation_id, {"name": "Plain", **first})
        assert created.status_code == 200 and "visible_to_enabled" not in created.text
        retried = _command(world, lead, operation_id, {"name": "Plain", **second})
        assert (retried.status_code, retried.json()) == (200, created.json())


def test_a_disabled_account_cannot_be_named(world: World) -> None:
    lead, *_ = _cast(world)
    world.core.disable_account("carol")
    assert world.post(lead, "/v1/rooms", {"name": "Room", "visible_to": ["carol"]}).status_code == 422


def test_hidden_rooms_follow_the_private_room_creation_gate(tmp_path: Path) -> None:
    world = World(tmp_path, allow_private=False)
    lead, *_ = _cast(world)
    refused = world.post(lead, "/v1/rooms", {"name": "Room", "visible_to": []})
    plain_private = world.post(lead, "/v1/rooms", {"name": "Room", "visibility": "private"})
    assert refused.status_code == plain_private.status_code != 200
    assert refused.json() == plain_private.json()


# --- 2 and 3. Visibility follows the account, not a member -----------------------------


def test_any_member_of_a_listed_account_joins_without_an_invitation(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])

    for member in (bob, bob_two):
        assert room_id in world.directory_ids(member)
        world.join(member, room_id)
    # A member enrolled after the grant is covered too: the grant names the account.
    late = world.member(bob.account, "Bob Three")
    assert room_id in world.directory_ids(late)
    world.join(late, room_id)

    assert world.post(carol, f"/v1/rooms/{room_id}/join").status_code == 404
    members = world.ok(lead, "GET", f"/v1/rooms/{room_id}/members")["members"]
    assert {m["member_id"] for m in members} == {
        lead.member_id, bob.member_id, bob_two.member_id, late.member_id
    }


def test_retiring_every_member_of_an_account_keeps_its_visibility(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)

    for member in (bob, bob_two):
        world.ok(member, "POST", "/v1/members/me/retire")
    assert world.rows(
        "SELECT COUNT(*) FROM members WHERE owner_id = ? AND retired = 0", bob.account.owner_id
    ) == [(0,)]

    assert _visible(world, lead, room_id) == ["alice", "bobby"]
    successor = world.member(bob.account, "Bob Reborn")
    assert room_id in world.directory_ids(successor)
    world.join(successor, room_id)
    assert world.get(successor, f"/v1/rooms/{room_id}").json()["visible_to"] == ["alice", "bobby"]


def test_leaving_keeps_visibility_and_the_way_back_in(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/leave")
    assert room_id in world.directory_ids(bob)
    world.join(bob, room_id)


# --- 4. Granting ----------------------------------------------------------------------


def test_trusted_leader_grants_at_any_time_and_the_grant_is_idempotent(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead)
    assert room_id not in world.directory_ids(carol)

    first = _grant(world, lead, room_id, "carol")
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert first.json()["visible_to"] == ["alice", "carol"]
    again = _grant(world, lead, room_id, "carol")
    assert again.json() == first.json()

    assert world.rows(
        "SELECT source FROM room_visible_to WHERE room_id = ? AND owner_id = ?",
        room_id, carol.account.owner_id,
    ) == [("grant",)]
    assert world.rows(
        "SELECT COUNT(*) FROM room_log WHERE room_id = ? AND kind = 'visible_to_granted'", room_id
    ) == [(1,)]
    lines = [
        m["text"] for m in world.ok(lead, "GET", f"/v1/rooms/{room_id}/messages")["messages"]
        if "carol" in m["text"]
    ]
    assert lines == [
        "TeamUp: members of account carol can now find and join this room (added by Lead)."
    ]
    assert room_id in world.directory_ids(carol)
    world.join(carol, room_id)
    assert room_id not in world.directory_ids(bob)


def test_a_trusted_human_grants_from_the_account_route(world: World) -> None:
    lead, _, _, carol = _cast(world)
    room_id = world.hidden_room(lead)
    granted = _grant(world, lead.account, room_id, "carol")
    assert granted.status_code == 200, granted.text
    assert granted.json()["visible_to"] == ["alice", "carol"]
    world.join(carol, room_id)


def test_members_without_the_authority_cannot_grant(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    dave = world.member(world.account("dave"), "Dave")
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    before = world.rows("SELECT owner_id FROM room_visible_to ORDER BY owner_id")

    # An ordinary member can read the list but not change it.
    assert _visible(world, bob, room_id) == ["alice", "bobby"]
    assert world.ok(bob, "GET", f"/v1/rooms/{room_id}/visible-to")["can_grant"] is False
    assert _error(_grant(world, bob, room_id, "carol")) == (403, "forbidden", None)
    # Its account is listed but not trusted, so the account routes refuse it as well.
    assert _error(_grant(world, bob.account, room_id, "carol")) == (403, "forbidden", None)
    assert _error(_revoke(world, bob.account, room_id, "carol")) == (403, "forbidden", None)
    # A listed account that has not joined has no member authority either.
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/leave")
    assert _error(_grant(world, bob, room_id, "carol")) == (404, "not_found", None)
    # A never-listed account learns nothing: the room does not exist for it.
    for caller in (carol, carol.account, dave):
        assert _error(_grant(world, caller, room_id, "dave")) == (404, "not_found", None)
    assert _error(_revoke(world, carol.account, room_id, "bobby")) == (404, "not_found", None)

    assert world.rows("SELECT owner_id FROM room_visible_to ORDER BY owner_id") == before


def test_granting_needs_a_real_enabled_account(world: World) -> None:
    lead, *_ = _cast(world)
    room_id = world.hidden_room(lead)
    world.account("erin")
    world.core.disable_account("erin")
    for username in ("nobody-here", "erin", "x"):
        assert _grant(world, lead, room_id, username).status_code == 422
        assert _grant(world, lead.account, room_id, username).status_code == 422
    assert _visible(world, lead, room_id) == ["alice"]


def test_grant_and_revoke_do_not_apply_to_ordinary_rooms(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    private = world.ok(lead, "POST", "/v1/rooms", {"name": "Private", "visibility": "private"})
    public = world.ok(lead, "POST", "/v1/rooms", {"name": "Public"})
    for room in (private, public):
        assert "visible_to_enabled" not in room and "visible_to" not in room
        room_id = room["room_id"]
        world.ack(lead, room_id)
        listing = world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")
        assert listing == {
            "room_id": room_id, "visible_to_enabled": False, "visible_to": [],
            "accounts": [], "can_grant": False,
        }
        assert _error(_grant(world, lead, room_id, "bobby")) == (409, "conflict", None)
        assert _error(_grant(world, lead.account, room_id, "bobby")) == (409, "conflict", None)
        assert _error(_revoke(world, lead.account, room_id, "bobby")) == (409, "conflict", None)
    assert world.rows("SELECT COUNT(*) FROM room_visible_to") == [(0,)]
    # And an ordinary private room is still listed for everyone, as before.
    assert private["room_id"] in world.directory_ids(bob)


def test_an_archived_hidden_room_takes_no_grant(world: World) -> None:
    lead, *_ = _cast(world)
    room_id = world.hidden_room(lead)
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/archive")
    assert _error(_grant(world, lead, room_id, "bobby")) == (409, "room_archived", None)
    assert _error(_grant(world, lead.account, room_id, "bobby")) == (409, "room_archived", None)
    assert _error(_revoke(world, lead.account, room_id, "bobby")) == (409, "room_archived", None)


# --- 5. Revoking ----------------------------------------------------------------------


def test_a_trusted_human_revokes_an_account_with_no_members_in_the_room(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    world.join(bob, room_id)
    assert _invite(world, lead, room_id, bob_two).status_code == 200

    # Refused while a member of the account is in the room.
    assert _error(_revoke(world, lead.account, room_id, "bobby")) == (409, "conflict", "has_members")
    assert _visible(world, lead, room_id) == ["alice", "bobby", "carol"]

    world.ok(bob, "POST", f"/v1/rooms/{room_id}/leave")
    revoked = _revoke(world, lead.account, room_id, "bobby")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["visible_to"] == ["alice", "carol"]
    assert _revoke(world, lead.account, room_id, "bobby").json() == revoked.json()

    for member in (bob, bob_two):
        assert room_id not in world.directory_ids(member)
        assert world.post(member, f"/v1/rooms/{room_id}/join").status_code == 404
        assert world.ok(member, "GET", "/v1/invitations")["invitations"] == []
    assert world.rows(
        "SELECT status FROM room_invitations WHERE room_id = ? AND invitee_member_id = ?",
        room_id, bob_two.member_id,
    ) == [("revoked",)]
    assert world.rows(
        "SELECT COUNT(*) FROM room_log WHERE room_id = ? AND kind = 'visible_to_revoked'", room_id
    ) == [(1,)]
    lines = [
        m["text"] for m in world.ok(lead, "GET", f"/v1/rooms/{room_id}/messages")["messages"]
        if "no longer" in m["text"]
    ]
    assert lines == [
        (
            "TeamUp: members of account bobby can no longer find or join this room "
            "(removed by account alice)."
        )
    ]
    # Others are untouched, and the account can be granted again later.
    assert room_id in world.directory_ids(carol)
    assert _grant(world, lead, room_id, "bobby").json()["visible_to"] == ["alice", "bobby", "carol"]
    world.join(bob, room_id)


def test_revoke_refuses_the_creator_and_trusted_accounts(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/trusted-pool",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [bob.account.owner_id]},
    )
    assert _error(_revoke(world, bob.account, room_id, "alice")) == (409, "conflict", "creator")
    assert _error(_revoke(world, lead.account, room_id, "bobby")) == (409, "conflict", "trusted")
    assert _revoke(world, lead.account, room_id, "nobody-here").status_code == 422
    assert _visible(world, lead, room_id) == ["alice", "bobby"]


def test_agents_cannot_revoke(world: World) -> None:
    lead, *_ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    # There is no member route for revoke, and a member token is not an account session.
    assert world.post(lead, f"/v1/rooms/{room_id}/visible-to/revoke", {"username": "bobby"}).status_code == 404
    as_member = _revoke(world, lead.token, room_id, "bobby")  # type: ignore[arg-type]
    assert as_member.status_code in (401, 403)
    assert _visible(world, lead, room_id) == ["alice", "bobby"]


# --- 6. Otherwise a normal room -------------------------------------------------------


def test_a_hidden_room_works_like_any_room_for_its_members(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)

    sent = world.ok(
        bob, "POST", f"/v1/rooms/{room_id}/messages",
        {"client_message_id": "m-1", "text": "hello", "mention_member_id": lead.member_id},
    )
    texts = [m["text"] for m in world.ok(lead, "GET", f"/v1/rooms/{room_id}/messages")["messages"]]
    assert "hello" in texts
    assert any(
        event["message"]["message_id"] == sent["message_id"]
        for event in world.ok(lead, "GET", "/v1/inbox")["events"]
    )
    task = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/tasks",
        {"client_task_id": str(uuid4()), "title": "Ship it", "description": "Do the thing."},
    )
    assert world.ok(bob, "GET", f"/v1/rooms/{room_id}/tasks/{task['task_id']}")["title"] == "Ship it"
    # Invitations still work between listed accounts and are consumed by joining.
    assert _invite(world, lead, room_id, bob_two).status_code == 200
    assert [i["room_id"] for i in world.ok(bob_two, "GET", "/v1/invitations")["invitations"]] == [room_id]
    world.join(bob_two, room_id)
    assert world.ok(bob_two, "GET", "/v1/invitations")["invitations"] == []
    # The room is in its members' own lists, marked hidden.
    mine = {room["room_id"]: room for room in world.ok(bob, "GET", "/v1/rooms")["rooms"]}
    assert mine[room_id]["visible_to_enabled"] is True
    world.remove(lead, room_id, bob)
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/archive")
    archived = world.ok(lead, "GET", "/v1/rooms/archive")["rooms"]
    assert [(r["room_id"], r["visible_to_enabled"]) for r in archived] == [(room_id, True)]


def test_inviting_a_member_of_an_unlisted_account_is_refused_and_writes_nothing(world: World) -> None:
    lead, _, _, carol = _cast(world)
    room_id = world.hidden_room(lead)
    before = (
        world.rows("SELECT COUNT(*) FROM room_invitations"),
        world.rows("SELECT COUNT(*) FROM messages"),
        world.rows("SELECT COUNT(*) FROM room_control_notices"),
        world.rows("SELECT COUNT(*) FROM inbox_events"),
    )
    assert _error(_invite(world, lead, room_id, carol)) == (409, "conflict", "account_not_visible")
    assert before == (
        world.rows("SELECT COUNT(*) FROM room_invitations"),
        world.rows("SELECT COUNT(*) FROM messages"),
        world.rows("SELECT COUNT(*) FROM room_control_notices"),
        world.rows("SELECT COUNT(*) FROM inbox_events"),
    )
    assert world.ok(carol, "GET", "/v1/invitations")["invitations"] == []
    assert world.ok(carol, "GET", "/v1/inbox")["events"] == []
    assert world.ok(carol, "GET", "/v1/room-notices")["notices"] == []
    # After a grant the same invitation goes through.
    _grant(world, lead, room_id, "carol")
    assert _invite(world, lead, room_id, carol).status_code == 200


# --- 7. Private everywhere ------------------------------------------------------------


def test_a_hidden_room_is_private_everywhere_and_cannot_be_opened_up(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])

    detail = world.ok(lead, "GET", f"/v1/rooms/{room_id}")
    assert (detail["visibility"], detail["visible_to_enabled"], detail["visible_to"]) == (
        "private", True, ["alice", "bobby"]
    )
    entry = next(r for r in world.ok(bob, "GET", "/v1/room-directory")["rooms"] if r["room_id"] == room_id)
    assert (entry["visibility"], entry["visible_to_enabled"]) == ("private", True)

    # No anonymous way in.
    share = world.post(lead, f"/v1/rooms/{room_id}/share-tokens", {"client_request_id": str(uuid4())})
    assert _error(share) == (409, "conflict", None)
    assert world.rows("SELECT COUNT(*) FROM room_shares") == [(0,)]
    # Never public, never un-hidden.
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    opened = world.post(
        lead.account, f"/v1/account/rooms/{room_id}/visibility",
        {"policy_revision": pool["policy_revision"], "visibility": "public"},
    )
    assert _error(opened) == (409, "conflict", None)
    assert world.ok(lead, "GET", f"/v1/rooms/{room_id}")["visibility"] == "private"
    assert room_id not in world.directory_ids(carol)


def test_trusting_an_account_lists_it(world: World) -> None:
    lead, _, _, carol = _cast(world)
    room_id = world.hidden_room(lead)
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/trusted-pool",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [carol.account.owner_id]},
    )
    accounts = world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")["accounts"]
    assert [(a["username"], a["source"]) for a in accounts] == [
        ("alice", "creator"), ("carol", "trusted_pool")
    ]
    # The listing is on the record like any other grant.
    logged = [json.loads(detail) for (detail,) in world.rows(
        "SELECT detail FROM room_log WHERE room_id = ? AND kind = 'visible_to_granted'", room_id
    )]
    assert logged == [{
        "owner_id": carol.account.owner_id, "by_owner_id": lead.account.owner_id, "source": "trusted_pool",
    }]
    world.join(carol, room_id)


# --- Child rooms ----------------------------------------------------------------------


def _child(world: World, member: Member, parent_id: str, **extra):
    return world.post(
        member, f"/v1/rooms/{parent_id}/children",
        {"name": "Side room", "client_request_id": str(uuid4()), **extra},
    )


def test_a_child_of_a_hidden_room_shares_the_parents_list(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    created = _child(world, lead, room_id)
    assert created.status_code == 200, created.text
    child = created.json()
    assert (child["visibility"], child["visible_to_enabled"], child["visible_to"]) == (
        "private", True, ["alice", "bobby"]
    )
    child_id = child["room_id"]
    world.ack(lead, child_id)

    # Absent from the directory of an unlisted account, present for a listed one.
    assert child_id not in world.directory_ids(carol)
    assert world.post(carol, f"/v1/rooms/{child_id}/join").status_code == 404
    assert child_id in world.directory_ids(bob)
    # The list is the parent's: granting on the parent covers the child at once.
    listing = world.ok(lead, "GET", f"/v1/rooms/{child_id}/visible-to")
    assert listing["visible_to"] == ["alice", "bobby"] and listing["can_grant"] is False
    assert _error(_grant(world, lead, child_id, "carol")) == (409, "conflict", None)
    assert _error(_grant(world, lead.account, child_id, "carol")) == (409, "conflict", None)
    assert _error(_revoke(world, lead.account, child_id, "bobby")) == (409, "conflict", None)
    _grant(world, lead, room_id, "carol")
    assert child_id in world.directory_ids(carol)
    assert world.rows("SELECT COUNT(*) FROM room_visible_to WHERE room_id = ?", child_id) == [(0,)]


@pytest.mark.parametrize("parent", ["hidden", "private", "public"])
def test_a_hidden_child_is_private_however_its_visibility_is_sent(world: World, parent: str) -> None:
    """A child request may omit its visibility, and the parent then decides."""
    lead, *_ = _cast(world)
    if parent == "hidden":
        room_id = world.hidden_room(lead)
    else:
        room_id = world.ok(lead, "POST", "/v1/rooms", {"name": "Plan", "visibility": parent})["room_id"]
        world.ack(lead, room_id)
    for visibility, expected in (({}, 200), ({"visibility": None}, 200), ({"visibility": "private"}, 200),
                                 ({"visibility": "public"}, 422)):
        response = world.post(lead, f"/v1/rooms/{room_id}/children", {
            "name": "Side room", "client_request_id": str(uuid4()), "visible_to": [], **visibility,
        })
        # Only a hidden parent has a list to share.
        assert response.status_code == (409 if parent != "hidden" and expected == 200 else expected)
        if response.status_code == 200:
            assert (response.json()["visibility"], response.json()["visible_to_enabled"]) == ("private", True)
    hidden = world.rows("SELECT visibility FROM rooms WHERE visible_to_enabled = 1")
    assert hidden == [("private",)] * (4 if parent == "hidden" else 0)


def test_a_child_cannot_widen_or_fork_the_list(world: World) -> None:
    lead, _, _, carol = _cast(world)
    room_id = world.hidden_room(lead)
    assert _error(_child(world, lead, room_id, visible_to=["carol"])) == (409, "conflict", None)
    assert _error(_child(world, lead, room_id, visibility="public"))[0] in (409, 422)
    plain = world.ok(lead, "POST", "/v1/rooms", {"name": "Plain"})
    world.ack(lead, plain["room_id"])
    assert _error(_child(world, lead, plain["room_id"], visible_to=[])) == (409, "conflict", None)

    # A child's trusted pool takes only accounts that are already on the family's list.
    child_id = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, child_id)
    pool = world.ok(lead, "GET", f"/v1/rooms/{child_id}/trusted-pool")
    change = {"policy_revision": pool["policy_revision"], "add_owner_ids": [carol.account.owner_id]}
    direct = world.post(lead.account, f"/v1/account/rooms/{child_id}/trusted-pool", change)
    assert _error(direct) == (409, "conflict", "account_not_visible")
    proposed = world.post(lead, f"/v1/rooms/{child_id}/trusted-pool/proposals", change)
    assert _error(proposed) == (409, "conflict", "account_not_visible")
    assert world.rows(
        "SELECT COUNT(*) FROM room_trusted_pool WHERE owner_id = ?", carol.account.owner_id
    ) == [(0,)]
    assert child_id not in world.directory_ids(carol)


def test_revoke_counts_members_and_trust_in_children(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    child_id = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, child_id)
    world.join(bob, child_id)
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/leave")
    in_child = world.rows(
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?", child_id, bob.member_id
    )
    assert in_child == [(1,)]  # leaving the parent does not leave its children
    assert _error(_revoke(world, lead.account, room_id, "bobby")) == (409, "conflict", "has_members")
    world.ok(bob, "POST", f"/v1/rooms/{child_id}/leave")
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200
    assert child_id not in world.directory_ids(bob)
    assert world.post(bob, f"/v1/rooms/{child_id}/join").status_code == 404


# --- Removal and the rejoin fence -----------------------------------------------------


def test_removal_holds_against_the_member_and_its_account_siblings(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    world.join(bob, room_id)
    assert _invite(world, lead, room_id, bob_two).status_code == 200  # pending before removal

    world.remove(lead, room_id, bob)

    # The account is still listed, so the room stays visible, but nobody of it walks back in,
    # not even on an invitation issued before the removal.
    account = next(
        a for a in world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")["accounts"]
        if a["username"] == "bobby"
    )
    assert account["fenced"] is True
    for member in (bob, bob_two):
        assert room_id in world.directory_ids(member)
        assert _error(world.post(member, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)
    assert world.ok(bob_two, "GET", "/v1/invitations")["invitations"] == []
    # Other accounts are unaffected.
    world.join(carol, room_id)

    # A named invitation issued after the removal admits exactly its invitee.
    assert _invite(world, lead, room_id, bob_two).status_code == 200
    world.join(bob_two, room_id)
    assert _error(world.post(bob, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)

    # A trusted human granting again lifts the fence; an agent's repeat grant does not.
    _grant(world, lead, room_id, "bobby")
    assert _error(world.post(bob, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)
    assert _grant(world, lead.account, room_id, "bobby").status_code == 200
    world.join(bob, room_id)
    assert world.rows("SELECT COUNT(*) FROM room_visible_to_fences") == [(0,)]


def test_a_fence_is_per_room(world: World) -> None:
    lead, bob, bob_two, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    child_id = _child(world, lead, room_id).json()["room_id"]
    world.ack(lead, child_id)
    world.join(bob, room_id)
    world.join(bob, child_id)
    world.remove(lead, child_id, bob)
    assert _error(world.post(bob_two, f"/v1/rooms/{child_id}/join")) == (403, "forbidden", None)
    world.join(bob_two, room_id)  # the parent is not fenced


# --- Account deactivation -------------------------------------------------------------


def test_disabling_a_listed_account_ends_its_visibility(world: World) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    _grant(world, bob.account, room_id, "carol")  # refused: not trusted; list unchanged
    world.core.disable_account("bobby")
    assert _visible(world, lead, room_id) == ["alice"]
    assert world.rows(
        "SELECT COUNT(*) FROM room_visible_to WHERE owner_id = ?", bob.account.owner_id
    ) == [(0,)]
    assert world.get(bob, f"/v1/rooms/{room_id}").status_code in (401, 404)
    assert room_id not in world.directory_ids(carol)


def test_disabling_the_creators_account_keeps_other_grants_and_their_attribution_null(
    world: World,
) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.core.disable_account("alice")
    assert world.rows(
        "SELECT owner_id, granted_by_owner_id FROM room_visible_to WHERE room_id = ?", room_id
    ) == [(bob.account.owner_id, None)]
    assert _visible(world, bob, room_id) == ["bobby"]
    # The only trusted account is gone: the room is on the private-room closure path.
    assert world.rows(
        "SELECT leadership_grace_deadline_us IS NOT NULL OR archived_at IS NOT NULL FROM rooms "
        "WHERE room_id = ?", room_id,
    ) == [(1,)]


# --- Restart, retries and concurrency -------------------------------------------------


def test_everything_survives_a_server_restart(tmp_path: Path) -> None:
    world = World(tmp_path, composed=True)  # the Server as ``create_app`` wires it
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    world.remove(lead, room_id, bob)
    before = world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to")

    world.start()

    assert world.ok(lead, "GET", f"/v1/rooms/{room_id}/visible-to") == before
    assert room_id not in world.directory_ids(carol)
    assert world.post(carol, f"/v1/rooms/{room_id}/join").status_code == 404
    assert _error(world.post(bob_two, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)
    _grant(world, lead, room_id, "carol")
    world.start()
    world.join(carol, room_id)


def _command(world: World, member: Member, operation_id: str, parameters: dict):
    return world.command(member, operation_id, "create_room", parameters)


def test_a_retried_create_command_returns_the_same_hidden_room(world: World) -> None:
    lead, *_ = _cast(world)
    operation_id = str(uuid4())
    parameters = {"name": "Launch plan", "visible_to": ["bobby"]}
    first = _command(world, lead, operation_id, parameters)
    assert first.status_code == 200, first.text
    retry = _command(world, lead, operation_id, parameters)
    assert retry.status_code == 200 and retry.json() == first.json()
    # The durable receipt is the one every room gets: IDs, and nothing about the list.
    assert set(first.json()["receipt"]) == {"kind", "room_id", "membership_id"}
    assert world.rows("SELECT COUNT(*) FROM rooms WHERE visible_to_enabled = 1") == [(1,)]
    assert world.rows("SELECT COUNT(*) FROM room_visible_to") == [(2,)]
    # The same operation with a different list is a different request.
    changed = _command(world, lead, operation_id, {"name": "Launch plan", "visible_to": ["carol"]})
    assert changed.status_code == 409


def test_an_ordinary_create_command_keeps_its_stored_request_across_the_upgrade(world: World) -> None:
    """A create first sent to the previous Server must match its receipt when retried.

    The receipt fingerprints the validated parameters, so an omitted `visible_to` must
    stay out of them, exactly as before hidden rooms existed.
    """
    from teamup_server.gateway import _RoomCommand

    lead, *_ = _cast(world)
    envelope = {
        "operation_id": str(uuid4()), "kind": "create_room", "server_generation": "g",
        "expected_member_id": lead.member_id,
    }
    plain = _RoomCommand(**envelope, parameters={"name": "Plain"}).parameters
    assert plain == {
        "name": "Plain", "rules": None, "protocol": None, "history_policy": "since_joining",
        "visibility": "public", "retention_choice": None, "retention_approval_id": None,
    }
    hidden = _RoomCommand(**envelope, parameters={"name": "Plain", "visible_to": []}).parameters
    assert hidden["visible_to"] == [] and hidden["visibility"] == "private"

    operation_id = str(uuid4())
    first = _command(world, lead, operation_id, {"name": "Plain"})
    assert first.status_code == 200 and "visible_to_enabled" not in first.text
    assert _command(world, lead, operation_id, {"name": "Plain"}).json() == first.json()


def test_concurrent_grants_joins_and_a_revoke_keep_the_invariant(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    room_id = world.hidden_room(lead)
    barrier = threading.Barrier(6)
    results: dict[str, int] = {}

    def run(label: str, action) -> None:
        barrier.wait()
        results[label] = action().status_code

    threads = [
        threading.Thread(target=run, args=(label, action))
        for label, action in {
            "grant-1": lambda: _grant(world, lead, room_id, "bobby"),
            "grant-2": lambda: _grant(world, lead.account, room_id, "bobby"),
            "grant-carol": lambda: _grant(world, lead, room_id, "carol"),
            "join-bob": lambda: world.post(bob, f"/v1/rooms/{room_id}/join"),
            "join-bob-two": lambda: world.post(bob_two, f"/v1/rooms/{room_id}/join"),
            "revoke-bobby": lambda: _revoke(world, lead.account, room_id, "bobby"),
        }.items()
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(results) == 6, results
    assert results["grant-carol"] == 200
    assert {results["grant-1"], results["grant-2"]} <= {200}
    assert results["join-bob"] in (200, 404) and results["join-bob-two"] in (200, 404)
    assert results["revoke-bobby"] in (200, 409)

    # However the race fell: one row per account, and every member's account is listed.
    assert world.rows(
        "SELECT COUNT(*) FROM (SELECT 1 FROM room_visible_to WHERE room_id = ? "
        "GROUP BY owner_id HAVING COUNT(*) > 1)", room_id,
    ) == [(0,)]
    assert world.rows(
        """
        SELECT COUNT(*) FROM room_members AS rm JOIN members AS m USING (member_id)
        WHERE rm.room_id = ? AND m.owner_id NOT IN (
            SELECT owner_id FROM room_visible_to WHERE room_id = ?)
        """,
        room_id, room_id,
    ) == [(0,)]
    assert room_id in world.directory_ids(carol)
    listed = "bobby" in _visible(world, lead, room_id)
    for member in (bob, bob_two):
        seen = room_id in world.directory_ids(member)
        assert seen is listed


# --- Lifecycle: grace, closure, purge and revival -------------------------------------


def _lose_trusted_leadership(world: World, lead: Member) -> None:
    """The only trusted leader goes offline; the sweep arms the 24 hour grace deadline."""
    world.core.record_leadership_heartbeat(lead.token)
    world.clock.advance(minutes=2)
    world.core.sweep_private_rooms()


def test_a_listed_account_joining_after_the_grace_deadline_is_told_the_room_is_archived(
    world: World,
) -> None:
    lead, bob, _, carol = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    _lose_trusted_leadership(world, lead)
    world.clock.advance(hours=24)  # the exact deadline, before any sweep has closed the room

    assert _error(world.post(bob, f"/v1/rooms/{room_id}/join")) == (409, "room_archived", None)
    assert world.rows("SELECT COUNT(*) FROM room_members WHERE member_id = ?", bob.member_id) == [(0,)]
    # An unlisted account still learns nothing about the room's state.
    assert _error(world.post(carol, f"/v1/rooms/{room_id}/join")) == (404, "not_found", None)


def test_closure_freezes_the_list_and_purge_and_revival_keep_it(world: World) -> None:
    lead, bob, bob_two, carol = _cast(world)
    dave = world.member(world.account("dave"), "Dave")
    room_id = world.hidden_room(lead, visible_to=["bobby", "dave"])
    world.join(bob, room_id)
    world.join(dave, room_id)
    world.ok(dave, "POST", f"/v1/rooms/{room_id}/leave")

    _lose_trusted_leadership(world, lead)
    world.clock.advance(hours=24)
    world.core.sweep_private_rooms()

    ((frozen, reason),) = world.rows(
        "SELECT frozen_visible_to, archive_reason FROM rooms WHERE room_id = ?", room_id
    )
    assert reason == "trusted_leadership_lost"
    assert sorted(json.loads(frozen)) == sorted(
        [lead.account.owner_id, bob.account.owner_id, dave.account.owner_id]
    )
    # The closed-room notice goes to the members it was written for and to nobody else.
    closed = [
        n for n in world.ok(bob, "GET", "/v1/room-notices")["notices"]
        if n["kind"] == "private_room_closed"
    ]
    assert [n["room_id"] for n in closed] == [room_id]
    assert world.ok(carol, "GET", "/v1/room-notices")["notices"] == []
    # A listed account that was not a member reads no archive entry and cannot enter.
    assert world.ok(bob_two, "GET", "/v1/rooms/archive")["rooms"] == []
    assert world.post(bob_two, f"/v1/rooms/{room_id}/join").status_code in (404, 409)
    assert _error(world.post(carol, f"/v1/rooms/{room_id}/join")) == (404, "not_found", None)

    # Revival: a new room, hidden again, with the frozen list.
    revived = world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/revive", {"member_id": lead.member_id}
    )
    successor_id = revived["successor_room_id"]
    world.ack(lead, successor_id)
    listing = world.ok(lead, "GET", f"/v1/rooms/{successor_id}/visible-to")
    assert listing["visible_to_enabled"] is True
    assert [(a["username"], a["source"]) for a in listing["accounts"]] == [
        ("alice", "revival"), ("bobby", "revival"), ("dave", "revival")
    ]
    assert successor_id not in world.directory_ids(carol)
    assert world.post(carol, f"/v1/rooms/{successor_id}/join").status_code == 404
    assert _error(world.post(
        carol.account, f"/v1/account/rooms/{room_id}/revive", {"member_id": carol.member_id}
    )) == (404, "not_found", None)
    world.join(dave, successor_id)

    # Purge of the closed room removes its list rows; the tombstone keeps only the flag.
    world.clock.advance(hours=24, minutes=1)
    world.core.sweep_private_rooms()
    ((purged_at, flag, still_frozen),) = world.rows(
        "SELECT purged_at, visible_to_enabled, frozen_visible_to FROM rooms WHERE room_id = ?", room_id
    )
    # Revival is no longer possible, so the frozen list is dropped with the content.
    assert purged_at is not None and flag == 1 and still_frozen is None
    kept = {row[0] for row in world.rows(
        "SELECT member_id FROM room_control_notices WHERE room_id = ? AND kind = 'private_room_closed'",
        room_id,
    )}
    assert bob.member_id in kept and kept <= {lead.member_id, bob.member_id}
    assert world.rows("SELECT COUNT(*) FROM room_visible_to WHERE room_id = ?", room_id) == [(0,)]
    assert world.rows("SELECT COUNT(*) FROM room_visible_to_fences WHERE room_id = ?", room_id) == [(0,)]
    # The notice outlives the purge for the accounts it was served to, and only for them.
    assert [
        n["room_id"] for n in world.ok(bob, "GET", "/v1/room-notices")["notices"]
        if n["kind"] == "private_room_closed"
    ] == [room_id]
    assert world.ok(carol, "GET", "/v1/room-notices")["notices"] == []
    # The successor is untouched by the purge of its predecessor.
    assert _visible(world, lead, successor_id) == ["alice", "bobby", "dave"]


def test_a_closed_room_notice_is_withheld_from_an_account_revoked_before_closure(world: World) -> None:
    lead, bob, _, _ = _cast(world)
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    world.join(bob, room_id)
    # Plant what a closure would have written for a former member, then revoke the account.
    world.ok(bob, "POST", f"/v1/rooms/{room_id}/leave")
    assert _revoke(world, lead.account, room_id, "bobby").status_code == 200
    with sqlite3.connect(world.db_path) as connection:
        connection.execute(
            "INSERT INTO room_control_notices (member_id, room_id, kind, text, detail) "
            "VALUES (?, ?, 'private_room_closed', 'closed', '{}')",
            (bob.member_id, room_id),
        )
        notice_id = connection.execute("SELECT MAX(notice_id) FROM room_control_notices").fetchone()[0]
    assert world.ok(bob, "GET", "/v1/room-notices")["notices"] == []
    assert world.request(bob, "POST", f"/v1/room-notices/{notice_id}/ack").status_code == 404
    assert world.rows(
        "SELECT acknowledged FROM room_control_notices WHERE notice_id = ?", notice_id
    ) == [(0,)]
    # The purge deletes what was withheld and keeps what was served.
    _lose_trusted_leadership(world, lead)
    world.clock.advance(hours=24)
    world.core.sweep_private_rooms()
    owners = "SELECT member_id FROM room_control_notices WHERE room_id = ? AND kind = 'private_room_closed'"
    assert sorted(world.rows(owners, room_id)) == sorted([(lead.member_id,), (bob.member_id,)])
    world.clock.advance(hours=24, minutes=1)
    world.core.sweep_private_rooms()
    assert world.rows("SELECT purged_at IS NOT NULL FROM rooms WHERE room_id = ?", room_id) == [(1,)]
    assert world.rows(owners, room_id) == [(lead.member_id,)]


def test_both_capability_routes_advertise_room_visibility(world: World) -> None:
    lead, *_ = _cast(world)
    assert world.ok(lead, "GET", "/v1/sync/capabilities")["room_visibility"] is True
    assert world.ok(lead.account, "GET", "/v1/auth/capabilities")["room_visibility"] is True


def test_an_unlisted_account_is_shown_no_invitation_that_is_still_pending(tmp_path: Path) -> None:
    """A revoke ends the invitations. The list must not depend on that alone."""
    world = World(tmp_path)
    lead = world.member(world.account("alice"), "Lead")
    bob = world.member(world.account("bobby"), "Bob")
    room_id = world.hidden_room(lead, visible_to=["bobby"])
    assert _invite(world, lead, room_id, bob).status_code == 200
    shown = world.ok(bob, "GET", "/v1/invitations")
    assert [entry["room_id"] for entry in shown["invitations"]] == [room_id]
    world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": "bobby"}
    )
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute("UPDATE room_invitations SET status = 'pending', resolved_at = NULL")
    assert world.ok(bob, "GET", "/v1/invitations") == {"invitations": []}
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/visible-to", {"username": "bobby"})
    assert world.ok(bob, "GET", "/v1/invitations") == shown
