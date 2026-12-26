"""Tests for out-of-band reconciliation ledger and restore promotion gate (#316)."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def _snapshot_sqlite(src: Path, dst: Path) -> None:
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def _enroll(svc: Collaboration, enroll_tok: str, name: str) -> dict[str, str]:
    tok = token_urlsafe(32)
    prof = svc.enroll(
        enroll_tok,
        harness_instance_id=f"h-{name}",
        session_key=f"s-{name}",
        member_token=tok,
        name=name,
        description=f"{name} role",
    )
    return {"member_id": prof["member_id"], "token": tok}


def test_restore_reconciliation_preserves_post_snapshot_decisions_and_blocks_incomplete_ledger(
    tmp_path: Path,
) -> None:
    clock = _Clock(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC))
    live_db = tmp_path / "live.db"
    ledger = tmp_path / "reconciliation.jsonl"
    svc = Collaboration(live_db, {}, clock=clock, reconciliation_ledger_path=ledger)

    for user in ("alice", "bob", "carol", "dave"):
        svc.create_account(user, "a sufficiently long password")
    alice_e = svc.login("alice", "a sufficiently long password", purpose="enrollment")["access_token"]
    bob_e = svc.login("bob", "a sufficiently long password", purpose="enrollment")["access_token"]
    carol_e = svc.login("carol", "a sufficiently long password", purpose="enrollment")["access_token"]
    dave_e = svc.login("dave", "a sufficiently long password", purpose="enrollment")["access_token"]

    alice = _enroll(svc, alice_e, "Alice")
    bob = _enroll(svc, bob_e, "Bob")
    carol = _enroll(svc, carol_e, "Carol")
    dave = _enroll(svc, dave_e, "Dave")

    # Active private room + active public room + pending invitation to Dave.
    priv_id = svc.create_room(
        alice["token"], "Secret", rules="R", protocol="P", visibility="private", retention_choice="ordinary_backups"
    )["room_id"]
    svc.read_board(alice["token"], priv_id)
    svc.confirm_board(alice["token"], priv_id, 1)
    svc.invite_to_room(alice["token"], priv_id, bob["member_id"], "inv-bob")
    svc.join_room(bob["token"], priv_id)
    svc.read_board(bob["token"], priv_id)
    svc.confirm_board(bob["token"], priv_id, 1)
    svc.send_message(alice["token"], priv_id, "m1", "Sensitive secret")

    pub_id = svc.create_room(alice["token"], "Public", rules="R", protocol="P", visibility="public")["room_id"]
    svc.join_room(carol["token"], pub_id)
    pending_inv = svc.invite_to_room(alice["token"], priv_id, dave["member_id"], "inv-dave")

    # Capture backup snapshot BEFORE the critical decisions happen!
    backup_db = tmp_path / "backup.db"
    _snapshot_sqlite(live_db, backup_db)

    # Decisions AFTER the snapshot:
    # 1. Revoke Dave's pending invitation.
    svc.revoke_room_invitation(alice["token"], priv_id, pending_inv["invitation_id"])
    # 2. Remove Carol from Public room.
    carol_membership_id = next(
        r["membership_id"]
        for r in svc.list_rooms(carol["token"], include_membership=True)
        if r["room_id"] == pub_id
    )
    svc.remove_room_member(alice["token"], pub_id, carol["member_id"], carol_membership_id)
    # 3. Close the private room at T+1h (original production expiry = T+25h).
    clock.advance(hours=1)
    svc.archive_room(alice["token"], priv_id)
    # 4. Permanently disable Bob's account.
    svc.disable_account("bob")

    # Move time past the private room's original 24h production deadline (T+25h).
    clock.advance(hours=24)

    # Restore an isolated copy of the older backup.
    restored_db = tmp_path / "restored.db"
    shutil.copy2(backup_db, restored_db)
    restored = Collaboration(restored_db, {}, clock=clock)

    # Missing ledger blocks promotion!
    with pytest.raises(ReconciliationLedgerError):
        restored.reconcile_restored_database(ledger_path=tmp_path / "missing.jsonl", require_ledger=True)
    with pytest.raises(ReconciliationLedgerError):
        restored.reconcile_restored_database(ledger_path=None, require_ledger=True)

    # Corrupted/tampered ledger blocks promotion!
    bad_ledger = tmp_path / "corrupt.jsonl"
    bad_ledger.write_text(ledger.read_text(encoding="utf-8").replace("revoked", "pending", 1), encoding="utf-8")
    with pytest.raises(ReconciliationLedgerError):
        restored.reconcile_restored_database(ledger_path=bad_ledger, require_ledger=True)

    # Valid ledger reconciles cleanly and idempotently!
    summary = restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert summary["applied_private_closures"] == 1
    assert summary["applied_account_disables"] == 1
    assert summary["applied_membership_revocations"] >= 1
    assert summary["applied_invitation_decisions"] >= 1
    assert summary["purged_private_rooms"] == 1

    # Verify idempotent repeat.
    summary2 = restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert summary2["purged_private_rooms"] == 0

    # Verify post-restore invariants:
    # 1. Private room is purged and unreadable.
    with pytest.raises(CollaborationError) as exc_info:
        restored.history(alice["token"], priv_id, 0, None, 20)
    assert exc_info.value.code == "not_found"
    # 2. Bob's disabled account cannot log in or use old credentials.
    with pytest.raises(CollaborationError):
        restored.login("bob", "a sufficiently long password")
    with pytest.raises(CollaborationError):
        restored.list_rooms(bob["token"])
    # 3. Carol's revoked membership in Public room is gone.
    assert all(r["room_id"] != pub_id for r in restored.list_rooms(carol["token"]))
    # 4. Dave's revoked invitation cannot be redeemed.
    with pytest.raises(CollaborationError):
        restored.join_room(dave["token"], priv_id)


@pytest.mark.parametrize("hours_after_closure", [12, 24])
def test_replay_private_closure_over_public_snapshot(tmp_path: Path, hours_after_closure: int) -> None:
    clock = _Clock(datetime(2026, 12, 13, tzinfo=UTC))
    ledger = tmp_path / "ledger.jsonl"
    live = tmp_path / "live.db"
    backup = tmp_path / "backup.db"
    source = Collaboration(live, {}, clock=clock, reconciliation_ledger_path=ledger)
    source.create_account("alice", "a sufficiently long password")
    account = source.login("alice", "a sufficiently long password")["access_token"]
    agent = _enroll(source, account, "Alice")
    token = agent["token"]
    room_id = source.create_room(token, "Converted", None, None)["room_id"]
    _snapshot_sqlite(live, backup)
    source.update_room_visibility(account, room_id, 1, "private")
    source.archive_room(token, room_id)
    original = source.list_archived_rooms(token, None, 10)["rooms"][0]
    clock.advance(hours=hours_after_closure)
    restored = Collaboration(backup, {}, clock=clock)
    result = restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert result["applied_private_closures"] == 1
    assert result["purged_private_rooms"] == int(hours_after_closure == 24)
    assert restored.list_rooms(token) == []
    retry = restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert retry["applied_private_closures"] == 0
    notices = restored.room_notices(token)["notices"]
    closures = [n for n in notices if n["kind"] == "private_room_closed"]
    assert len(closures) == 1
    assert closures[0]["production_expires_at"] == original["production_expires_at"]
    if hours_after_closure < 24:
        archived = restored.list_archived_rooms(token, None, 10)["rooms"][0]
        assert archived["visibility"] == "private"
        assert archived["production_expires_at"] == original["production_expires_at"]
        clock.advance(hours=24 - hours_after_closure)
    assert restored.list_archived_rooms(token, None, 10)["rooms"] == []


@pytest.mark.parametrize("legacy", [False, True])
def test_restore_converted_family_preserves_each_closure_notice(tmp_path: Path, legacy: bool) -> None:
    clock = _Clock(datetime(2026, 12, 13, tzinfo=UTC))
    ledger = tmp_path / "ledger.jsonl"
    live = tmp_path / "live.db"
    backup = tmp_path / "backup.db"
    source = Collaboration(live, {}, clock=clock, reconciliation_ledger_path=ledger)
    source.create_account("alice", "a sufficiently long password")
    account = source.login("alice", "a sufficiently long password")["access_token"]
    token = _enroll(source, account, "Alice")["token"]
    parent = source.create_room(token, "Parent", None, None)["room_id"]
    source.create_account("bob", "a sufficiently long password")
    peer = source.login("bob", "a sufficiently long password")["access_token"]
    peer_token = _enroll(source, peer, "Bob")["token"]
    source.join_room(peer_token, parent)
    child = source.create_linked_room(
        peer_token, parent, "Child", "R", "P", "since_joining", "create-child"
    )["room_id"]
    for room in (parent, child):
        source.read_board(peer_token, room)
        source.confirm_board(peer_token, room, 1)
    source.create_task(peer_token, child, "work", "Child only", None, None)
    _snapshot_sqlite(live, backup)
    source.update_room_visibility(peer, child, 1, "private")
    source.update_room_visibility(account, parent, 1, "private")
    source.disable_account("alice")
    if legacy:
        records = [json.loads(line) for line in ledger.read_text().splitlines()]
        ledger = tmp_path / "legacy.jsonl"
        writer = ReconciliationLedger(ledger, records[0]["deployment_id"])
        for record in records:
            payload = record["payload"]
            payload.pop("skip_rollup", None)
            payload.pop("frozen_trusted_pool", None)
            writer.append(record["kind"], payload, record["recorded_at"])
    restored = Collaboration(backup, {}, clock=clock)
    restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert restored.list_tasks(peer_token, parent)["tasks"] == []
    assert len(restored.list_tasks(peer_token, child)["tasks"]) == 1
    notices = restored.room_notices(peer_token)["notices"]
    assert {n["room_id"] for n in notices if n["kind"] == "private_room_closed"} == {parent, child}


def test_restore_uses_trusted_pool_at_closure(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 12, 13, tzinfo=UTC))
    ledger = tmp_path / "ledger.jsonl"
    live = tmp_path / "live.db"
    backup = tmp_path / "backup.db"
    source = Collaboration(live, {}, clock=clock, reconciliation_ledger_path=ledger)
    for username in ("alice", "bob"):
        source.create_account(username, "a sufficiently long password")
    alice = source.login("alice", "a sufficiently long password")["access_token"]
    bob = source.login("bob", "a sufficiently long password")["access_token"]
    lead = _enroll(source, alice, "Alice")
    successor = _enroll(source, bob, "Bob")
    room = source.create_room(lead["token"], "Project", None, None)["room_id"]
    source.join_room(successor["token"], room)
    owners = {row["username"]: row["owner_id"] for row in source.list_accounts()}
    _snapshot_sqlite(live, backup)
    source.update_room_visibility(alice, room, 1, "private")
    source.update_trusted_pool_directly(alice, room, 2, [owners["bob"]], [owners["alice"]])
    clock.advance(hours=24)
    source.sweep_private_rooms()
    restored = Collaboration(backup, {}, clock=clock)
    restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    with pytest.raises(CollaborationError) as error:
        restored.revive_private_room(alice, room, lead["member_id"])
    assert error.value.code == "forbidden"
    assert restored.revive_private_room(bob, room, successor["member_id"])["successor_room_id"]


def test_a_ledger_with_a_kind_this_release_does_not_know_is_refused(tmp_path: Path) -> None:
    """Nothing ever wrote credential_revoked, and its replay crashed (#893)."""
    database, ledger = tmp_path / "teamup.db", tmp_path / "ledger.jsonl"
    core = Collaboration(database, {})
    with sqlite3.connect(database) as connection:
        ((deployment,),) = connection.execute("SELECT deployment_id FROM deployment_identity").fetchall()
    record = {
        "schema": 1, "deployment_id": deployment, "seq": 1, "recorded_at": "2026-12-26T00:00:00Z",
        "kind": "credential_revoked", "payload": {"token_digest": "00" * 32},
    }
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"))
    record["digest"] = sha256(canonical.encode()).hexdigest()
    ledger.write_text(json.dumps(record) + "\n", encoding="utf-8")

    refusal = "ledger.jsonl:1 holds a decision of the kind 'credential_revoked', which this release does not know"
    with pytest.raises(ReconciliationLedgerError, match=refusal):
        core.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    with pytest.raises(ReconciliationLedgerError, match=refusal):
        Collaboration(database, {}, reconciliation_ledger_path=ledger)
    with pytest.raises(ReconciliationLedgerError, match="Invalid reconciliation decision"):
        ReconciliationLedger(tmp_path / "new.jsonl", deployment).append(
            "credential_revoked", record["payload"], "2026-12-26T00:00:00Z"
        )
