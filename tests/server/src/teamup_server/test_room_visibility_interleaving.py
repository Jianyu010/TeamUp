"""Seeded random histories of a hidden room, checked against a small model after every step.

The property (docs/modules/room-visibility.md#invariants): a member can see the room if
and only if its account is on the room's list, whatever order grants, revokes, joins,
departures, removals, retirements, enrollments, trust changes and restarts arrive in.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from visibility_world import Account, Member, World

_USERS = ("bobby", "carol", "dave", "erin")
_STEPS = 40


class _Model:
    """What the contract says the Server must hold, tracked independently of it."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.accounts: dict[str, Account] = {name: world.account(name) for name in ("alice", *_USERS)}
        self.lead = world.member(self.accounts["alice"], "Lead")
        self.members: list[Member] = []
        self.enrolled = 0
        for name in _USERS:
            self.enroll(name)
        self.room_id = world.hidden_room(self.lead)
        self.listed = {"alice"}
        self.trusted = {"alice"}
        self.fenced: set[str] = set()
        self.inside: set[str] = {self.lead.member_id}
        self.history: list[str] = []

    def enroll(self, username: str) -> Member:
        self.enrolled += 1
        member = self.world.member(self.accounts[username], f"{username}-{self.enrolled}")
        self.members.append(member)
        return member

    def _has_members(self, username: str) -> bool:
        return any(m.account.username == username and m.member_id in self.inside for m in self.members)

    # Each step returns a description; expectations are asserted inside the step.

    def grant_by_agent(self, rng: random.Random) -> str:
        username = rng.choice(_USERS)
        response = self.world.post(self.lead, f"/v1/rooms/{self.room_id}/visible-to", {"username": username})
        assert response.status_code == 200, response.text
        self.listed.add(username)
        return f"agent grants {username}"

    def grant_by_human(self, rng: random.Random) -> str:
        username = rng.choice(_USERS)
        response = self.world.post(
            self.lead.account, f"/v1/account/rooms/{self.room_id}/visible-to", {"username": username}
        )
        assert response.status_code == 200, response.text
        self.listed.add(username)
        self.fenced.discard(username)
        return f"human grants {username}"

    def revoke(self, rng: random.Random) -> str:
        username = rng.choice(("alice", *_USERS))
        response = self.world.post(
            self.lead.account, f"/v1/account/rooms/{self.room_id}/visible-to/revoke", {"username": username}
        )
        if username not in self.listed:
            expected = (200, None)
        elif username == "alice":
            expected = (409, "creator")
        elif username in self.trusted:
            expected = (409, "trusted")
        elif self._has_members(username):
            expected = (409, "has_members")
        else:
            expected = (200, None)
            self.listed.discard(username)
            self.fenced.discard(username)
        reason = response.json().get("error", {}).get("reason") if response.status_code != 200 else None
        assert (response.status_code, reason) == expected, (username, response.text)
        return f"revoke {username} -> {expected}"

    def join(self, rng: random.Random) -> str:
        outside = [m for m in self.members if m.member_id not in self.inside]
        if not outside:
            return "join: nobody outside"
        member = rng.choice(outside)
        username = member.account.username
        response = self.world.post(member, f"/v1/rooms/{self.room_id}/join")
        expected = 404 if username not in self.listed else 403 if username in self.fenced else 200
        assert response.status_code == expected, (username, response.text)
        if expected == 200:
            self.inside.add(member.member_id)
            self.world.ack(member, self.room_id)
        return f"join {member.name} -> {expected}"

    def _someone_inside(self, rng: random.Random) -> Member | None:
        inside = [m for m in self.members if m.member_id in self.inside]
        return rng.choice(inside) if inside else None

    def leave(self, rng: random.Random) -> str:
        member = self._someone_inside(rng)
        if member is None:
            return "leave: nobody inside"
        self.world.ok(member, "POST", f"/v1/rooms/{self.room_id}/leave")
        self.inside.discard(member.member_id)
        return f"leave {member.name}"

    def remove(self, rng: random.Random) -> str:
        member = self._someone_inside(rng)
        if member is None:
            return "remove: nobody inside"
        self.world.remove(self.lead, self.room_id, member)
        self.inside.discard(member.member_id)
        self.fenced.add(member.account.username)
        return f"remove {member.name}"

    def retire(self, rng: random.Random) -> str:
        if not self.members:
            return "retire: nobody"
        member = rng.choice(self.members)
        self.world.ok(member, "POST", "/v1/members/me/retire")
        self.members.remove(member)
        self.inside.discard(member.member_id)
        return f"retire {member.name}"

    def enroll_one(self, rng: random.Random) -> str:
        return f"enroll {self.enroll(rng.choice(_USERS)).name}"

    def trust(self, rng: random.Random) -> str:
        username = rng.choice(_USERS)
        if username in self.trusted:
            return f"trust {username}: already"
        pool = self.world.ok(self.lead, "GET", f"/v1/rooms/{self.room_id}/trusted-pool")
        self.world.ok(
            self.lead.account, "POST", f"/v1/account/rooms/{self.room_id}/trusted-pool",
            {"policy_revision": pool["policy_revision"],
             "add_owner_ids": [self.accounts[username].owner_id]},
        )
        self.trusted.add(username)
        self.listed.add(username)
        return f"trust {username}"

    def restart(self, rng: random.Random) -> str:
        self.world.start()
        return "restart"

    def check(self) -> None:
        world, room_id = self.world, self.room_id
        listing = world.ok(self.lead, "GET", f"/v1/rooms/{room_id}/visible-to")
        assert listing["visible_to"] == sorted(self.listed), self.history
        assert {a["username"] for a in listing["accounts"] if a["fenced"]} == self.fenced & self.listed, (
            self.history
        )
        roster = {m["member_id"] for m in world.ok(self.lead, "GET", f"/v1/rooms/{room_id}/members")["members"]}
        assert roster == self.inside, self.history
        for member in self.members:
            listed = member.account.username in self.listed
            state = world.get(
                member, f"/v1/rooms/{room_id}/membership-state?expected_member_id={member.member_id}"
            )
            assert state.status_code == (200 if listed else 404), (member.name, self.history)
            detail = world.get(member, f"/v1/rooms/{room_id}")
            assert (detail.status_code == 200) is (member.member_id in self.inside), (member.name, self.history)
            if member.member_id not in self.inside:
                assert (room_id in world.directory_ids(member)) is listed, (member.name, self.history)
        # Stored state: one row per listed account, and nobody inside from an unlisted account.
        assert world.rows(
            """
            SELECT COUNT(*) FROM room_members AS rm JOIN members AS m USING (member_id)
            WHERE rm.room_id = ? AND m.owner_id NOT IN (
                SELECT owner_id FROM room_visible_to WHERE room_id = ?)
            """,
            room_id, room_id,
        ) == [(0,)], self.history
        assert world.rows(
            "SELECT COUNT(*) FROM room_trusted_pool WHERE room_id = ? AND owner_id NOT IN ("
            "SELECT owner_id FROM room_visible_to WHERE room_id = ?)", room_id, room_id,
        ) == [(0,)], self.history


_WEIGHTED = (
    ("grant_by_agent", 4), ("grant_by_human", 2), ("revoke", 5), ("join", 8), ("leave", 4),
    ("remove", 3), ("retire", 2), ("enroll_one", 2), ("trust", 1), ("restart", 1),
)


@pytest.mark.parametrize("seed", range(6))
def test_members_see_the_room_exactly_when_their_account_is_listed(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    model = _Model(World(tmp_path))
    names = [name for name, weight in _WEIGHTED for _ in range(weight)]
    model.check()
    for _ in range(_STEPS):
        step = getattr(model, rng.choice(names))(rng)
        model.history.append(step)
        model.check()
    # The histories must actually exercise the interesting outcomes.
    assert any(h.startswith("join") and h.endswith("200") for h in model.history), model.history
