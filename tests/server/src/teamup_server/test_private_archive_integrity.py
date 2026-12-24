"""Tests for destination-bound indefinite archive export and verified deletion (#320)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def _setup_archive_env(tmp_path: Path, archive_dir: Path, destination_label: str):
    clock = _Clock(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC))
    db_path = tmp_path / "teamup.db"
    svc = Collaboration(
        db_path,
        {},
        clock=clock,
        private_archive_dir=archive_dir,
        private_archive_destination=destination_label,
    )
    svc.create_account("alice", "a sufficiently long password")
    with svc._transaction(write=True) as conn:
        owner_id = conn.execute("SELECT owner_id FROM accounts WHERE username = 'alice'").fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO operator_grants (owner_id, scope, room_id) VALUES (?, 'console_read', NULL)",
            (owner_id,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO account_admin_grants (owner_id) VALUES (?)",
            (owner_id,),
        )
    enroll = svc.login("alice", "a sufficiently long password", purpose="enrollment")["access_token"]
    console = svc.login("alice", "a sufficiently long password", purpose="console")["access_token"]
    tok = token_urlsafe(32)
    prof = svc.enroll(
        enroll,
        harness_instance_id="h-alice",
        session_key="s-alice",
        member_token=tok,
        name="Alice",
        description="Lead",
    )
    return svc, clock, db_path, enroll, console, tok, prof["member_id"]


def _create_opted_in_room(svc: Collaboration, enroll: str, member_tok: str, member_id: str, name: str) -> str:
    policy = svc.private_retention_policy(member_tok)
    approval = svc.approve_private_retention(enroll, member_id, policy["policy_digest"])
    created = svc.create_room(
        member_tok,
        name,
        rules="Archive rules",
        protocol="Archive protocol",
        visibility="private",
        retention_choice="indefinite_archive",
        retention_approval_id=approval["approval_id"],
    )
    room_id = created["room_id"]
    svc.read_board(member_tok, room_id)
    svc.confirm_board(member_tok, room_id, 1)
    svc.send_message(member_tok, room_id, f"msg-{name}", "Archive content")
    return room_id


def test_retargeted_destination_blocks_silent_redirection_and_preserves_expiry(tmp_path: Path) -> None:
    dir_a = tmp_path / "archive-a"
    dir_b = tmp_path / "archive-b"
    svc_a, clock, db_path, enroll, console, tok, mid = _setup_archive_env(
        tmp_path, dir_a, "vault-a"
    )
    room_id = _create_opted_in_room(svc_a, enroll, tok, mid, "Bound Room")

    # Restart server pointing at a different archive destination without new creator approval.
    svc_b = Collaboration(
        db_path,
        {},
        clock=clock,
        private_archive_dir=dir_b,
        private_archive_destination="vault-b",
    )
    svc_b.archive_room(tok, room_id)

    # Content must NEVER appear in dir_b, failure is visible to operators, and 24h expiry is preserved.
    assert not (dir_b / f"{room_id}.json").exists()
    archives = svc_b.list_private_room_archives(console)["archives"]
    entry = next(a for a in archives if a["room_id"] == room_id)
    assert entry["status"] == "failed"
    assert "vault-a" in (entry["error_detail"] or "")

    with svc_b._transaction() as conn:
        exp = conn.execute("SELECT production_expires_us FROM rooms WHERE room_id = ?", (room_id,)).fetchone()[0]
        assert exp is not None


def test_verified_deletion_preserves_retry_state_on_failure_and_succeeds_after_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_dir = tmp_path / "archive-ok"
    svc, _clock, _, enroll, console, tok, mid = _setup_archive_env(
        tmp_path, archive_dir, "vault-ok"
    )
    room_id = _create_opted_in_room(svc, enroll, tok, mid, "Delete Test")
    svc.archive_room(tok, room_id)

    artifact = archive_dir / f"{room_id}.json"
    assert artifact.exists()

    # Simulate a permission/storage error during unlink.
    real_unlink = Path.unlink

    def fail_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == artifact:
            raise PermissionError("simulated read-only mount")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(CollaborationError) as exc_info:
        svc.delete_private_room_archive(console, room_id)
    assert exc_info.value.code == "unavailable"

    # Artifact still exists, retry state and artifact_path are preserved.
    assert artifact.exists()
    with svc._transaction() as conn:
        row = conn.execute(
            "SELECT status, artifact_path, deleted_at, error_detail FROM private_room_archives WHERE room_id = ?",
            (room_id,),
        ).fetchone()
        assert row["status"] == "failed"
        assert row["artifact_path"] == str(artifact)
        assert row["deleted_at"] is None
        assert "simulated read-only mount" in (row["error_detail"] or "")

    # Restore unlink and retry: artifact is deleted, absence confirmed, status recorded as deleted.
    monkeypatch.setattr(Path, "unlink", real_unlink)
    res = svc.delete_private_room_archive(console, room_id)
    assert res["status"] == "deleted"
    assert res["deleted_at"] is not None
    assert not artifact.exists()

    # Repeating delete is idempotent.
    res2 = svc.delete_private_room_archive(console, room_id)
    assert res2 == res


def test_the_archive_records_how_each_task_ended(tmp_path: Path) -> None:
    archive_dir = tmp_path / "archive-outcomes"
    svc, _clock, _, enroll, _console, tok, mid = _setup_archive_env(
        tmp_path, archive_dir, "vault-outcomes"
    )
    room_id = _create_opted_in_room(svc, enroll, tok, mid, "Outcome Room")
    stale = svc.create_task(tok, room_id, "stale", "Paused work", None, None)
    svc.finish_task(
        tok, room_id, stale["task_id"],
        outcome="stale", outcome_reason="Nobody is continuing this", expected_version=1,
    )
    plain = svc.create_task(tok, room_id, "plain", "Old-style finish", None, None)
    svc.finish_task(tok, room_id, plain["task_id"])
    svc.create_task(tok, room_id, "open", "Still open", None, None)
    svc.archive_room(tok, room_id)

    import json

    tasks = json.loads((archive_dir / f"{room_id}.json").read_text(encoding="utf-8"))["tasks"]
    assert [(t["title"], t["status"], t["outcome"], t["outcome_reason"]) for t in tasks] == [
        ("Paused work", "finished", "stale", "Nobody is continuing this"),
        ("Old-style finish", "finished", None, None),
        ("Still open", "open", None, None),
    ]
