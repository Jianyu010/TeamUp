"""A small Server world for the room visibility tests (docs/modules/room-visibility.md)."""

from __future__ import annotations

import hashlib
import random
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app

PASSWORD = "a sufficiently long test password"


class Clock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass
class Account:
    username: str
    owner_id: str
    session: str  # enrollment-purpose account session, as the desktop app holds


@dataclass
class Member:
    token: str
    member_id: str
    account: Account
    name: str


@dataclass
class World:
    """One Server on one database, driven only through its public HTTP API."""

    root: Path
    clock: Clock = field(default_factory=Clock)
    allow_private: bool = True
    ledger: bool = True  # hidden rooms need the reconciliation ledger

    def __post_init__(self) -> None:
        self.db_path = self.root / "teamup.sqlite3"
        self.start()

    def start(self) -> None:
        """Start (or restart) the Server on the same database."""
        self.core = Collaboration(self.db_path, {}, clock=self.clock)
        self.client = TestClient(
            create_app(
                self.db_path, clock=self.clock, allow_private_room_creation=self.allow_private,
                reconciliation_ledger_path=(
                    self.root / "reconciliation.jsonl" if self.ledger else None
                ),
            )
        )

    def account(self, username: str) -> Account:
        self.core.create_account(username, PASSWORD)
        with sqlite3.connect(self.db_path) as connection:
            owner_id = connection.execute(
                "SELECT owner_id FROM accounts WHERE username = ?", (username,)
            ).fetchone()[0]
        return Account(username, owner_id, self.login(username))

    def login(self, username: str) -> str:
        return self.core.login(username, PASSWORD, purpose="enrollment")["access_token"]

    def member(self, account: Account, name: str) -> Member:
        token = secrets.token_urlsafe(32)
        profile = self.core.enroll(
            account.session,
            harness_instance_id=f"harness-{name}",
            session_key=f"session-{name}",
            member_token=token,
            name=name,
            description=f"{name} works here.",
        )
        return Member(token, profile["member_id"], account, name)

    def request(self, who: Member | Account | str, method: str, path: str, body=None):
        token = who if isinstance(who, str) else getattr(who, "token", None) or who.session
        return self.client.request(
            method, path, headers={"Authorization": f"Bearer {token}"}, json=body
        )

    def get(self, who, path: str):
        return self.request(who, "GET", path)

    def post(self, who, path: str, body=None):
        return self.request(who, "POST", path, {} if body is None else body)

    def ok(self, who, method: str, path: str, body=None) -> dict:
        response = self.request(who, method, path, body)
        assert response.status_code == 200, (method, path, response.status_code, response.text)
        return response.json()

    def hidden_room(self, creator: Member, name: str = "Launch plan", visible_to=()) -> str:
        room = self.ok(creator, "POST", "/v1/rooms", {"name": name, "visible_to": list(visible_to)})
        assert room["visible_to_enabled"] is True and room["visibility"] == "private"
        self.ack(creator, room["room_id"])
        return room["room_id"]

    def ack(self, member: Member, room_id: str) -> None:
        board = self.ok(member, "GET", f"/v1/rooms/{room_id}/board")
        self.ok(member, "POST", f"/v1/rooms/{room_id}/board/ack", {"version": board["version"]})

    def join(self, member: Member, room_id: str) -> None:
        self.ok(member, "POST", f"/v1/rooms/{room_id}/join")
        self.ack(member, room_id)

    def remove(self, leader: Member, room_id: str, member: Member) -> None:
        ((membership_id,),) = self.rows(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            room_id, member.member_id,
        )
        self.ok(
            leader, "POST", f"/v1/rooms/{room_id}/members/{member.member_id}/remove",
            {"membership_id": membership_id},
        )

    def command(self, member: Member, operation_id: str, kind: str, parameters: dict, room_id=None):
        generation = self.ok(member, "GET", "/v1/sync/capabilities")["server_generation"]
        return self.post(
            member, "/v1/room-commands",
            {
                "operation_id": operation_id, "kind": kind, "parameters": parameters,
                "server_generation": generation, "expected_member_id": member.member_id,
                **({"room_id": room_id} if room_id is not None else {}),
            },
        )

    def directory_ids(self, member: Member) -> set[str]:
        found: set[str] = set()
        after = None
        while True:
            page = self.ok(
                member, "GET", "/v1/room-directory" + (f"?after={after}" if after else "")
            )
            found.update(room["room_id"] for room in page["rooms"])
            after = page["next_after"]
            if after is None:
                return found

    def rows(self, sql: str, *parameters) -> list[tuple]:
        with sqlite3.connect(self.db_path) as connection:
            return connection.execute(sql, parameters).fetchall()


# --- Probes: one well-formed request for every route that names a room ---------------

MEMBERSHIP = "00000000000000000000000000000000"
TIME = "2026-12-13T12:00:00Z"
GHOST = "00000000-0000-4000-8000-00000000dead"

