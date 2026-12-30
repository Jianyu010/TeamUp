"""A small Server world for the room visibility tests (docs/modules/room-visibility.md)."""

from __future__ import annotations

import asyncio
import hashlib
import random
import secrets
import sqlite3
import tempfile
import threading
import weakref
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
from teamup_server.collaboration import Collaboration
from teamup_server.gateway import Gateway
from teamup_server.main import create_app
from teamup_server.presence import Presence

from tests._private import private_data_dir

if TYPE_CHECKING:
    from tests.server.src.teamup_server.test_room_visibility_conversion_restore import (
        Deployment,
    )

PASSWORD = "a sufficiently long test password"
#: Accounts every prepared database holds, each with an enrollment session.
PREPARED = ("alice", "bobby", "carol", "dave", "erin")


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


class _Current:
    """Forwards to the Collaboration of the World whose request is being served."""

    def __init__(self) -> None:
        self.collaboration: Collaboration | None = None

    def __getattr__(self, name: str):
        # Looked up at the call: the Gateway keeps some methods from its construction.
        def call(*args, **kwargs):
            return getattr(self.collaboration, name)(*args, **kwargs)

        return call


class _Requests:
    """Serves requests to an ASGI application on one event loop.

    ``TestClient`` starts a thread and a loop for each request, and with them new worker
    threads for every step of it. In the nightly matrix that took more time than the Server did.
    """

    def __init__(self, app) -> None:
        self.app = app
        self.loop = asyncio.new_event_loop()
        self.close = weakref.finalize(self, self.loop.close)

    def request(self, method: str, path: str, **options) -> httpx.Response:
        if threading.current_thread() is threading.main_thread():
            return self.loop.run_until_complete(self._request(method, path, options))
        return asyncio.run(self._request(method, path, options))

    async def _request(self, method: str, path: str, options: dict) -> httpx.Response:
        transport = httpx.ASGITransport(self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **options)


class _SharedGateway:
    """One published Gateway for every World in the process.

    Building the routes costs more than most tests do. The Gateway keeps no state about
    rooms, so Worlds share one and each request is served by its own World's
    Collaboration. ``World(composed=True)`` goes through ``create_app`` instead.
    """

    def __init__(self) -> None:
        self.current = _Current()
        self.gateway = Gateway(self.current, Presence(self.current))
        self.requests = _Requests(self.gateway.app)

    def request(self, collaboration: Collaboration, method: str, path: str, **options):
        self.current.collaboration = collaboration
        return self.requests.request(method, path, **options)


@cache
def _shared_gateway() -> _SharedGateway:
    return _SharedGateway()


