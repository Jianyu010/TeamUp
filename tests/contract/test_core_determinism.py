"""Reproducible logical state without deterministic credentials."""

import ast
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from teamup_core import Collaboration
from teamup_core.collaboration import CollaborationError

CORE = Path(__file__).resolve().parents[2] / "client/shared/core/src/teamup_core"
START = datetime(2031, 3, 4, 5, 6, 7, 123456, tzinfo=UTC)


class Ids:
    """Use a distinct namespace per write, including its change-group ID."""

    def __init__(self):
        self.operation = 0
        self.calls = []

    def __call__(self, purpose):
        if purpose == "change_group:0":
            self.operation += 1
        self.calls.append(purpose)
        return uuid5(NAMESPACE_URL, f"fixture/{self.operation}/{purpose}")


def logical_digest(path):
    # Exclude filesystem identity, fresh credentials and Native session expiry
    # (renewal updates the same column). Room timestamps remain in scope.
    excluded = {
        "server_sync_metadata": {"database_device", "database_inode", "cursor_secret"},
        "account_sessions": {"token_digest", "expires_at"},
    }
    with closing(sqlite3.connect(path)) as db:
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"
        )
        result = {}
        for (table,) in tables:
            rows = db.execute(f'SELECT * FROM "{table}"')
            columns = [column[0] for column in rows.description]
            omit = excluded.get(table, set())
            assert omit <= set(columns)
            keep = [i for i, name in enumerate(columns) if name not in omit]
            values = sorted(repr(tuple(row[i] for i in keep)) for row in rows)
            result[table] = sha256(repr(values).encode()).hexdigest()
    return result


def exercise(path, account, tokens):
    ids = Ids()
    db = Collaboration(path, {}, clock=lambda: START, id_factory=ids)
    console = db.issue_console_session(account)
    members = [
        db.enroll(
            account,
            harness_instance_id="fixture",
            session_key=name,
            member_token=token,
            name=name,
            description="Contract peer",
        )["member_id"]
        for name, token in zip(("Lead", "Reader", "Guest"), tokens, strict=True)
    ]
    lead, reader, guest = tokens
    ids.calls.clear()
    room = db.create_room(lead, "Team", "Rules", "Protocol")["room_id"]
    assert {"room:0", "creator_membership:0", "change_group:0"} <= set(ids.calls)
    db.join_room(reader, room)
    db.read_board(lead, room)
    db.confirm_board(lead, room, 1)
    db.publish_board(lead, room, 1, "Updated", "Protocol")
    for token in (lead, reader):
        db.read_board(token, room)
        db.confirm_board(token, room, 2)
    ids.calls.clear()
    task = db.create_task(
        lead,
        room,
        "task-key",
        "Review",
        None,
        [members[1]],
        assignment={"closing_criteria": "Reviewed", "eta": None},
    )
    assert {"change_group:0", "task:0"} <= set(ids.calls)
    db.join_task(reader, room, task["task_id"])
    db.finish_task(reader, room, task["task_id"])
    ids.calls.clear()
    invite = db.invite_to_room(lead, room, members[2], "invite-key")
    assert {"dm:0", "invitation:0", "invitation_message:0"} <= set(ids.calls)
    db.join_room(guest, room, invitation_id=invite["invitation_id"])
    return logical_digest(path), console["access_token"]


def test_same_seed_and_inputs_produce_the_same_logical_rows(tmp_path):
    seed = tmp_path / "seed.db"
    db = Collaboration(seed, {}, clock=lambda: START)
    password = secrets.token_urlsafe(32)
    db.create_account("alice", password)
    db.grant_console_read("alice")
    account = db.login("alice", password)["access_token"]
    tokens = [secrets.token_urlsafe(32) for _ in range(3)]
    copies = [tmp_path / name for name in ("first.db", "second.db")]
    with closing(sqlite3.connect(seed)) as source:
        for path in copies:
            with closing(sqlite3.connect(path)) as target:
                source.backup(target)
    first, key = exercise(copies[0], account, tokens)
    second, other = exercise(copies[1], account, tokens)
    assert key != other
    assert first == second


def test_purpose_counters_are_local_to_one_write(tmp_path):
    ids = Ids()
    db = Collaboration(tmp_path / "counter.db", {}, id_factory=ids)
    for _ in range(2):
        ids.calls.clear()
        with db._transaction(write=True):
            first = db._new_id("membership")
            db._new_id("room")
            assert db._new_id("membership") != first
        assert ids.calls == ["change_group:0", "membership:0", "room:0", "membership:1"]


