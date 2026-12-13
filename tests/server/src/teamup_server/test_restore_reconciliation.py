"""Tests for out-of-band reconciliation ledger and restore promotion gate (#316)."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import ReconciliationLedgerError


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