# Operator routes are the stated exception and are checked in their own test below.
OPERATOR_PREFIXES = ("/v1/console/",)


def room_requests(ids: dict[str, str]) -> dict[str, list[tuple[str, dict | None]]]:
    """For every route that names a room: the (query, body) variants to send."""
    m, uid = ids["member_id"], lambda: str(uuid4())
    return {
        "GET /v1/rooms/{room_id}": [("", None)],
        "GET /v1/rooms/{room_id}/addressed-task-numbers": [("?status=open", None)],
        "GET /v1/rooms/{room_id}/board": [("", None)],
        "GET /v1/rooms/{room_id}/board/view": [("", None)],
        "GET /v1/rooms/{room_id}/children": [("", None), ("?limit=1", None)],
        "GET /v1/rooms/{room_id}/invitations": [("", None)],
        "GET /v1/rooms/{room_id}/leadership/candidates": [("", None)],
        "GET /v1/rooms/{room_id}/members": [("", None)],
        "GET /v1/rooms/{room_id}/membership-state": [(f"?expected_member_id={ids['self']}", None)],
        "GET /v1/rooms/{room_id}/messages": [("", None), ("?after=0&limit=1", None)],
        "GET /v1/rooms/{room_id}/revive": [("", None)],
        "GET /v1/rooms/{room_id}/search": [("?q=launch", None), ("?q=secret&limit=1", None)],
        "GET /v1/rooms/{room_id}/share-tokens": [("", None)],
        "GET /v1/rooms/{room_id}/sync": [
            (f"?expected_member_id={ids['self']}&membership_id={MEMBERSHIP}", None),
        ],
        "GET /v1/rooms/{room_id}/tasks": [("", None)],
        "GET /v1/rooms/{room_id}/tasks/{task_id}": [("", None)],
        "GET /v1/rooms/{room_id}/tasks/{task_id}/events": [("", None)],
        "GET /v1/rooms/{room_id}/trusted-pool": [("", None)],
        "GET /v1/rooms/{room_id}/visible-to": [("", None)],
        "PATCH /v1/rooms/{room_id}/members/{member_id}/responsibility": [
            ("", {"membership_id": MEMBERSHIP, "description": "Writes things."}),
        ],
        "POST /v1/account/rooms/{room_id}/recover-leadership": [("", {"member_id": ids["self"]})],
        "POST /v1/account/rooms/{room_id}/revive": [("", {"member_id": ids["self"]})],
        "POST /v1/account/rooms/{room_id}/trusted-pool": [
            ("", {"policy_revision": 1, "add_owner_ids": [ids["self_owner"]]}),
            ("", {"policy_revision": 99, "add_owner_ids": [ids["self_owner"]]}),
        ],
        "POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/confirm": [
            ("", {"policy_revision": 1, "add_owner_ids": [ids["self_owner"]]}),
        ],
        "POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/reject": [("", None)],
        "POST /v1/account/rooms/{room_id}/visibility": [
            ("", {"policy_revision": 1, "visibility": "public"}),
            ("", {"policy_revision": 99, "visibility": "private"}),
        ],
        "POST /v1/account/rooms/{room_id}/visible-to": [("", {"username": ids["self_username"]})],
        "POST /v1/account/rooms/{room_id}/visible-to/revoke": [("", {"username": "alice"})],
        "POST /v1/rooms/{room_id}/archive": [("", None)],
        "POST /v1/rooms/{room_id}/board": [("", {"version": 1, "rules": "r", "protocol": "p"})],
        "POST /v1/rooms/{room_id}/board/ack": [("", {"version": 1})],
        "POST /v1/rooms/{room_id}/check-in": [("", {"status": "here"})],
        "POST /v1/rooms/{room_id}/children": [
            ("", {"name": "Side", "client_request_id": uid()}),
            ("", {"name": "Side", "client_request_id": uid(), "visible_to": []}),
        ],
        "POST /v1/rooms/{room_id}/invitations": [
            ("", {"member_id": ids["self"], "client_request_id": uid()}),
        ],
        "POST /v1/rooms/{room_id}/invitations/{invitation_id}/revoke": [("", None)],
        "POST /v1/rooms/{room_id}/join": [
            ("", None), ("", {}), ("", {"invitation_id": ids["invitation_id"]}),
        ],
        "POST /v1/rooms/{room_id}/leadership/confirm": [("", {"leadership_epoch": 1})],
        "POST /v1/rooms/{room_id}/leadership/deputy": [
            ("", {"leadership_epoch": 1, "member_id": ids["self"], "membership_id": MEMBERSHIP}),
        ],
        "POST /v1/rooms/{room_id}/leadership/handoff": [("", {"leadership_epoch": 1, "mode": "auto"})],
        "POST /v1/rooms/{room_id}/lease/extend": [("", {"seconds": 60, "expected_expires_at": TIME})],
        "POST /v1/rooms/{room_id}/leave": [("", None)],
        "POST /v1/rooms/{room_id}/members/{member_id}/remove": [("", {"membership_id": MEMBERSHIP})],
        "POST /v1/rooms/{room_id}/messages": [
            ("", {"client_message_id": uid(), "text": "hi"}),
            ("", {"client_message_id": uid(), "text": "hi", "mention_member_id": m}),
        ],
        "POST /v1/rooms/{room_id}/share-tokens": [("", {"client_request_id": uid()})],
        "POST /v1/rooms/{room_id}/share-tokens/redeem": [("", {"share_token": "x" * 43})],
        "POST /v1/rooms/{room_id}/share-tokens/{share_id}/revoke": [("", {})],
        "POST /v1/rooms/{room_id}/tasks": [("", {"client_task_id": uid(), "title": "T"})],
        "POST /v1/rooms/{room_id}/tasks/{task_id}/finish": [("", None), ("", {})],
        "POST /v1/rooms/{room_id}/tasks/{task_id}/join": [("", None)],
        "POST /v1/rooms/{room_id}/tasks/{task_id}/progress": [
            ("", {"client_progress_id": uid(), "note": "n"}),
        ],
        "POST /v1/rooms/{room_id}/trusted-pool/proposals": [
            ("", {"policy_revision": 1, "add_owner_ids": [ids["self_owner"]]}),
        ],
        "POST /v1/rooms/{room_id}/visible-to": [("", {"username": ids["self_username"]})],
    }


