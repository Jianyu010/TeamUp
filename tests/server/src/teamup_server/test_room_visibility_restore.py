"""Restoring a backup never brings back revoked room visibility.

See docs/modules/room-visibility.md#backup-restore.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_core import collaboration
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)

from tests.server.src.teamup_server.visibility_world import prepared_database

_PASSWORD = "a sufficiently long password"


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def _snapshot(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)


class _Deployment:
    """A live Server with a reconciliation ledger, and accounts alice (lead), bobby, carol."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.clock = _Clock()
        self.live_db = root / "live.db"
        self.ledger = root / "reconciliation.jsonl"
        database, accounts = prepared_database()
        self.live_db.write_bytes(database)
        self.svc = Collaboration(
            self.live_db, {}, clock=self.clock, reconciliation_ledger_path=self.ledger
        )
        self.sessions = {user: account.session for user, account in accounts.items()}
        self.owners = {user: account.owner_id for user, account in accounts.items()}
        self.lead = self.enroll("alice", "Lead")

    def enroll(self, user: str, name: str) -> dict[str, str]:
        token = token_urlsafe(32)
        profile = self.svc.enroll(
            self.sessions[user],
            harness_instance_id=f"h-{name}",
            session_key=f"s-{name}",
            member_token=token,
            name=name,
            description=f"{name} role",
        )
        return {"member_id": profile["member_id"], "token": token}

    def hidden_room(self, *visible_to: str) -> str:
        room_id = self.svc.create_room(
            self.lead["token"], "Launch plan", "R", "P", visibility="private",
            retention_choice="ordinary_backups", visible_to=list(visible_to),
        )["room_id"]
        self.ack(self.lead, room_id)
        return room_id

    def ack(self, member: dict[str, str], room_id: str, svc: Collaboration | None = None) -> None:
        svc = svc or self.svc
        svc.confirm_board(
            member["token"], room_id, svc.read_board(member["token"], room_id)["version"]
        )

    def backup(self, name: str = "backup.db") -> Path:
        target = self.root / name
        _snapshot(self.live_db, target)
        return target

    def restore(self, backup: Path, name: str = "restored.db") -> tuple[Collaboration, Path]:
        restored_db = self.root / name
        shutil.copy2(backup, restored_db)
        return Collaboration(restored_db, {}, clock=self.clock), restored_db

    def ledger_entries(self, kind: str) -> list[dict]:
        records = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        return [record for record in records if record.get("kind") == kind]


def _query(db_path: Path, sql: str, *parameters) -> list[tuple]:
    with closing(sqlite3.connect(db_path)) as connection:
        return connection.execute(sql, parameters).fetchall()


def _listed(db_path: Path, room_id: str) -> set[str]:
    return {
        row[0]
        for row in _query(
            db_path,
            "SELECT a.username FROM room_visible_to AS v JOIN accounts AS a USING (owner_id) "
            "WHERE v.room_id = ?",
            room_id,
        )
    }


def _directory(svc: Collaboration, member: dict[str, str]) -> set[str]:
    return {room["room_id"] for room in svc.room_directory(member["token"], None, 100)["rooms"]}


def _code(call) -> str:
    with pytest.raises(CollaborationError) as refused:
        call()
    return refused.value.code


