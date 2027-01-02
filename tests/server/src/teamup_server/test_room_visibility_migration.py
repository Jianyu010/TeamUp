"""Upgrading a database from before room visibility (docs/modules/room-visibility.md#migration).

Two kinds of old database are used. The first tests load
``tests/fixtures/room_visibility/main_database.sql``, a dump of a database that the
release before this change wrote with its own code, together with the answers that
release gave. The later tests need data built on the spot, so they make a database with
the current code and undo exactly the version 20 step: the two list tables, their index
and the two ``rooms`` columns are dropped and the schema version is stamped 19.
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError

from tests._same_account import answered_no
from tests.fixtures.room_visibility import make_main_database as main_fixture

_PASSWORD = "a sufficiently long password"
_NEW_TABLES = ("room_visible_to", "room_visible_to_fences", "room_visible_to_decisions")
_NEW_COLUMNS = ("visible_to_enabled", "frozen_visible_to")


_opened: list[Collaboration] = []


def _open(*args, **options) -> Collaboration:
    """A Server on this database. The test closes it at the latest when it ends."""
    _opened.append(Collaboration(*args, **options))
    return _opened[-1]


def _close() -> None:
    while _opened:
        _opened.pop().close()


@pytest.fixture(autouse=True)
def _closed_afterwards():
    yield
    _close()


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _enroll(svc: Collaboration, key: str, name: str) -> dict[str, str]:
    token = token_urlsafe(32)
    profile = svc.enroll(
        key,
        harness_instance_id=f"h-{name}",
        session_key=f"s-{name}",
        member_token=token,
        name=name,
        description=f"{name} role",
    )
    return {"member_id": profile["member_id"], "token": token}


def _ack(svc: Collaboration, member: dict[str, str], room_id: str) -> None:
    svc.confirm_board(member["token"], room_id, svc.read_board(member["token"], room_id)["version"])


def _downgrade_to_19(db_path: Path) -> None:
    """Undo exactly the version 20 step, leaving the schema current main writes."""
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("DROP INDEX room_visible_to_by_owner")
        for table in _NEW_TABLES:
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            connection.execute(f"DROP TABLE {table}")
        for column in _NEW_COLUMNS:
            connection.execute(f"ALTER TABLE rooms DROP COLUMN {column}")
        connection.execute("PRAGMA user_version = 19")
        connection.commit()
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 19
        columns = {row[1] for row in connection.execute("PRAGMA table_info(rooms)")}
        assert not columns & set(_NEW_COLUMNS)
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert not tables & {*_NEW_TABLES, "room_visible_to_by_owner"}


def _answers(svc: Collaboration, members: dict[str, dict[str, str]], rooms: dict[str, str]) -> dict:
    """Everything a member can read about rooms, for exact before/after comparison."""
    seen: dict = {}
    for name, member in members.items():
        token = member["token"]
        mine: dict = {
            "rooms": svc.list_rooms(token, include_membership=True),
            "directory": svc.room_directory(token, None, 100),
            "archived": svc.list_archived_rooms(token, None, 100),
            "invitations": svc.list_my_invitations(token),
        }
        for label, room_id in rooms.items():
            for kind, read in (
                ("detail", lambda t, r: svc.room_detail(t, r)),
                ("messages", lambda t, r: svc.history(t, r, 0, 50)),
                ("children", lambda t, r: svc.list_child_rooms(t, r, None, 50)),
            ):
                try:
                    mine[f"{label}:{kind}"] = read(token, room_id)
                except CollaborationError as error:
                    mine[f"{label}:{kind}"] = ("error", error.code, error.reason)
        seen[name] = mine
    return seen


def _contains_key(value: object, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(item, key) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_key(item, key) for item in value)
    return False


def _old_database(tmp_path: Path) -> tuple[Path, _Clock, dict, dict, dict]:
    """A populated version 19 database, with the answers it gave before the downgrade."""
    clock = _Clock()
    db_path = tmp_path / "teamup.sqlite3"
    legacy_key = token_urlsafe(32)
    svc = _open(db_path, {"legacy-owner": legacy_key}, clock=clock)
    for user in ("alice", "bobby", "carol"):
        svc.create_account(user, _PASSWORD)
    sessions = {
        user: svc.login(user, _PASSWORD, purpose="enrollment")["access_token"]
        for user in ("alice", "bobby", "carol")
    }
    members = {
        "alice": _enroll(svc, sessions["alice"], "Alice"),
        "bobby": _enroll(svc, sessions["bobby"], "Bobby"),
        "carol": _enroll(svc, sessions["carol"], "Carol"),
        "legacy": _enroll(svc, legacy_key, "Legacy"),
    }
    alice, bobby, carol, legacy = (members[n] for n in ("alice", "bobby", "carol", "legacy"))

    public = svc.create_room(alice["token"], "Town square", "R", "P", "retained")["room_id"]
    _ack(svc, alice, public)
    for member in (bobby, legacy):
        svc.join_room(member["token"], public)
        _ack(svc, member, public)
    svc.send_message(alice["token"], public, "pub-1", "Hello everyone")
    svc.send_message(legacy["token"], public, "pub-2", "Hello from a member without an account")

    private = svc.create_room(
        alice["token"], "Board room", "R", "P", visibility="private",
        retention_choice="ordinary_backups",
    )["room_id"]
    _ack(svc, alice, private)
    svc.invite_to_room(alice["token"], private, bobby["member_id"], "inv-bobby")
    svc.join_room(bobby["token"], private)
    _ack(svc, bobby, private)
    svc.send_message(alice["token"], private, "priv-1", "Quarterly numbers")
    svc.invite_to_room(alice["token"], private, carol["member_id"], "inv-carol")  # stays pending

    child = svc.create_linked_room(
        alice["token"], public, "Side table", "R", "P", "retained", "child-1"
    )["room_id"]
    _ack(svc, alice, child)
    svc.send_message(alice["token"], child, "child-1", "Focused work")

    closed = svc.create_room(
        alice["token"], "Old deal", "R", "P", visibility="private",
        retention_choice="ordinary_backups",
    )["room_id"]
    _ack(svc, alice, closed)
    svc.send_message(alice["token"], closed, "closed-1", "Done")
    clock.advance(hours=1)
    svc.archive_room(alice["token"], closed)

    rooms = {"public": public, "private": private, "child": child, "closed": closed}
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM members AS m LEFT JOIN accounts AS a USING (owner_id) "
            "WHERE m.member_id = ? AND a.owner_id IS NULL",
            (legacy["member_id"],),
        ).fetchone()[0] == 1, "the legacy member must have no account row"
        assert connection.execute(
            "SELECT COUNT(*) FROM room_trusted_pool WHERE room_id = ?", (private,)
        ).fetchone()[0] >= 1
        assert connection.execute(
            "SELECT COUNT(*) FROM room_invitations WHERE room_id = ? AND status = 'pending'",
            (private,),
        ).fetchone()[0] == 1
    before = _answers(svc, members, rooms)
    # The comparison has substance: members read real rooms, and outsiders are refused.
    assert before["alice"]["private:detail"]["room_id"] == private
    assert len(before["bobby"]["private:messages"]["messages"]) >= 1
    assert before["carol"]["private:detail"] == ("error", "not_found", None)
    assert before["alice"]["public:children"]["rooms"][0]["room_id"] == child
    _close()
    _downgrade_to_19(db_path)
    return db_path, clock, members, rooms, before | {"_legacy_key": legacy_key}


def test_a_database_written_by_the_previous_release_answers_as_that_release_did(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "teamup.sqlite3"
    recorded = main_fixture.load(db_path)
    assert recorded["user_version"] == 19
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 19
        assert "visible_to_enabled" not in {
            row[1] for row in connection.execute("PRAGMA table_info(rooms)")
        }

    clock = _Clock()
    clock.now = datetime.fromisoformat(recorded["clock"])
    svc = _open(
        db_path, {"legacy-owner": main_fixture.LEGACY_KEY}, clock=clock,
        reconciliation_ledger_path=tmp_path / "reconciliation.jsonl",
    )
    members = {
        name: {"member_id": member_id, "token": main_fixture.member_token(name)}
        for name, member_id in recorded["members"].items()
    }

    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 20
        assert connection.execute("SELECT COUNT(*) FROM rooms WHERE visible_to_enabled").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM room_visible_to").fetchone()[0] == 0
    # Every answer the previous release gave is given again, key for key. A row of history now also
    # says that its sender isn't another session of the reader's account.
    expected = {
        name: {
            read: {**answer, "messages": answered_no(*answer["messages"])}
            if read.endswith(":messages") and isinstance(answer, dict) else answer
            for read, answer in mine.items()
        }
        for name, mine in recorded["answers"].items()
    }
    assert main_fixture.answers(svc, members, recorded["rooms"]) == expected
    assert recorded["answers"]["bobby"]["private:messages"]["messages"], "the fixture has content"
    assert not _contains_key(recorded["answers"], "visible_to_enabled")

    # And the upgraded database takes a hidden room that its old accounts obey.
    hidden = svc.create_room(
        members["alice"]["token"], "Hidden", "R", "P", visibility="private", visible_to=["bobby"],
    )["room_id"]
    assert hidden in {r["room_id"] for r in svc.room_directory(members["bobby"]["token"], None, 100)["rooms"]}
    for outsider in ("carol", "legacy"):
        assert hidden not in {
            r["room_id"] for r in svc.room_directory(members[outsider]["token"], None, 100)["rooms"]
        }
        with pytest.raises(CollaborationError) as refused:
            svc.join_room(members[outsider]["token"], hidden)
        assert refused.value.code == "not_found"


def test_upgrade_from_current_main_changes_no_answer_and_hides_no_room(tmp_path: Path) -> None:
    db_path, clock, members, rooms, before = _old_database(tmp_path)
    legacy_key = before.pop("_legacy_key")

    svc = _open(db_path, {"legacy-owner": legacy_key}, clock=clock)

    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 20
        assert connection.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == len(rooms)
        assert connection.execute(
            "SELECT COUNT(*) FROM rooms WHERE visible_to_enabled != 0"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM rooms WHERE frozen_visible_to IS NOT NULL"
        ).fetchone()[0] == 0
        for table in _NEW_TABLES:
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

    after = _answers(svc, members, rooms)
    assert after == before
    # Not one existing shape gained a field: an old Client reads what it read before.
    assert not _contains_key(after, "visible_to_enabled")
    assert not _contains_key(after, "visible_to")
    # The comparison is not empty: the private room is still listed for everyone, as before.
    assert rooms["private"] in {
        room["room_id"] for room in after["legacy"]["directory"]["rooms"]
    }
    assert after["carol"]["invitations"]["invitations"], "the pending invitation survived"


def test_upgrade_is_idempotent_and_survives_reopening(tmp_path: Path) -> None:
    db_path, clock, members, rooms, before = _old_database(tmp_path)
    legacy_key = before.pop("_legacy_key")

    def schema() -> list[tuple]:
        with closing(sqlite3.connect(db_path)) as connection:
            return connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()

    _open(db_path, {"legacy-owner": legacy_key}, clock=clock)
    _close()
    first = schema()
    svc = _open(db_path, {"legacy-owner": legacy_key}, clock=clock)
    assert schema() == first
    assert _answers(svc, members, rooms) == before

    _close()
    # A half-applied upgrade (columns present, version still 19) completes cleanly.
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA user_version = 19")
        connection.commit()
    svc = _open(db_path, {"legacy-owner": legacy_key}, clock=clock)
    assert schema() == first
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 20
    assert _answers(svc, members, rooms) == before


def test_hidden_room_works_on_an_upgraded_database(tmp_path: Path) -> None:
    db_path, clock, members, _rooms, before = _old_database(tmp_path)
    svc = _open(
        db_path, {"legacy-owner": before.pop("_legacy_key")}, clock=clock,
        reconciliation_ledger_path=tmp_path / "reconciliation.jsonl",
    )
    alice, bobby, carol, legacy = (members[n] for n in ("alice", "bobby", "carol", "legacy"))

    hidden = svc.create_room(
        alice["token"], "Launch plan", "R", "P", visibility="private",
        retention_choice="ordinary_backups", visible_to=["bobby"],
    )
    assert hidden["visible_to_enabled"] is True
    assert hidden["visible_to"] == ["alice", "bobby"]
    room_id = hidden["room_id"]

    def directory(member: dict[str, str]) -> set[str]:
        return {room["room_id"] for room in svc.room_directory(member["token"], None, 100)["rooms"]}

    assert room_id in directory(bobby)
    assert room_id not in directory(carol)
    # A member without an account never sees a hidden room.
    assert room_id not in directory(legacy)
    for outsider in (carol, legacy):
        with pytest.raises(CollaborationError) as refused:
            svc.join_room(outsider["token"], room_id)
        assert refused.value.code == "not_found"
    svc.join_room(bobby["token"], room_id)
    # The rooms that existed before the upgrade are untouched by the new room.
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM rooms WHERE visible_to_enabled = 1"
        ).fetchone()[0] == 1
        assert {row[0] for row in connection.execute("SELECT room_id FROM room_visible_to")} == {
            room_id
        }


def test_a_binary_refuses_a_database_one_version_above_what_it_supports(tmp_path: Path) -> None:
    """The rule that makes the previous release refuse an upgraded database.

    The previous release accepts versions up to 19 and this one writes 20. The same
    bound, one step up, is exercised here: this release refuses version 21 without
    touching the file, so a rollback needs the pre-upgrade backup.
    """
    db_path, clock, _members, _rooms, before = _old_database(tmp_path)
    keys = {"legacy-owner": before.pop("_legacy_key")}
    _open(db_path, keys, clock=clock)
    _close()
    with closing(sqlite3.connect(db_path)) as connection:
        supported = connection.execute("PRAGMA user_version").fetchone()[0]
        assert supported == 20
    newer = tmp_path / "newer.sqlite3"
    shutil.copy2(db_path, newer)
    with closing(sqlite3.connect(newer)) as connection:
        connection.execute(f"PRAGMA user_version = {supported + 1}")
        connection.commit()
        schema_before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()

    with pytest.raises(ValueError, match="Unsupported TeamUp database schema version"):
        Collaboration(newer, keys, clock=clock)

    with closing(sqlite3.connect(newer)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == supported + 1
        assert connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall() == schema_before