def test_session_lifetime_ignores_room_clock_advance(tmp_path, monkeypatch):
    wall = START
    monkeypatch.setattr("teamup_core.collaboration.time", lambda: wall.timestamp())
    now = START
    db = Collaboration(tmp_path / "clock.db", {}, clock=lambda: now)
    password, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    db.create_account("alice", password)
    db.grant_console_read("alice")
    session = db.login("alice", password, renewal_secret=secret)
    token = session["access_token"]
    assert session["expires_at"] == int(START.timestamp()) + 8 * 3600
    console = db.issue_console_session(token)
    assert console["expires_at"] == int(START.timestamp()) + 3600
    db.console_capabilities(console["access_token"])
    now += timedelta(hours=48)
    db.console_capabilities(console["access_token"])
    assert db.issue_console_session(token)["expires_at"] == console["expires_at"]
    assert (
        db.renew_account_session(token, secret)["expires_at"] == session["expires_at"]
    )

    wall += timedelta(hours=1, seconds=1)
    with pytest.raises(CollaborationError, match="unauthorized"):
        db.console_capabilities(console["access_token"])
    wall = START + timedelta(hours=8, seconds=-1)
    renewed = db.renew_account_session(token, secret)
    assert renewed["expires_at"] == int(wall.timestamp()) + 8 * 3600
    wall += timedelta(hours=9)
    with pytest.raises(CollaborationError, match="unauthorized"):
        db.issue_console_session(token)


def core_calls():
    for filename in ("collaboration.py", "_room_changes.py"):
        tree = ast.parse((CORE / filename).read_text(encoding="utf8"))
        parents = {
            child: node
            for node in ast.walk(tree)
            for child in ast.iter_child_nodes(node)
        }
        for call in ast.walk(tree):
            if isinstance(call, ast.Call):
                scope = parents[call]
                while not isinstance(
                    scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)
                ):
                    scope = parents[scope]
                yield filename, getattr(scope, "name", ""), call, parents[call]


def test_native_id_shapes():
    from teamup_core._room_changes import random_id

    value = random_id("room:0")
    assert isinstance(value, UUID) and value.version == 4
    shapes = {"hex": set(), "str": set(), "formatted": set()}
    for _, _, call, parent in core_calls():
        if ast.unparse(call.func) not in {"self._new_id", "id_factory"}:
            continue
        purpose = ast.literal_eval(call.args[0])
        assert not any(purpose in names for names in shapes.values())
        if isinstance(parent, ast.Attribute) and parent.attr == "hex":
            shapes["hex"].add(purpose)
        elif isinstance(parent, ast.FormattedValue):
            shapes["formatted"].add(purpose)
        else:
            assert isinstance(parent, ast.Call) and ast.unparse(parent.func) == "str"
            shapes["str"].add(purpose)
    assert shapes["hex"] == {
        "creator_membership",
        "recovered_membership",
        "membership",
        "revived_membership",
        "sync_generation",
        "rotated_generation",
        "change_group",
    }
    assert shapes["formatted"] == {"assignment_message"}
    assert shapes["str"] == {
        "deployment",
        "account",
        "member",
        "retention_approval",
        "room",
        "trust_proposal",
        "share",
        "rolled_task",
        "rolled_task_request",
        "revived_room",
        "revived_task",
        "revived_task_request",
        "revived_invitation",
        "dm",
        "invitation",
        "invitation_message",
        "task",
    }


def test_wall_time_ids_and_credential_sources():
    sources = []
    credentials = []
    for filename, scope, call, _ in core_calls():
        name = ast.unparse(call.func).split(".")[-1]
        if name in {"uuid4", "now", "utcnow", "time", "time_ns", "_id_factory"}:
            sources.append((filename, scope, name))
        if name == "token_bytes":
            assert ast.unparse(call) == "token_bytes(32)"
            credentials.append(scope)
    assert sorted(sources) == sorted(
        [
            ("_room_changes.py", "random_id", "uuid4"),
            ("collaboration.py", "_session_now", "time"),
            ("collaboration.py", "_system_clock", "time"),
            ("collaboration.py", "_new_id", "_id_factory"),
        ]
    )
    for filename in ("collaboration.py", "_room_changes.py"):
        assert (
            "from secrets import token_bytes"
            in (CORE / filename).read_text(encoding="utf8").splitlines()
        )
    assert sorted(credentials) == sorted(
        [
            "__init__",
            "__init__",
            "_insert_account_session",
            "create_room_share",
            "invite_to_room",
            "initialize_room_changes",
            "rotate_generation",
        ]
    )


def test_native_ids_and_explicit_expiry_cutoff(tmp_path):
    path = tmp_path / "native.db"
    now = START
    db = Collaboration(path, {}, clock=lambda: now)
    password = secrets.token_urlsafe(32)
    db.create_account("alice", password)
    account = db.login("alice", password)["access_token"]
    token = secrets.token_urlsafe(32)
    member = db.enroll(
        account,
        harness_instance_id="fixture",
        session_key="lead",
        member_token=token,
        name="Lead",
        description="Contract peer",
    )
    room = db.create_room(token, "Team", "Rules", "Protocol")["room_id"]
    with closing(sqlite3.connect(path)) as conn:
        (membership,) = conn.execute(
            "SELECT membership_id FROM room_members"
        ).fetchone()
        (generation,) = conn.execute(
            "SELECT generation FROM server_sync_metadata"
        ).fetchone()
    for value in (room, member["member_id"]):
        assert UUID(value).version == 4 and str(UUID(value)) == value
    for value in (membership, generation):
        assert UUID(value).version == 4 and UUID(value).hex == value
    db.read_board(token, room)
    db.confirm_board(token, room, 1)
    db.send_message(token, room, "msg", "Retention cutoff")
    age = timedelta(hours=1)
    now += age
    assert db.expire_due(age, now=START).expired_messages == 0
    assert db.expire_due(age).expired_messages == 1