def _revoked_after_snapshot(tmp_path: Path) -> tuple[_Deployment, str, Path, dict, dict]:
    """Bobby is listed, a member and has a pending invitation at the snapshot; then is revoked."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    bob_two = world.enroll("bobby", "Bob Two")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    world.svc.send_message(world.lead["token"], room_id, "m1", "The plan")
    world.svc.invite_to_room(world.lead["token"], room_id, bob_two["member_id"], "inv-bob-two")
    backup = world.backup()

    world.svc.leave_room(bob["token"], room_id)
    result = world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    assert result["visible_to"] == ["alice"]
    assert _code(lambda: world.svc.room_detail(bob["token"], room_id)) == "not_found"
    return world, room_id, backup, bob, bob_two


def test_restore_with_the_ledger_keeps_a_later_revoke(tmp_path: Path) -> None:
    world, room_id, backup, bob, bob_two = _revoked_after_snapshot(tmp_path)
    recorded = world.ledger_entries("visible_to_revoked")
    assert len(recorded) == 1
    assert recorded[0]["payload"]["room_id"] == room_id
    assert recorded[0]["payload"]["owner_id"] == world.owners["bobby"]

    restored, restored_db = world.restore(backup)
    # The snapshot alone would hand everything back.
    assert _listed(restored_db, room_id) == {"alice", "bobby"}
    assert _query(
        restored_db,
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?",
        room_id, bob["member_id"],
    ) == [(1,)]
    assert _query(
        restored_db,
        "SELECT status FROM room_invitations WHERE room_id = ? AND invitee_member_id = ?",
        room_id, bob_two["member_id"],
    ) == [("pending",)]

    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 1
    assert _listed(restored_db, room_id) == {"alice"}
    assert _query(
        restored_db,
        "SELECT COUNT(*) FROM room_members AS rm JOIN members AS m USING (member_id) "
        "WHERE rm.room_id = ? AND m.owner_id = ?",
        room_id, world.owners["bobby"],
    ) == [(0,)]
    assert _query(
        restored_db,
        "SELECT status FROM room_invitations WHERE room_id = ? AND invitee_member_id = ?",
        room_id, bob_two["member_id"],
    ) == [("revoked",)]
    assert _query(
        restored_db,
        "SELECT COUNT(*) FROM room_visible_to_fences WHERE room_id = ? AND owner_id = ?",
        room_id, world.owners["bobby"],
    ) == [(0,)]
    for member in (bob, bob_two):
        assert room_id not in _directory(restored, member)
        assert _code(lambda member=member: restored.room_detail(member["token"], room_id)) == "not_found"
        assert _code(lambda member=member: restored.join_room(member["token"], room_id)) == "not_found"
        assert _code(
            lambda member=member: restored.history(member["token"], room_id, 0, 50)
        ) == "not_found"
        assert all(
            room["room_id"] != room_id for room in restored.list_rooms(member["token"])
        )
    assert restored.list_my_invitations(bob_two["token"])["invitations"] == []
    # The room itself is intact for the account that stayed listed.
    assert restored.room_visible_to(world.lead["token"], room_id)["visible_to"] == ["alice"]
    assert [
        message["text"]
        for message in restored.history(world.lead["token"], room_id, 0, 50)["messages"]
        if message["text"] == "The plan"
    ] == ["The plan"]

    again = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
    assert again["applied_visibility_revocations"] == 0
    assert _listed(restored_db, room_id) == {"alice"}
    assert room_id not in _directory(restored, bob)


def test_restore_without_a_ledger_is_refused_when_a_hidden_room_exists(tmp_path: Path) -> None:
    world, room_id, backup, bob, _bob_two = _revoked_after_snapshot(tmp_path)
    restored, restored_db = world.restore(backup)

    def state() -> list:
        return [
            _query(restored_db, f"SELECT * FROM {table} ORDER BY 1, 2")
            for table in ("room_visible_to", "room_members", "room_invitations", "room_shares")
        ]

    untouched = state()
    with pytest.raises(ReconciliationLedgerError, match="holds a hidden room.*--ledger"):
        restored.reconcile_restored_database()
    with pytest.raises(ReconciliationLedgerError, match="holds a hidden room.*--ledger"):
        restored.reconcile_restored_database(ledger_path=None, require_ledger=False)
    # Nothing was promoted or half-applied.
    assert state() == untouched
    assert _query(restored_db, "SELECT COUNT(*) FROM reconciliation_attestations") == [(0,)]
    # Bobby's snapshot access is still there, which is exactly why promotion is refused.
    assert _listed(restored_db, room_id) == {"alice", "bobby"}
    assert bob["member_id"] in {
        row[0] for row in _query(
            restored_db, "SELECT member_id FROM room_members WHERE room_id = ?", room_id
        )
    }


def test_restore_without_a_ledger_still_works_when_no_room_is_hidden(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.svc.create_room(
        world.lead["token"], "Board room", "R", "P", visibility="private",
        retention_choice="ordinary_backups",
    )["room_id"]
    world.ack(world.lead, room_id)
    public = world.svc.create_room(world.lead["token"], "Town square", "R", "P")["room_id"]
    backup = world.backup()

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database()

    assert summary["applied_visibility_revocations"] == 0
    assert summary["ledger_entries_applied"] == 0
    assert {room["room_id"] for room in restored.list_rooms(world.lead["token"])} == {
        room_id, public,
    }
    assert _query(restored_db, "SELECT COUNT(*) FROM rooms WHERE visible_to_enabled = 1") == [(0,)]


def test_a_purged_hidden_room_alone_does_not_demand_a_ledger(tmp_path: Path) -> None:
    """Only a hidden room that still holds a list blocks a ledger-less restore."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room()
    world.clock.advance(hours=1)
    world.svc.archive_room(world.lead["token"], room_id)
    world.clock.advance(hours=25)
    world.svc.sweep_private_rooms()
    assert _query(world.live_db, "SELECT purged_at IS NOT NULL FROM rooms WHERE room_id = ?", room_id) == [(1,)]
    assert _listed(world.live_db, room_id) == set()
    backup = world.backup()

    restored, _restored_db = world.restore(backup)
    assert restored.reconcile_restored_database()["applied_visibility_revocations"] == 0