@cache
def prepared_database() -> tuple[bytes, dict[str, Account]]:
    """A migrated database with the ``PREPARED`` accounts, made once per process."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
        path = private_data_dir(Path(root)) / "teamup.sqlite3"
        core = Collaboration(path, {}, clock=Clock())
        accounts = {}
        for username in PREPARED:
            core.create_account(username, PASSWORD)
            session = core.login(username, PASSWORD, purpose="enrollment")["access_token"]
            accounts[username] = Account(username, "", session)
        for row in core.list_accounts():
            accounts[row["username"]].owner_id = row["owner_id"]
        core.close()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return path.read_bytes(), accounts


@dataclass(frozen=True)
class Kept:
    """The files of a finished setup, so that many tests start from it and only one builds it.

    Its Server must be closed. Each test gets its own copy of the files and of ``people``.
    """

    files: dict[str, bytes]
    now: datetime
    builder: object  # the World or deployment that ``people`` may refer to
    people: object

    @classmethod
    def of(cls, builder: World | Deployment, people: object) -> Kept:
        root = builder.root
        for database in root.glob("*.db"), root.glob("*.sqlite3"):
            for path in database:
                with closing(sqlite3.connect(path)) as connection:
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        files = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
        return cls({
            name: content for name, content in files.items() if not name.endswith(("-wal", "-shm"))
        }, builder.clock.now, builder, people)

    def put(self, target: World | Deployment) -> object:
        root = target.root
        for name, content in self.files.items():
            for stale in (f"{name}-wal", f"{name}-shm"):
                (root / stale).unlink(missing_ok=True)
            (root / name).touch(mode=0o600)
            (root / name).write_bytes(content)
        target.clock.now = self.now
        return deepcopy(self.people, {id(self.builder): target})


@dataclass
class World:
    """One Server on one database, driven only through its public HTTP API."""

    root: Path
    clock: Clock = field(default_factory=Clock)
    allow_private: bool = True
    hiding: bool = True
    ledger: bool = True  # hidden rooms need the reconciliation ledger
    legacy_keys: dict[str, str] = field(default_factory=dict)  # members without an account
    stall_after: int | None = None  # seconds until a silent task is stalled
    composed: bool = False  # serve through ``create_app``, as the Server program does

    def __post_init__(self) -> None:
        self.db_path = self.root / "teamup.sqlite3"
        self.core: Collaboration | None = None
        self._watch: sqlite3.Connection | None = None
        self._version: int | None = None
        self._digests: dict[str, str] = {}
        database, self.prepared = prepared_database()
        self.db_path.write_bytes(database)
        self.start()

    def start(self) -> None:
        """Start (or restart) the Server on the same database."""
        if self.core is not None:
            self.core.close()
        ledger_path = self.root / "reconciliation.jsonl" if self.ledger else None
        self.core = Collaboration(
            self.db_path, self.legacy_keys, clock=self.clock, allow_private_room_creation=self.allow_private,
            allow_room_hiding=self.hiding,
            reconciliation_ledger_path=ledger_path, task_stall_after=self.stall_after,
            task_reminder_interval=self.stall_after,
        )
        self.composed_client = _Requests(create_app(
            self.db_path, self.legacy_keys, clock=self.clock, allow_private_room_creation=self.allow_private,
            allow_room_hiding=self.hiding,
            reconciliation_ledger_path=ledger_path,
        )) if self.composed else None

    def keep(self, people: object) -> Kept:
        self.core.close()
        return Kept.of(self, people)

    def begin_from(self, kept: Kept) -> object:
        """Go on from a kept setup instead of the empty Server; return who and what is in it."""
        self.core.close()
        self.core, self._watch, self._version = None, None, None
        people = kept.put(self)
        self.start()
        return people

    def send(self, method: str, path: str, **options):
        """One raw HTTP request to this World's Server."""
        if self.composed_client is not None:
            return self.composed_client.request(method, path, **options)
        return _shared_gateway().request(self.core, method, path, **options)

    @property
    def app(self):
        return _shared_gateway().gateway.app

    def account(self, username: str) -> Account:
        if username in self.prepared:
            return self.prepared[username]
        self.core.create_account(username, PASSWORD)
        with closing(sqlite3.connect(self.db_path)) as connection:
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
        return self.send(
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

    def written(self) -> list[str]:
        """The tables that changed since the previous call, by content.

        SQLite's ``data_version`` moves whenever another connection commits, so a request
        that wrote nothing is recognized without reading every table again.
        """
        if self._watch is None:
            self._watch = sqlite3.connect(self.db_path, check_same_thread=False)
            weakref.finalize(self, self._watch.close)
        ((version,),) = self._watch.execute("PRAGMA data_version")
        if version == self._version:
            return []
        before, self._digests = self._digests, table_digests(self.db_path)
        self._version = version
        return sorted(name for name, digest in self._digests.items() if digest != before.get(name))

    def rows(self, sql: str, *parameters) -> list[tuple]:
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute(sql, parameters).fetchall()


# --- Probes: one well-formed request for every route that names a room ---------------

MEMBERSHIP = "00000000000000000000000000000000"
TIME = "2026-12-13T12:00:00Z"
GHOST = "00000000-0000-4000-8000-00000000dead"

# Operator routes are the stated exception and are checked in their own test below.
OPERATOR_PREFIXES = ("/v1/console/",)

# Member-scoped routes that a signed-in human calls with the account session.
ACCOUNT_SESSION_ROUTES = frozenset({"PATCH /v1/rooms/{room_id}/members/{member_id}/responsibility"})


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
        "GET /v1/rooms/{room_id}/worker-offers": [("", None)],
        "POST /v1/rooms/{room_id}/worker-offers": [
            ("", {"offer_id": uid(), "receiver_membership_id": MEMBERSHIP, "leader_member_id": m,
                  "leader_membership_id": MEMBERSHIP, "leadership_epoch": 1, "harnesses": ["dsh"],
                  "remaining": 1, "max_followups": 0, "lease_seconds": 30}),
        ],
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
        "POST /v1/account/rooms/{room_id}/visible-to/enable": [
            ("", {"policy_revision": 1}), ("", {"policy_revision": 99}),
        ],
        "POST /v1/account/rooms/{room_id}/visible-to/disable": [
            ("", {"policy_revision": 1}), ("", {"policy_revision": 99}),
        ],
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
    with closing(sqlite3.connect(db_path)) as connection:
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
    with closing(sqlite3.connect(db_path)) as connection:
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


@dataclass
class LostChild:
    room_id: str
    listed: set[str]
    trusted: set[str]
    fenced: set[str]
    inside: set[str]


# --- A model of one hidden room, to check random histories against -------------------

MODEL_USERS = ("bobby", "carol", "dave", "erin")


class HiddenRoomModel:
    """What the contract says the Server must hold, tracked independently of it."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.accounts: dict[str, Account] = {name: world.account(name) for name in ("alice", *MODEL_USERS)}
        self.lead = world.member(self.accounts["alice"], "Lead")
        # Leads the children, so that a child can lose its leader before the root does.
        self.side = world.member(self.accounts["alice"], "Side")
        self.away = world.member(self.accounts["alice"], "Away")  # joins no room: revives as a root
        self.members: list[Member] = []
        self.enrolled = 0
        for name in MODEL_USERS:
            self.enroll(name)
        self.room_id = world.hidden_room(self.lead)
        self.listed = {"alice"}
        self.trusted = {"alice"}
        self.fenced: set[str] = set()
        # Every forced removal, lifted or not: hiding the room again makes each a fence.
        self.removed: set[str] = set()
        self.child_removed: set[str] = set()
        self.inside: set[str] = {self.lead.member_id, self.side.member_id}
        world.join(self.side, self.room_id)
        # At most one live child. Its list is the root's; its fences and pool are its own.
        self.child_id: str | None = None
        self.child_inside: set[str] = set()
        self.child_fenced: set[str] = set()
        self.child_trusted: set[str] = set()
        # A child that closed for lost leadership and can still be revived.
        self.lost: LostChild | None = None
        # Archived children still inside their production window: ID -> kept memberships.
        self.archived: dict[str, set[str]] = {}
        self.history: list[str] = []

    def enroll(self, username: str) -> Member:
        self.enrolled += 1
        member = self.world.member(self.accounts[username], f"{username}-{self.enrolled}")
        self.members.append(member)
        return member

    def _has_members(self, username: str) -> bool:
        """A membership in the root or in its live child, as a revoke counts them."""
        inside = self.inside | self.child_inside
        return any(m.account.username == username and m.member_id in inside for m in self.members)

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
        self.child_fenced.discard(username)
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
        elif username in self.trusted | self.child_trusted:
            expected = (409, "trusted")
        elif self._has_members(username):
            expected = (409, "has_members")
        else:
            expected = (200, None)
            self.listed.discard(username)  # the fence stays: only a human's grant lifts it
            if self.lost is not None:
                self.lost.trusted.discard(username)  # whoever lists the account again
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
        self.removed.add(member.account.username)
        return f"remove {member.name}"

    def readmit(self, rng: random.Random) -> str:
        """The leader's agent names one member of a removed account in an invitation."""
        member = rng.choice([m for m in self.members if m.member_id not in self.inside])
        invitation = self.world.ok(
            self.lead, "POST", f"/v1/rooms/{self.room_id}/invitations",
            {"member_id": member.member_id, "client_request_id": str(uuid4())},
        )
        self.world.ok(
            member, "POST", f"/v1/rooms/{self.room_id}/join", {"invitation_id": invitation["invitation_id"]}
        )
        self.inside.add(member.member_id)
        return f"readmit {member.name}"

    def retire(self, rng: random.Random) -> str:
        if not self.members:
            return "retire: nobody"
        member = rng.choice(self.members)
        self.world.ok(member, "POST", "/v1/members/me/retire")
        self.members.remove(member)
        self.inside.discard(member.member_id)
        self.child_inside.discard(member.member_id)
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

    def child(self, rng: random.Random) -> str:
        if self.child_id is not None:
            return "child: already one"
        created = self.world.ok(
            self.side, "POST", f"/v1/rooms/{self.room_id}/children",
            {"name": "Side room", "client_request_id": str(uuid4())},
        )
        assert created["visible_to_enabled"] is True
        self.child_id = created["room_id"]
        self.child_inside, self.child_fenced = {self.side.member_id}, set()
        self.child_trusted = {"alice"}
        self.world.ack(self.side, self.child_id)
        return "child created"

    def child_by(self, rng: random.Random) -> str:
        """A member of a granted account creates a child of its own, and archives it."""
        member = rng.choice([m for m in self.members if m.member_id in self.inside])
        username = member.account.username
        response = self.world.post(
            member, f"/v1/rooms/{self.room_id}/children",
            {"name": f"{member.name}'s room", "client_request_id": str(uuid4())},
        )
        held_out = username in self.fenced and username not in self.trusted
        assert response.status_code == (403 if held_out else 200), (username, response.text, self.history)
        if not held_out:
            child_id = response.json()["room_id"]
            self.world.ack(member, child_id)
            self.world.ok(member, "POST", f"/v1/rooms/{child_id}/archive")
            self.archived[child_id] = {member.member_id}
        return f"child by {member.name} -> {response.status_code}"

    def trust_in_child(self, rng: random.Random) -> str:
        candidates = sorted(self.listed - self.child_trusted)
        if self.child_id is None or not candidates:
            return "trust in child: nothing to do"
        username = rng.choice(candidates)
        pool = self.world.ok(self.side, "GET", f"/v1/rooms/{self.child_id}/trusted-pool")
        self.world.ok(
            self.side.account, "POST", f"/v1/account/rooms/{self.child_id}/trusted-pool",
            {"policy_revision": pool["policy_revision"],
             "add_owner_ids": [self.accounts[username].owner_id]},
        )
        self.child_trusted.add(username)
        return f"trust {username} in child"

    def join_child(self, rng: random.Random) -> str:
        outside = [m for m in self.members if m.member_id not in self.child_inside]
        if self.child_id is None or not outside:
            return "join child: nothing to do"
        member = rng.choice(outside)
        username = member.account.username
        response = self.world.post(member, f"/v1/rooms/{self.child_id}/join")
        # Only the child's own trusted pool counts here, so a fence on the root holds at
        # the child's door even for an account trusted in the root.
        held_out = username in (self.fenced | self.child_fenced) - self.child_trusted
        expected = 404 if username not in self.listed else 403 if held_out else 200
        assert response.status_code == expected, (username, response.text, self.history)
        if expected == 200:
            self.child_inside.add(member.member_id)
            self.world.ack(member, self.child_id)
        return f"join child {member.name} -> {expected}"

    def remove_from_child(self, rng: random.Random) -> str:
        inside = [m for m in self.members if m.member_id in self.child_inside]
        if self.child_id is None or not inside:
            return "remove from child: nobody inside"
        member = rng.choice(inside)
        self.world.remove(self.side, self.child_id, member)
        self.child_inside.discard(member.member_id)
        self.child_fenced.add(member.account.username)
        self.child_removed.add(member.account.username)
        return f"remove {member.name} from child"

    def archive(self, rng: random.Random) -> str:
        if self.child_id is None:
            return "archive: no child"
        self.world.ok(self.side, "POST", f"/v1/rooms/{self.child_id}/archive")
        self.archived[self.child_id] = self.child_inside
        self._no_child()
        return "archive child"

    def _no_child(self) -> None:
        self.child_id, self.child_inside = None, set()
        self.child_fenced, self.child_trusted = set(), set()
        self.child_removed = set()

    def open_and_hide(self, rng: random.Random) -> str:
        """The lead's human opens the room and hides it again; whoever is there then is listed."""
        assert self.lost is None and not self.archived, "closed rooms would stay open"
        world, human, url = self.world, self.lead.account, f"/v1/account/rooms/{self.room_id}/visible-to"
        ((revision,),) = world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", self.room_id)
        world.ok(human, "POST", f"{url}/disable", {"policy_revision": revision})
        for member in self.members:
            assert self.room_id in world.directory_ids(member), (member.name, self.history)
            if member.member_id not in self.inside:
                assert world.post(member, f"/v1/rooms/{self.room_id}/join").status_code == 403, self.history
        world.ok(human, "POST", f"{url}/enable", {"policy_revision": revision + 1})
        inside = self.inside | self.child_inside
        self.listed = {"alice"} | self.trusted | self.child_trusted | {
            member.account.username for member in self.members if member.member_id in inside
        }
        self.fenced, self.child_fenced = set(self.removed), set(self.child_removed)
        return "open and hide again"

    def revive(self, rng: random.Random) -> str:
        """Every trusted agent goes away, the rooms close, and the lead's human revives the root.

        The child's leader goes first, so the child closes for lost leadership too.
        """
        self._side_goes_away()
        world = self.world
        world.clock.advance(minutes=2)
        world.core.sweep_private_rooms()
        world.clock.advance(hours=24)
        world.core.sweep_private_rooms()
        self._assert_lost(self.room_id)
        self.lost = self._closed_child()
        self.trusted = (self.trusted & self.listed) - self.fenced
        self.room_id = self._revive(self.room_id, self.inside, self.fenced)
        world.ack(self.lead, self.room_id)
        # The list, the fences and the pool come along; memberships and children do not.
        self.inside = {self.lead.member_id, self.side.member_id}
        world.join(self.side, self.room_id)
        self.archived = {}
        return "revive"

    def lose_child(self, rng: random.Random) -> str:
        """The child closes for lost leadership; the root's leader stays, so the root is open."""
        if self.child_id is None:
            return "lose child: none"
        self._side_goes_away()
        for _ in range(49):
            self.world.clock.advance(minutes=30)
            self.world.core.record_leadership_heartbeat(self.lead.token)
            self.world.core.sweep_private_rooms()
        assert self.world.rows("SELECT archived_at FROM rooms WHERE room_id = ?", self.room_id) == [(None,)]
        self.lost = self._closed_child()
        assert self.lost is not None
        # Whoever was in it can read it for its last day, while the account is listed.
        self.archived = {self.lost.room_id: self.lost.inside}
        return "lose child"

    def _side_goes_away(self) -> None:
        world = self.world
        for leader in (self.side, self.lead):
            world.core.record_leadership_heartbeat(leader.token)
        for _ in range(2):
            world.clock.advance(minutes=1)
            world.core.record_leadership_heartbeat(self.lead.token)
        world.core.sweep_private_rooms()

    def _assert_lost(self, room_id: str) -> None:
        assert self.world.rows("SELECT archive_reason FROM rooms WHERE room_id = ?", room_id) == [
            ("trusted_leadership_lost",)
        ], self.history

    def _closed_child(self) -> LostChild | None:
        if self.child_id is None:
            return None
        self._assert_lost(self.child_id)
        lost = LostChild(
            self.child_id, set(self.listed), self.child_trusted, self.child_fenced, self.child_inside
        )
        self._no_child()
        return lost

    def _revive(
        self, room_id: str, inside: set[str], fenced: set[str],
        reviver: Member | None = None, parent_id: str | None = None,
    ) -> str:
        reviver = reviver or self.lead
        revived = self.world.ok(
            reviver.account, "POST", f"/v1/account/rooms/{room_id}/revive",
            {"member_id": reviver.member_id},
        )
        assert revived["parent_room_id"] == parent_id, self.history
        # alice's own agents, and the members of accounts that are listed and not fenced.
        invitable = {self.lead.member_id, self.side.member_id} | {
            m.member_id for m in self.members if m.account.username in self.listed - fenced
        }
        invitable.discard(reviver.member_id)
        assert set(revived["invited_member_ids"]) == inside & invitable, self.history
        return revived["successor_room_id"]

    def revive_lost_child_as_root(self, rng: random.Random) -> str:
        return self._revive_lost(under_parent=False)

    def revive_lost_child_under_parent(self, rng: random.Random) -> str:
        if self.child_id is not None:
            return "revive lost child under its parent: there is another child"
        return self._revive_lost(under_parent=True)

    def revive_lost_child_by_removed(self, rng: random.Random) -> str:
        """A readmitted member of a removed account revives the child that still trusts it."""
        reviver = rng.choice([m for m in self.members if m.member_id in self.inside])
        username = reviver.account.username
        assert username in self.fenced and self.lost is not None and username in self.lost.trusted
        assert self._parent_is_open(self.lost), self.history
        self._revive_lost(under_parent=False, reviver=reviver)
        return f"revive lost child by the removed account {username}"

    def _revive_lost(self, *, under_parent: bool, reviver: Member | None = None) -> str:
        lost = self.lost
        # Under its parent only while that very parent is open.
        if lost is None or (under_parent and not self._parent_is_open(lost)):
            return "revive lost child: not possible"
        self.lost = None
        # What the root says today counts, and not what it said when the child closed.
        fenced = lost.fenced | self.fenced
        reviver = reviver or (self.side if under_parent else self.away)
        leading = {reviver.account.username}
        successor = self._revive(
            lost.room_id, lost.inside, fenced, reviver, self.room_id if under_parent else None
        )
        self.world.ack(reviver, successor)
        own_list = set() if under_parent else (lost.listed & self.listed) | leading
        own_fences = lost.fenced if under_parent else fenced
        trusted = ((lost.trusted & self.listed) - fenced) | leading
        assert self._stored("room_visible_to", successor) == own_list, self.history
        assert self._stored("room_visible_to_fences", successor) == own_fences, self.history
        assert self._stored("room_trusted_pool", successor) == trusted, self.history
        if not under_parent:
            return "revive lost child as a root"
        self.child_id, self.child_inside = successor, {reviver.member_id}
        self.child_fenced, self.child_trusted = set(own_fences), trusted
        return "revive lost child under its parent"

    def claim_lost_child(self, rng: random.Random) -> str:
        """An account without trust in the closed child tries to lead what comes after it."""
        username = rng.choice(MODEL_USERS)
        if self.lost is None or username in self.lost.trusted:
            return "claim lost child: nothing to refuse"
        member = next(m for m in self.members if m.account.username == username)
        response = self.world.post(
            member.account, f"/v1/account/rooms/{self.lost.room_id}/revive", {"member_id": member.member_id}
        )
        assert response.status_code == (403 if username in self.listed else 404), (
            username, response.text, self.history
        )
        return f"claim lost child {username} -> refused"

    def _parent_is_open(self, lost: LostChild) -> bool:
        return self.world.rows(
            "SELECT parent_room_id FROM child_rooms WHERE room_id = ?", lost.room_id
        ) == [(self.room_id,)]

    def restart(self, rng: random.Random) -> str:
        self.world.start()
        return "restart"

    def _stored(self, table: str, room_id: str) -> set[str]:
        """The accounts ``table`` holds for a room."""
        return {
            row[0] for row in self.world.rows(
                f"SELECT a.username FROM {table} AS t JOIN accounts AS a USING (owner_id) "
                "WHERE t.room_id = ?", room_id,
            )
        }

    def _frozen_trust(self, room_id: str) -> set[str]:
        """The accounts that a closed room would still trust in a revival."""
        return {
            row[0] for row in self.world.rows(
                "SELECT a.username FROM rooms AS r, json_each(r.frozen_trusted_pool) AS p "
                "JOIN accounts AS a ON a.owner_id = p.value WHERE r.room_id = ?", room_id,
            )
        }

    def check(self) -> None:
        world, room_id = self.world, self.room_id
        listing = world.ok(self.lead, "GET", f"/v1/rooms/{room_id}/visible-to")
        assert listing["visible_to"] == sorted(self.listed), self.history
        assert {a["username"] for a in listing["accounts"] if a["fenced"]} == self.fenced & self.listed, (
            self.history
        )
        # The stored fences, listed or not: a revoke keeps one, only a human's grant lifts it.
        assert self._stored("room_visible_to_fences", room_id) == self.fenced, self.history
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
            if self.child_id is not None:
                state = world.get(
                    member, f"/v1/rooms/{self.child_id}/membership-state?expected_member_id={member.member_id}"
                )
                assert state.status_code == (200 if listed else 404), (member.name, self.history)
                detail = world.get(member, f"/v1/rooms/{self.child_id}")
                assert (detail.status_code == 200) is (member.member_id in self.child_inside), (
                    member.name, self.history
                )
            # A membership kept in an archived child opens it only while the account is listed.
            for archived_id, kept in self.archived.items():
                history = world.get(member, f"/v1/rooms/{archived_id}/messages")
                assert (history.status_code == 200) is (listed and member.member_id in kept), (
                    member.name, history.text, self.history
                )
        if self.child_id is not None:
            assert self._stored("room_visible_to_fences", self.child_id) == self.child_fenced, self.history
            assert self._stored("room_trusted_pool", self.child_id) == self.child_trusted, self.history
        assert self._stored("room_trusted_pool", room_id) == self.trusted, self.history
        if self.lost is not None:
            assert self._frozen_trust(self.lost.room_id) == self.lost.trusted, self.history
        # Stored state: one row per listed account, and nobody inside from an unlisted account.
        assert world.rows(
            """
            SELECT COUNT(*) FROM room_members AS rm JOIN members AS m USING (member_id)
            WHERE rm.room_id = ? AND m.owner_id NOT IN (
                SELECT owner_id FROM room_visible_to WHERE room_id = ?)
            """,
            room_id, room_id,
        ) == [(0,)], self.history
        assert unlisted_trusted_accounts(world) == [], self.history


def unlisted_trusted_accounts(world: World) -> list[tuple]:
    """Trusted accounts of any open hidden room, successors included, that its list lacks."""
    return world.rows(
        """
        SELECT r.room_id, p.owner_id FROM rooms AS r
        JOIN room_trusted_pool AS p USING (room_id)
        LEFT JOIN child_rooms AS c USING (room_id)
        WHERE r.visible_to_enabled = 1 AND r.archived_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM room_visible_to AS v
            WHERE v.room_id = COALESCE(c.parent_room_id, r.room_id) AND v.owner_id = p.owner_id
        )
        """
    )


WEIGHTED_STEPS = (
    ("grant_by_agent", 5), ("grant_by_human", 2), ("revoke", 5), ("join", 8), ("leave", 3),
    ("remove", 4), ("retire", 1), ("enroll_one", 2), ("trust", 1), ("restart", 2),
    ("child", 5), ("join_child", 4), ("remove_from_child", 2), ("archive", 1), ("revive", 2),
    ("trust_in_child", 3), ("lose_child", 1),
    ("revive_lost_child_as_root", 3), ("revive_lost_child_under_parent", 3),
)


def run_history(model: HiddenRoomModel, seed: int, steps: int) -> list[str]:
    """Take ``steps`` seeded random steps and check the model after every one."""
    rng = random.Random(seed)
    names = [name for name, weight in WEIGHTED_STEPS for _ in range(weight)]
    model.check()
    for _ in range(steps):
        model.history.append(getattr(model, rng.choice(names))(rng))
        model.check()
    return model.history


class _Chosen:
    """Stands in for the random generator: the step takes the given account's member."""

    def __init__(self, username: str) -> None:
        self.username = username

    def choice(self, options):
        for option in options:
            if self.username == (option if isinstance(option, str) else option.account.username):
                return option
        raise AssertionError((self.username, options))


#: What a revival must respect, in the shortest histories that show it. Each entry is a
#: step and the account it is about. The random histories reach these cases too rarely.
_CHILD_WITH_EVERYBODY = (
    *(("grant_by_agent", name) for name in ("carol", "dave", "erin")),
    *(("join", name) for name in ("carol", "dave", "erin")),
    ("child", ""),
    *(("join_child", name) for name in ("carol", "dave", "erin")),
    ("trust_in_child", "carol"), ("trust_in_child", "dave"),
)
_ROOT_DECIDES = (
    ("leave", "carol"), ("revoke", "carol"),  # not on the list any more
    ("remove", "dave"),  # still listed, and fenced
    ("grant_by_agent", "bobby"),  # was never on the child's list
)
_REVOKED_AND_LISTED_AGAIN = (
    ("leave", "carol"), ("revoke", "carol"), ("grant_by_agent", "carol"), ("claim_lost_child", "carol"),
)
FIXED_HISTORIES = {
    "child as a root": (
        *_CHILD_WITH_EVERYBODY, ("remove_from_child", "erin"), ("lose_child", ""), *_ROOT_DECIDES,
        ("revive_lost_child_as_root", ""), ("grant_by_agent", "carol"),
    ),
    "child under its parent, twice": (
        *_CHILD_WITH_EVERYBODY, ("lose_child", ""), *_ROOT_DECIDES,
        ("revive_lost_child_under_parent", ""),
        ("grant_by_agent", "carol"), ("join_child", "carol"),
        ("join_child", "dave"),  # held out
        ("join_child", "erin"), ("trust_in_child", "erin"),
        ("lose_child", ""), ("remove", "erin"),
        ("revive_lost_child_under_parent", ""), ("join_child", "erin"),  # held out
    ),
    "child after its root": (
        *_CHILD_WITH_EVERYBODY, ("revive", ""),
        ("join", "carol"), ("join", "dave"), *_ROOT_DECIDES,
        ("revive_lost_child_as_root", ""),
    ),
    "fence lifted before the child": (
        *_CHILD_WITH_EVERYBODY, ("remove", "dave"), ("revive", ""), ("grant_by_human", "dave"),
        ("revive_lost_child_as_root", ""),
    ),
    # dave was removed from the root and is trusted in the closed child. Readmitted by an
    # agent, he revives it as a room of his own, and the root can still be rid of him.
    "child revived by a removed account": (
        *_CHILD_WITH_EVERYBODY, ("lose_child", ""), ("remove", "dave"), ("readmit", "dave"),
        ("revive_lost_child_by_removed", "dave"),
        ("restart", ""), ("remove", "dave"), ("revoke", "dave"),
    ),
    # Readmitted by an agent, dave leads no new child until a human lifts the fence.
    "child created by a removed account": (
        ("grant_by_agent", "dave"), ("join", "dave"), ("child_by", "dave"),
        ("remove", "dave"), ("readmit", "dave"), ("child_by", "dave"),  # held out
        ("restart", ""), ("grant_by_agent", "dave"), ("child_by", "dave"),  # still
        ("grant_by_human", "dave"), ("child_by", "dave"),
        ("remove", "dave"), ("readmit", "dave"), ("child_by", "dave"),  # again
        ("remove", "dave"), ("revoke", "dave"),
    ),
    # A revoke keeps the fence: an agent lists the account again and it stays held out.
    "revoke of a fenced account": (
        *(("grant_by_agent", name) for name in ("carol", "dave")),
        *(("join", name) for name in ("carol", "dave")),
        ("remove", "dave"), ("revoke", "dave"),
        ("join", "dave"),  # not listed
        ("restart", ""), ("grant_by_agent", "dave"),
        ("join", "dave"),  # held out
        ("grant_by_human", "dave"), ("join", "dave"),
    ),
    # An agent's grant gives no trust back that a revoke took.
    "listed again, then the child as a root": (
        *_CHILD_WITH_EVERYBODY, ("lose_child", ""), *_REVOKED_AND_LISTED_AGAIN,
        ("restart", ""), ("claim_lost_child", "carol"),
        ("revive_lost_child_as_root", ""),
    ),
    "listed again, then the child under its parent": (
        *_CHILD_WITH_EVERYBODY, ("lose_child", ""), *_REVOKED_AND_LISTED_AGAIN,
        ("revive_lost_child_under_parent", ""), ("join_child", "carol"),
        ("trust_in_child", "carol"),  # a trusted human trusts the account anew
    ),
    "listed again in the revived root": (
        *_CHILD_WITH_EVERYBODY, ("revive", ""), ("join", "carol"), *_REVOKED_AND_LISTED_AGAIN,
        ("revive_lost_child_as_root", ""),
    ),
    # Opened and hidden again: the old list is gone, and every removal counts again.
    "opened and hidden again": (
        *_CHILD_WITH_EVERYBODY, ("remove", "dave"), ("grant_by_human", "dave"), ("join", "dave"),
        ("remove_from_child", "erin"), ("grant_by_agent", "bobby"), ("open_and_hide", ""),
        ("join", "bobby"),  # was listed, was never inside, and is not listed any more
        ("restart", ""), ("leave", "dave"), ("join", "dave"),  # held out again
        ("grant_by_human", "dave"), ("join", "dave"), ("join_child", "erin"),  # held out of the child
        ("leave", "carol"), ("remove_from_child", "carol"), ("open_and_hide", ""),
        ("revoke", "carol"), ("join", "carol"),
    ),
}


def run_script(model: HiddenRoomModel, script: tuple[tuple[str, str], ...]) -> list[str]:
    """Take the given steps and check the model after every one."""
    model.check()
    for name, username in script:
        model.history.append(getattr(model, name)(_Chosen(username)))
        model.check()
    return model.history


def unexercised(history: list[str]) -> set[str]:
    """What a history must contain to guard the rules, and does not."""
    wanted = {
        "a fenced join": lambda step: step.startswith("join") and step.endswith("403"),
        "a join by an unlisted account": lambda step: step.startswith("join") and step.endswith("404"),
        "a join": lambda step: step.startswith("join") and step.endswith("200"),
        "a revoke": lambda step: step.startswith("revoke") and "(200, None)" in step,
        "a child": lambda step: step == "child created",
        "an archive": lambda step: step == "archive child",
        "a revive": lambda step: step == "revive",
        "a closed child revived": lambda step: step.startswith("revive lost child") and "its parent" in step
        or step == "revive lost child as a root",
        "an account trusted in a child": lambda step: step.startswith("trust") and step.endswith("in child"),
        "a restart": lambda step: step == "restart",
    }
    return {name for name, found in wanted.items() if not any(found(step) for step in history)}