def table_digests(db_path: Path) -> dict[str, str]:
    """A content hash of every table, to see exactly what a request wrote."""
    digests = {}
    with sqlite3.connect(db_path) as connection:
        tables = [
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            rows = connection.execute(f'SELECT * FROM "{table}"').fetchall()
            digests[table] = hashlib.sha256(repr(sorted(map(repr, rows))).encode()).hexdigest()
    return digests


def room_rows(db_path: Path, room_ids: list[str]) -> dict[str, list[str]]:
    """Every stored row that belongs to the given rooms."""
    marks = ",".join("?" for _ in room_ids)
    state = {}
    with sqlite3.connect(db_path) as connection:
        tables = [
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        for table in tables:
            columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]
            if "room_id" in columns:
                state[table] = sorted(
                    map(repr, connection.execute(
                        f'SELECT * FROM "{table}" WHERE room_id IN ({marks})', room_ids
                    ))
                )
    return state


# --- A model of one hidden room, to check random histories against -------------------

MODEL_USERS = ("bobby", "carol", "dave", "erin")


class HiddenRoomModel:
    """What the contract says the Server must hold, tracked independently of it."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.accounts: dict[str, Account] = {name: world.account(name) for name in ("alice", *MODEL_USERS)}
        self.lead = world.member(self.accounts["alice"], "Lead")
        self.members: list[Member] = []
        self.enrolled = 0
        for name in MODEL_USERS:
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
        username = rng.choice(MODEL_USERS)
        response = self.world.post(self.lead, f"/v1/rooms/{self.room_id}/visible-to", {"username": username})
        assert response.status_code == 200, response.text
        self.listed.add(username)
        return f"agent grants {username}"

    def grant_by_human(self, rng: random.Random) -> str:
        username = rng.choice(MODEL_USERS)
        response = self.world.post(
            self.lead.account, f"/v1/account/rooms/{self.room_id}/visible-to", {"username": username}
        )
        assert response.status_code == 200, response.text
        self.listed.add(username)
        self.fenced.discard(username)
        return f"human grants {username}"

    def revoke(self, rng: random.Random) -> str:
        username = rng.choice(("alice", *MODEL_USERS))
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
            self.listed.discard(username)  # the fence stays: only a human's grant lifts it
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
        # A fence never binds an account in the room's trusted pool.
        held_out = username in self.fenced and username not in self.trusted
        expected = 404 if username not in self.listed else 403 if held_out else 200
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
        return f"enroll {self.enroll(rng.choice(MODEL_USERS)).name}"

    def trust(self, rng: random.Random) -> str:
        username = rng.choice(MODEL_USERS)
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
        # The stored fences, listed or not: a revoke keeps one, only a human's grant lifts it.
        stored = {
            row[0] for row in world.rows(
                "SELECT a.username FROM room_visible_to_fences AS f JOIN accounts AS a USING (owner_id) "
                "WHERE f.room_id = ?", room_id,
            )
        }
        assert stored == self.fenced, self.history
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


WEIGHTED_STEPS = (
    ("grant_by_agent", 4), ("grant_by_human", 2), ("revoke", 5), ("join", 8), ("leave", 4),
    ("remove", 3), ("retire", 2), ("enroll_one", 2), ("trust", 1), ("restart", 1),
)