def test_replayed_closure_freezes_the_list_without_an_account_revoked_before_it(
    tmp_path: Path,
) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    bob = world.enroll("bobby", "Bob")
    carol = world.enroll("carol", "Carol")
    world.svc.join_room(carol["token"], room_id)
    world.ack(carol, room_id)
    backup = world.backup()

    # After the snapshot: bobby is revoked, then the room is closed.
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    world.clock.advance(hours=1)
    world.svc.archive_room(world.lead["token"], room_id)
    closed = [
        entry for entry in world.ledger_entries("private_room_closed")
        if entry["payload"]["room_id"] == room_id
    ]
    assert len(closed) == 1
    assert sorted(closed[0]["payload"]["frozen_visible_to"]) == sorted(
        [world.owners["alice"], world.owners["carol"]]
    )
    live_frozen = json.loads(
        _query(world.live_db, "SELECT frozen_visible_to FROM rooms WHERE room_id = ?", room_id)[0][0]
    )
    assert sorted(live_frozen) == sorted([world.owners["alice"], world.owners["carol"]])

    restored, restored_db = world.restore(backup)
    assert _listed(restored_db, room_id) == {"alice", "bobby", "carol"}
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 1
    assert summary["applied_private_closures"] == 1
    archived, frozen = _query(
        restored_db,
        "SELECT archived_at IS NOT NULL, frozen_visible_to FROM rooms WHERE room_id = ?",
        room_id,
    )[0]
    assert archived == 1
    assert sorted(json.loads(frozen)) == sorted([world.owners["alice"], world.owners["carol"]])
    assert world.owners["bobby"] not in json.loads(frozen)
    # The closed room is served to the accounts that were listed at closure, not to bobby.
    assert room_id in {
        room["room_id"]
        for room in restored.list_archived_rooms(carol["token"], None, 100)["rooms"]
    }
    assert room_id not in {
        room["room_id"]
        for room in restored.list_archived_rooms(bob["token"], None, 100)["rooms"]
    }
    assert all(
        notice["room_id"] != room_id for notice in restored.room_notices(bob["token"])["notices"]
    )
    assert any(
        notice["room_id"] == room_id and notice["kind"] == "private_room_closed"
        for notice in restored.room_notices(carol["token"])["notices"]
    )


def test_a_grant_made_after_the_snapshot_is_lost_and_fails_closed(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    carol = world.enroll("carol", "Carol")
    # A revoke from before the snapshot: the ledger exists and replaying it changes nothing.
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    backup = world.backup()

    world.svc.grant_room_visibility(world.lead["token"], room_id, "carol")
    world.svc.join_room(carol["token"], room_id)
    assert _listed(world.live_db, room_id) == {"alice", "carol"}

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 0
    assert _listed(restored_db, room_id) == {"alice"}
    assert room_id not in _directory(restored, carol)
    assert _code(lambda: restored.join_room(carol["token"], room_id)) == "not_found"
    assert _code(lambda: restored.room_detail(carol["token"], room_id)) == "not_found"
    # Granting again by hand is all it takes, on the Server started with its ledger.
    restored.close()
    restored = Collaboration(
        restored_db, {}, clock=world.clock, reconciliation_ledger_path=world.ledger
    )
    restored.grant_room_visibility(world.lead["token"], room_id, "carol")
    restored.join_room(carol["token"], room_id)


def _membership(db_path: Path, room_id: str, member: dict[str, str]) -> str:
    ((membership_id,),) = _query(
        db_path, "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        room_id, member["member_id"],
    )
    return membership_id


def _roles(db_path: Path, room_id: str) -> tuple:
    """What one room's leadership row says: who leads, who led before it, the deputy and
    its source, the emergency deputy, the recorded acting leader and the epoch."""
    return _query(
        db_path,
        """
        SELECT leader_member_id, previous_member_id, deputy_member_id, deputy_source,
            emergency_member_id, acting_member_id, leadership_epoch
        FROM room_leadership WHERE room_id = ?
        """,
        room_id,
    )[0]


def _members(db_path: Path, room_id: str) -> set[str]:
    return {row[0] for row in _query(db_path, "SELECT member_id FROM room_members WHERE room_id = ?", room_id)}


def _fenced(db_path: Path) -> set[str]:
    return {
        row[0] for row in _query(
            db_path,
            "SELECT a.username FROM room_visible_to_fences AS f JOIN accounts AS a USING (owner_id)",
        )
    }


def test_a_removal_fence_set_after_the_snapshot_is_put_back(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    bob_two = world.enroll("bobby", "Bob Two")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    world.svc.invite_to_room(world.lead["token"], room_id, bob_two["member_id"], "inv-bob-two")
    backup = world.backup()

    world.svc.remove_room_member(
        world.lead["token"], room_id, bob["member_id"], _membership(world.live_db, room_id, bob)
    )
    assert len(world.ledger_entries("visible_to_fenced")) == 1
    # A lift made after the snapshot is not recorded and is not replayed.
    world.svc.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    assert _fenced(world.live_db) == set()

    restored, restored_db = world.restore(backup)
    assert _fenced(restored_db) == set()
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_fences"] == 1
    assert _fenced(restored_db) == {"bobby"}
    assert _listed(restored_db, room_id) == {"alice", "bobby"}
    # The removed member is out, and neither it nor a sibling walks back in, not even on
    # the invitation the snapshot still held.
    assert _query(restored_db, "SELECT COUNT(*) FROM room_members WHERE member_id = ?", bob["member_id"]) == [(0,)]
    for member in (bob, bob_two):
        assert _code(lambda member=member: restored.join_room(member["token"], room_id)) == "forbidden"
    assert _query(
        restored_db, "SELECT status FROM room_invitations WHERE invitee_member_id = ?", bob_two["member_id"]
    ) == [("revoked",)]
    again = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
    assert again["applied_visibility_fences"] == 0


def test_a_fence_lifted_before_the_snapshot_is_not_put_back_and_a_revoke_lifts_none(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    bob = world.enroll("bobby", "Bob")
    carol = world.enroll("carol", "Carol")
    for member in (bob, carol):
        world.svc.join_room(member["token"], room_id)
        world.ack(member, room_id)
    # Bobby: fenced, then lifted by a human. Carol: fenced, then revoked and granted
    # again by the leader agent, which lists her account and leaves the fence.
    for member in (bob, carol):
        world.svc.remove_room_member(
            world.lead["token"], room_id, member["member_id"],
            _membership(world.live_db, room_id, member),
        )
    # The clock never moves: every decision carries the same time, so only the ledger
    # sequence numbers recorded with them can tell which came first.
    world.svc.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "carol")
    world.svc.grant_room_visibility(world.lead["token"], room_id, "carol")
    times = {entry["recorded_at"] for entry in world.ledger_entries("visible_to_fenced")}
    times |= {entry["recorded_at"] for entry in world.ledger_entries("visible_to_revoked")}
    assert len(times) == 1
    assert _query(
        world.live_db,
        "SELECT json_extract(detail, '$.ledger_seq') FROM room_log "
        "WHERE kind IN ('visible_to_fenced', 'visible_to_revoked') ORDER BY 1",
    ) == [(entry["seq"],) for entry in sorted(
        world.ledger_entries("visible_to_fenced") + world.ledger_entries("visible_to_revoked"),
        key=lambda entry: entry["seq"],
    )]
    assert _fenced(world.live_db) == {"carol"}
    backup = world.backup()

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_fences"] == 0
    assert summary["applied_visibility_revocations"] == 0
    assert _fenced(restored_db) == {"carol"}
    assert _listed(restored_db, room_id) == {"alice", "bobby", "carol"}
    restored.join_room(bob["token"], room_id)
    assert _code(lambda: restored.join_room(carol["token"], room_id)) == "forbidden"


def test_a_fence_and_a_revoke_after_the_snapshot_are_both_put_back(tmp_path: Path) -> None:
    """Replaying a revoke does not undo the fence replayed before it."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    bob_two = world.enroll("bobby", "Bob Two")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    backup = world.backup()

    world.svc.remove_room_member(
        world.lead["token"], room_id, bob["member_id"], _membership(world.live_db, room_id, bob)
    )
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    assert _fenced(world.live_db) == {"bobby"}

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert (summary["applied_visibility_fences"], summary["applied_visibility_revocations"]) == (1, 1)
    assert _listed(restored_db, room_id) == {"alice"}
    assert _fenced(restored_db) == {"bobby"}
    again = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
    assert (again["applied_visibility_fences"], again["applied_visibility_revocations"]) == (0, 0)
    # The leader agent lists the account again on the restored Server: still held out.
    restored = Collaboration(restored_db, {}, reconciliation_ledger_path=world.ledger)
    restored.grant_room_visibility(world.lead["token"], room_id, "bobby")
    assert _listed(restored_db, room_id) == {"alice", "bobby"}
    for member in (bob, bob_two):
        assert _code(lambda member=member: restored.join_room(member["token"], room_id)) == "forbidden"


def test_an_archive_export_says_a_room_was_hidden_and_names_no_account(tmp_path: Path) -> None:
    clock = _Clock()
    archive_dir = tmp_path / "archive"
    svc = Collaboration(
        tmp_path / "teamup.db", {}, clock=clock, private_archive_dir=archive_dir,
        private_archive_destination="vault", reconciliation_ledger_path=tmp_path / "ledger.jsonl",
    )
    for user in ("alice", "bobby"):
        svc.create_account(user, _PASSWORD)
    session = svc.login("alice", _PASSWORD, purpose="enrollment")["access_token"]
    token = token_urlsafe(32)
    member_id = svc.enroll(
        session, harness_instance_id="h", session_key="s", member_token=token,
        name="Lead", description="Lead role",
    )["member_id"]
    owners = [row["owner_id"] for row in svc.list_accounts()]

    def opted_in_room(**extra) -> str:
        policy = svc.private_retention_policy(token)
        approval = svc.approve_private_retention(session, member_id, policy["policy_digest"])
        room_id = svc.create_room(
            token, "Launch plan", "R", "P", visibility="private",
            retention_choice="indefinite_archive", retention_approval_id=approval["approval_id"],
            **extra,
        )["room_id"]
        svc.confirm_board(token, room_id, svc.read_board(token, room_id)["version"])
        svc.archive_room(token, room_id)
        return room_id

    hidden = json.loads((archive_dir / f"{opted_in_room(visible_to=['bobby'])}.json").read_text("utf-8"))
    ordinary_text = (archive_dir / f"{opted_in_room()}.json").read_text("utf-8")

    assert hidden["visible_to_enabled"] is True
    assert "visible_to" not in hidden
    exported = json.dumps(hidden)
    assert "bobby" not in exported
    assert not any(owner in exported for owner in owners)
    # An ordinary private room's export gains nothing.
    assert "visible_to" not in ordinary_text


# --- The record of applied decisions: digest, never pruned, written on replay -------------


def _reopen(world: _Deployment, db_path: Path, ledger: Path | None = None) -> Collaboration:
    return Collaboration(
        db_path, {}, clock=world.clock, reconciliation_ledger_path=ledger or world.ledger
    )


def test_a_replayed_revoke_is_recorded_so_a_later_restore_keeps_a_later_grant(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    first_backup = world.backup("first.db")
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "carol")

    # First restore: the revoke is replayed. The restored Server then runs on.
    restored, restored_db = world.restore(first_backup, "restored-1.db")
    assert restored.reconcile_restored_database(
        ledger_path=world.ledger, require_ledger=True
    )["applied_visibility_revocations"] == 1
    running = _reopen(world, restored_db)
    running.grant_room_visibility_as_account(world.sessions["alice"], room_id, "carol")
    assert _listed(restored_db, room_id) == {"alice", "bobby", "carol"}

    # Second restore, from a backup of that Server: the old revoke is not applied again.
    second_backup = tmp_path / "second.db"
    _snapshot(restored_db, second_backup)
    again, again_db = world.restore(second_backup, "restored-2.db")
    summary = again.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 0
    assert _listed(again_db, room_id) == {"alice", "bobby", "carol"}


def test_a_replayed_fence_is_recorded_so_a_later_restore_keeps_a_later_lift(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    first_backup = world.backup("first.db")
    world.svc.remove_room_member(
        world.lead["token"], room_id, bob["member_id"], _membership(world.live_db, room_id, bob)
    )

    restored, restored_db = world.restore(first_backup, "restored-1.db")
    assert restored.reconcile_restored_database(
        ledger_path=world.ledger, require_ledger=True
    )["applied_visibility_fences"] == 1
    running = _reopen(world, restored_db)
    running.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    assert _fenced(restored_db) == set()

    second_backup = tmp_path / "second.db"
    _snapshot(restored_db, second_backup)
    again, again_db = world.restore(second_backup, "restored-2.db")
    summary = again.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_fences"] == 0
    assert _fenced(again_db) == set()
    again.join_room(bob["token"], room_id)


def test_pruning_the_room_log_does_not_make_a_restore_apply_an_old_revoke_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import teamup_core.collaboration as core

    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    # Revoked, then granted again by a human, joined and trusted: all before the backup.
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    world.svc.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    # The room log is pruned down to its newest entries; the revoke's entry goes.
    monkeypatch.setattr(core, "_ROOM_LOG_KEEP", 1)
    while world.svc.prune_room_log():
        pass
    assert _query(
        world.live_db, "SELECT COUNT(*) FROM room_log WHERE room_id = ? AND kind = 'visible_to_revoked'",
        room_id,
    ) == [(0,)]
    backup = world.backup()

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 0
    assert _listed(restored_db, room_id) == {"alice", "bobby"}
    assert _query(
        restored_db, "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?",
        room_id, bob["member_id"],
    ) == [(1,)]


def test_a_replaced_ledger_file_is_refused_at_start_and_at_restore(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    untouched = world.backup("untouched.db")  # the same deployment, before any decision
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")  # ledger line 2
    world.svc.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    original = world.ledger.read_bytes()
    backup = world.backup()
    needs_original = "holds hidden-room decisions .* that the reconciliation ledger does not contain"

    # A fresh file in its place, and a file cut back to nothing: the Server will not start.
    for replacement in (None, b""):
        world.ledger.unlink()
        if replacement is not None:
            world.ledger.write_bytes(replacement)
        with pytest.raises(ReconciliationLedgerError, match=needs_original):
            _reopen(world, world.live_db)
        world.ledger.write_bytes(original)

    # Another ledger of the same deployment whose line 2 is a different decision: the
    # sequence number matches, the entry does not. The restore refuses instead of
    # taking carol's revoke for the one it already applied.
    fork_db, fork_ledger = tmp_path / "fork.db", tmp_path / "fork.jsonl"
    shutil.copy2(untouched, fork_db)
    fork_ledger.write_bytes(original.splitlines(keepends=True)[0])  # the room's first entry
    fork = _reopen(world, fork_db, fork_ledger)
    fork.revoke_room_visibility(world.sessions["alice"], room_id, "carol")
    assert json.loads(fork_ledger.read_text().splitlines()[1])["seq"] == 2
    restored, restored_db = world.restore(backup)
    before = restored_db.read_bytes()
    for wrong in (fork_ledger, tmp_path / "empty.jsonl"):
        wrong.touch()
        with pytest.raises(ReconciliationLedgerError):
            restored.reconcile_restored_database(ledger_path=wrong, require_ledger=True)
    assert _listed(restored_db, room_id) == {"alice", "bobby", "carol"}
    assert restored_db.read_bytes() == before

    # With the right file everything works as before.
    _reopen(world, world.live_db)
    assert restored.reconcile_restored_database(
        ledger_path=world.ledger, require_ledger=True
    )["applied_visibility_revocations"] == 0


def test_a_database_without_hidden_room_decisions_starts_with_any_ledger_state(tmp_path: Path) -> None:
    """The start-up check concerns only databases that hold a decision about a hidden room."""
    world = _Deployment(tmp_path)
    world.svc.create_room(
        world.lead["token"], "Plain plan", "R", "P", visibility="private",
        retention_choice="ordinary_backups",
    )
    assert not world.ledger.exists()  # and nothing was written for a room without a list
    _reopen(world, world.live_db)
    world.ledger.touch()
    _reopen(world, world.live_db)


def test_of_two_revokes_only_the_one_made_after_the_snapshot_is_applied(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    # Inside the snapshot: bobby revoked and granted again. After it: carol revoked.
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    world.svc.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    backup = world.backup()
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "carol")
    assert len(world.ledger_entries("visible_to_revoked")) == 2

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 1
    assert _listed(restored_db, room_id) == {"alice", "bobby"}


def test_of_two_fences_only_the_one_set_after_the_snapshot_is_applied(tmp_path: Path) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    bob, carol = world.enroll("bobby", "Bob"), world.enroll("carol", "Carol")
    for member in (bob, carol):
        world.svc.join_room(member["token"], room_id)
        world.ack(member, room_id)

    def remove(member: dict[str, str]) -> None:
        world.svc.remove_room_member(
            world.lead["token"], room_id, member["member_id"],
            _membership(world.live_db, room_id, member),
        )

    # Inside the snapshot: bobby fenced, and the fence lifted. After it: carol fenced.
    remove(bob)
    world.svc.grant_room_visibility_as_account(world.sessions["alice"], room_id, "bobby")
    backup = world.backup()
    remove(carol)
    assert len(world.ledger_entries("visible_to_fenced")) == 2

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert summary["applied_visibility_fences"] == 1
    assert _fenced(restored_db) == {"carol"}


def test_a_replayed_revoke_ends_the_memberships_and_the_trust_the_snapshot_still_holds(
    tmp_path: Path,
) -> None:
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    pool = world.svc.room_trusted_pool(world.lead["token"], room_id)
    world.svc.update_trusted_pool_directly(
        world.sessions["alice"], room_id, pool["policy_revision"], [world.owners["bobby"]], [],
    )
    child_id = world.svc.create_linked_room(
        world.lead["token"], room_id, "Side room", "R", "P", "since_joining", "side-1",
    )["room_id"]
    world.ack(world.lead, child_id)
    world.svc.join_room(bob["token"], child_id)
    backup = world.backup()

    # A ledger that holds the revoke alone: on a live Server the member leaves first and
    # that departure has an entry of its own, which would end the membership before the
    # revoke is replayed. The revoke must be enough by itself.
    alone = _ledger_with_one_entry(world, "visible_to_revoked", room_id, "bobby")

    restored, restored_db = world.restore(backup)
    trusted = "SELECT COUNT(*) FROM room_trusted_pool WHERE room_id = ? AND owner_id = ?"
    inside = "SELECT COUNT(*) FROM room_members WHERE member_id = ? AND room_id IN (?, ?)"
    assert _query(restored_db, trusted, room_id, world.owners["bobby"]) == [(1,)]
    assert _query(restored_db, inside, bob["member_id"], room_id, child_id) == [(2,)]
    summary = restored.reconcile_restored_database(ledger_path=alone, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 1
    assert _listed(restored_db, room_id) == {"alice"}
    assert _query(restored_db, inside, bob["member_id"], room_id, child_id) == [(0,)]
    assert _query(restored_db, trusted, room_id, world.owners["bobby"]) == [(0,)]


def test_a_revoke_committed_while_a_second_server_starts_does_not_stop_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment = _Deployment(tmp_path)
    room_id = deployment.hidden_room("bobby", "carol")
    deployment.svc.revoke_room_visibility(deployment.sessions["alice"], room_id, "carol")
    read_ledger = collaboration.load_and_verify_ledger
    revoked = []

    def read_then_revoke(path: Path, **options):
        entries = read_ledger(path, **options)
        if not revoked:
            revoked.append(deployment.svc.revoke_room_visibility(
                deployment.sessions["alice"], room_id, "bobby"
            ))
        return entries

    # The first Server revokes right after the starting one has read the ledger.
    monkeypatch.setattr(collaboration, "load_and_verify_ledger", read_then_revoke)
    second = Collaboration(
        deployment.live_db, {}, clock=deployment.clock, reconciliation_ledger_path=deployment.ledger
    )

    assert revoked and _listed(deployment.live_db, room_id) == {"alice"}
    assert room_id in _directory(second, deployment.enroll("alice", "Another"))


def test_a_restore_records_no_decision_for_a_purged_room(tmp_path: Path) -> None:
    deployment = _Deployment(tmp_path)
    room_id = deployment.hidden_room("bobby")
    bob = deployment.enroll("bobby", "Bob")
    deployment.svc.join_room(bob["token"], room_id)
    deployment.svc.remove_room_member(
        deployment.lead["token"], room_id, bob["member_id"],
        _query(
            deployment.live_db,
            "SELECT membership_id FROM room_members WHERE member_id = ?", bob["member_id"],
        )[0][0],
    )
    deployment.svc.revoke_room_visibility(deployment.sessions["alice"], room_id, "bobby")
    assert len(_query(deployment.live_db, "SELECT 1 FROM room_visible_to_decisions")) == 3
    deployment.svc.archive_room(deployment.lead["token"], room_id)
    deployment.clock.advance(hours=25)
    deployment.svc.sweep_private_rooms()
    assert _query(deployment.live_db, "SELECT digest FROM room_visible_to_decisions") == []

    restored, restored_db = deployment.restore(deployment.backup())
    restored.reconcile_restored_database(ledger_path=deployment.ledger, require_ledger=True)

    assert _query(restored_db, "SELECT digest FROM room_visible_to_decisions") == []
    # The ledger still holds the fence. A replay must not put it on the tombstone.
    assert [entry["payload"]["room_id"] for entry in deployment.ledger_entries("visible_to_fenced")] == [room_id]
    assert _query(restored_db, "SELECT * FROM room_visible_to_fences") == []


def _ledger_with_one_entry(world: _Deployment, kind: str, room_id: str, username: str) -> Path:
    """A verified ledger of this deployment that holds the room's first entry and one decision about it."""
    path = world.root / f"{kind}-only.jsonl"
    path.write_bytes(world.ledger.read_bytes().splitlines(keepends=True)[0])
    ((deployment_id,),) = _query(world.live_db, "SELECT deployment_id FROM deployment_identity")
    at = "2026-12-12T12:00:00Z"
    field = {"visible_to_revoked": "revoked_at", "visible_to_fenced": "fenced_at"}[kind]
    ReconciliationLedger(path, deployment_id).append(
        kind, {"room_id": room_id, "owner_id": world.owners[username], field: at}, at
    )
    return path


@pytest.mark.parametrize("kind", ["visible_to_revoked", "visible_to_fenced"])
def test_a_replayed_decision_revokes_the_pending_invitations_by_itself(tmp_path: Path, kind: str) -> None:
    """On a live Server other entries end them too, which must not be what this rests on."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    child_id = world.svc.create_linked_room(
        world.lead["token"], room_id, "Side room", "R", "P", "since_joining", "side-1",
    )["room_id"]
    world.ack(world.lead, child_id)
    bob, carol = world.enroll("bobby", "Bob"), world.enroll("carol", "Carol")
    for target in (room_id, child_id):
        for member in (bob, carol):
            world.svc.invite_to_room(
                world.lead["token"], target, member["member_id"], f"{target}-{member['member_id']}"
            )
    pending = (
        "SELECT invitee_member_id, room_id FROM room_invitations WHERE status = 'pending' ORDER BY 1, 2"
    )
    assert len(_query(world.live_db, pending)) == 4

    restored, restored_db = world.restore(world.backup())
    restored.reconcile_restored_database(
        ledger_path=_ledger_with_one_entry(world, kind, room_id, "bobby"), require_ledger=True
    )

    assert _query(restored_db, pending) == sorted(
        (carol["member_id"], target) for target in (room_id, child_id)
    )


def test_a_replayed_revoke_deletes_the_accounts_closed_room_notices(tmp_path: Path) -> None:
    """A later grant must not bring back a notice that the live revoke had deleted."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby", "carol")
    bob, carol = world.enroll("bobby", "Bob"), world.enroll("carol", "Carol")
    child_id = world.svc.create_linked_room(
        world.lead["token"], room_id, "Side room", "R", "P", "since_joining", "side-1",
    )["room_id"]
    world.ack(world.lead, child_id)
    for member in (bob, carol):
        world.svc.join_room(member["token"], child_id)
    world.svc.archive_room(world.lead["token"], child_id)
    holders = "SELECT member_id FROM room_control_notices WHERE kind = 'private_room_closed' AND member_id IN (?, ?)"
    both = (bob["member_id"], carol["member_id"])
    backup = world.backup()
    world.svc.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")

    restored, restored_db = world.restore(backup)
    assert {row[0] for row in _query(restored_db, holders, *both)} == set(both)
    restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    assert _query(restored_db, holders, *both) == [(carol["member_id"],)]
    restored = Collaboration(restored_db, {}, reconciliation_ledger_path=world.ledger)
    restored.grant_room_visibility(world.lead["token"], room_id, "bobby")
    assert _query(restored_db, holders, *both) == [(carol["member_id"],)]


def test_a_replayed_revoke_does_not_leave_a_removed_leader_named(tmp_path: Path) -> None:
    """The revoke ends the membership of the account's members, its leader included."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    pool = world.svc.room_trusted_pool(world.lead["token"], room_id)
    world.svc.update_trusted_pool_directly(
        world.sessions["alice"], room_id, pool["policy_revision"], [world.owners["bobby"]], []
    )
    world.svc.record_leadership_heartbeat(bob["token"])
    world.svc.record_leadership_heartbeat(world.lead["token"])
    epoch = world.svc.room_leadership_candidates(world.lead["token"], room_id)["leadership_epoch"]
    world.svc.handoff_room_leadership(
        world.lead["token"], room_id, epoch, "choose",
        member_id=bob["member_id"], membership_id=_membership(world.live_db, room_id, bob),
    )
    assert _roles(world.live_db, room_id)[0] == bob["member_id"]
    backup = world.backup()
    # On a live Server the revoke is refused while the account has members, so the ledger
    # holds the revoke alone: it has to end the leader's membership by itself.
    alone = _ledger_with_one_entry(world, "visible_to_revoked", room_id, "bobby")

    # The live removal of the same leader, to compare the two states.
    world.svc.leave_room(bob["token"], room_id)
    live = _roles(world.live_db, room_id)
    assert live[0] == world.lead["member_id"]

    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=alone, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 1
    assert bob["member_id"] not in _members(restored_db, room_id)
    assert _roles(restored_db, room_id)[0] in _members(restored_db, room_id) | {None}
    assert _roles(restored_db, room_id) == live


def test_a_replayed_revoke_leaves_an_archived_room_alone(tmp_path: Path) -> None:
    """The live succession skips an archived room, and so does the replay of a revoke.

    A live Server refuses the revoke on an archived room, so the entry comes from another
    history in which the room is still open. The snapshot holds the archived room with the
    revoked account's member leading it; the replay must not write a leadership line into it.
    """
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    pool = world.svc.room_trusted_pool(world.lead["token"], room_id)
    world.svc.update_trusted_pool_directly(
        world.sessions["alice"], room_id, pool["policy_revision"], [world.owners["bobby"]], []
    )
    world.svc.record_leadership_heartbeat(bob["token"])
    world.svc.record_leadership_heartbeat(world.lead["token"])
    epoch = world.svc.room_leadership_candidates(world.lead["token"], room_id)["leadership_epoch"]
    world.svc.handoff_room_leadership(
        world.lead["token"], room_id, epoch, "choose",
        member_id=bob["member_id"], membership_id=_membership(world.live_db, room_id, bob),
    )
    open_backup = world.backup("open.db")
    world.svc.archive_room(bob["token"], room_id)
    archived_backup = world.backup("archived.db")

    # The other history: bobby leaves without an entry of his own, and his account is
    # taken off the list while the room is open.
    other_db = tmp_path / "other.db"
    shutil.copy2(open_backup, other_db)
    Collaboration(other_db, {}, clock=world.clock).leave_room(bob["token"], room_id)
    other = Collaboration(other_db, {}, clock=world.clock, reconciliation_ledger_path=world.ledger)
    other.update_trusted_pool_directly(
        world.sessions["alice"], room_id,
        _query(other_db, "SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)[0][0],
        [], [world.owners["bobby"]],
    )
    other.revoke_room_visibility(world.sessions["alice"], room_id, "bobby")
    assert len(world.ledger_entries("visible_to_revoked")) == 1

    def state(db_path: Path) -> tuple:
        return (
            _query(db_path, "SELECT COUNT(*) FROM messages WHERE room_id = ?", room_id)[0][0],
            _query(db_path, "SELECT COUNT(*) FROM room_log WHERE room_id = ?", room_id)[0][0],
            _query(db_path, "SELECT COUNT(*) FROM inbox_events")[0][0],
            _query(
                db_path,
                "SELECT leader_member_id, leadership_epoch FROM room_leadership WHERE room_id = ?",
                room_id,
            )[0],
        )

    before = state(archived_backup)
    restored, restored_db = world.restore(archived_backup)
    summary = restored.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)

    # The revoke is applied; only the leadership line is not written into the archived room.
    assert summary["applied_visibility_revocations"] == 1
    assert bob["member_id"] not in _members(restored_db, room_id)
    assert state(restored_db) == before


def test_the_replayed_revoke_hands_the_leader_on_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the final sweep out of the way, the replay's own hand-over puts the room right."""
    world = _Deployment(tmp_path)
    room_id = world.hidden_room("bobby")
    bob = world.enroll("bobby", "Bob")
    world.svc.join_room(bob["token"], room_id)
    world.ack(bob, room_id)
    pool = world.svc.room_trusted_pool(world.lead["token"], room_id)
    world.svc.update_trusted_pool_directly(
        world.sessions["alice"], room_id, pool["policy_revision"], [world.owners["bobby"]], []
    )
    world.svc.record_leadership_heartbeat(bob["token"])
    world.svc.record_leadership_heartbeat(world.lead["token"])
    epoch = world.svc.room_leadership_candidates(world.lead["token"], room_id)["leadership_epoch"]
    world.svc.handoff_room_leadership(
        world.lead["token"], room_id, epoch, "choose",
        member_id=bob["member_id"], membership_id=_membership(world.live_db, room_id, bob),
    )
    backup = world.backup()
    alone = _ledger_with_one_entry(world, "visible_to_revoked", room_id, "bobby")
    world.svc.leave_room(bob["token"], room_id)
    live = _roles(world.live_db, room_id)
    assert live[0] == world.lead["member_id"]

    monkeypatch.setattr(Collaboration, "_repair_room_leadership", lambda *arguments, **fields: None)
    restored, restored_db = world.restore(backup)
    summary = restored.reconcile_restored_database(ledger_path=alone, require_ledger=True)

    assert summary["applied_visibility_revocations"] == 1
    assert bob["member_id"] not in _members(restored_db, room_id)
    assert _roles(restored_db, room_id)[0] in _members(restored_db, room_id) | {None}
    assert _roles(restored_db, room_id) == live
