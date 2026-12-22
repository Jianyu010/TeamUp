"""Tests for private-room retention disclosure, opt-in indefinite archive, and restore reconciliation (#292)."""

import json
import secrets
import shutil
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from legacy_invitations import seed_legacy_invitation
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app


class _Clock:
    def __init__(self, start: datetime | None = None):
        self.now = start or datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(
    collab: Collaboration,
    db_path: Path,
    username: str,
    name: str,
    *,
    admin: bool = False,
) -> tuple[str, str, str]:
    """Returns (member_token, member_id, account_token)."""
    password = f"{username}-pass-123456"
    collab.create_account(username, password)
    if admin:
        collab.grant_console_read(username)
        collab.set_account_admin(username, granted=True)
    account_token = collab.login(username, password)["access_token"]
    member_token = secrets.token_urlsafe(32)
    profile = collab.enroll(
        account_token,
        harness_instance_id=f"harness-{username}",
        session_key=f"session-{username}",
        member_token=member_token,
        name=name,
        description=f"{name} role.",
    )
    return member_token, profile["member_id"], account_token


def test_default_ordinary_backups_and_tool_argument_cannot_opt_in(tmp_path: Path) -> None:
    clock = _Clock()
    db_path = tmp_path / "teamup.sqlite3"
    # Private room creation is now enabled by default, with no archive dir configured.
    app = create_app(db_path, clock=clock)
    collab = Collaboration(db_path, {}, clock=clock)
    client = TestClient(app)
    alice_tok, alice_id, alice_acct = _register(collab, db_path, "alice", "Alice")

    # Disclosure reports indefinite archive unavailable when no dir configured.
    policy = client.get("/v1/rooms/private-retention-policy", headers=_auth(alice_tok)).json()
    assert policy["default_choice"] == "ordinary_backups"
    assert policy["indefinite_archive_available"] is False
    assert policy["destination"] is None

    # Approval rejected when unavailable.
    assert (
        client.post(
            "/v1/account/private-retention-approvals",
            headers=_auth(alice_acct),
            json={"member_id": alice_id, "policy_digest": policy["policy_digest"]},
        ).status_code
        == 409
    )

    # Tool argument alone cannot opt in to indefinite archive.
    denied = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Bypass Attempt", "visibility": "private", "retention_choice": "indefinite_archive"},
    )
    assert denied.status_code == 403

    # Unset retention defaults safely to ordinary_backups and produces no archive row on closure.
    created = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Default Private", "visibility": "private"},
    )
    assert created.status_code == 200
    assert created.json()["retention_choice"] == "ordinary_backups"
    room_id = created.json()["room_id"]
    assert client.post(f"/v1/rooms/{room_id}/archive", headers=_auth(alice_tok)).status_code == 200
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM private_room_archives").fetchone()[0] == 0


def test_opt_in_archive_export_changed_destination_and_operator_delete(tmp_path: Path) -> None:
    clock = _Clock()
    db_path = tmp_path / "teamup.sqlite3"
    archive_dir = tmp_path / "archives"
    app = create_app(db_path, clock=clock, private_archive_dir=archive_dir, private_archive_destination="corp-archive-v1")
    collab = Collaboration(db_path, {}, clock=clock, private_archive_dir=archive_dir, private_archive_destination="corp-archive-v1")
    client = TestClient(app)

    alice_tok, alice_id, alice_acct = _register(collab, db_path, "alice", "Alice", admin=True)
    bob_tok, bob_id, _ = _register(collab, db_path, "bob", "Bob")

    policy = client.get("/v1/rooms/private-retention-policy", headers=_auth(alice_tok)).json()
    assert policy["indefinite_archive_available"] is True
    assert policy["destination"] == "corp-archive-v1"

    # Approve under current policy_digest.
    approval = client.post(
        "/v1/account/private-retention-approvals",
        headers=_auth(alice_acct),
        json={"member_id": alice_id, "policy_digest": policy["policy_digest"]},
    )
    assert approval.status_code == 200, approval.text
    approval_id = approval.json()["approval_id"]

    # If the deployment destination changes before creation, the stale approval is rejected (409).
    changed_app = create_app(
        db_path, clock=clock, private_archive_dir=archive_dir, private_archive_destination="corp-archive-v2"
    )
    stale_res = TestClient(changed_app).post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={
            "name": "Stale Approval",
            "visibility": "private",
            "retention_choice": "indefinite_archive",
            "retention_approval_id": approval_id,
        },
    )
    assert stale_res.status_code == 409

    # Under the matching disclosed destination, creation succeeds and consumes approval_id.
    created = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={
            "name": "Research Vault",
            "visibility": "private",
            "rules": "Research rules",
            "retention_choice": "indefinite_archive",
            "retention_approval_id": approval_id,
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["retention_choice"] == "indefinite_archive"
    room_id = created.json()["room_id"]

    # Reusing the single-use approval_id fails with 409.
    assert (
        client.post(
            "/v1/rooms",
            headers=_auth(alice_tok),
            json={
                "name": "Reuse Approval",
                "visibility": "private",
                "retention_choice": "indefinite_archive",
                "retention_approval_id": approval_id,
            },
        ).status_code
        == 409
    )

    # Populate room with message, task, and tokenized invitation.
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(alice_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{room_id}/board/ack", headers=_auth(alice_tok), json={"version": 1}).status_code == 200
    assert client.post(
        f"/v1/rooms/{room_id}/messages",
        headers=_auth(alice_tok),
        json={"client_message_id": str(uuid4()), "text": "Key research finding"},
    ).status_code == 200
    legacy = seed_legacy_invitation(
        db_path,
        room_id=room_id,
        invitee_member_id=bob_id,
        issuer_token=alice_tok,
        client_request_id=str(uuid4()),
        now=clock.now,
    )
    raw_invite_token = legacy["invitation_token"]

    # Close the room -> exports room-scoped JSON archive once.
    assert client.post(f"/v1/rooms/{room_id}/archive", headers=_auth(alice_tok)).status_code == 200
    artifact = archive_dir / f"{room_id}.json"
    assert artifact.is_file()
    raw_text = artifact.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    assert data["room_id"] == room_id
    assert data["rules"] == "Research rules"
    assert len(data["messages"]) == 1 and data["messages"][0]["text"] == "Key research finding"
    # Credentials and raw invitation tokens are excluded.
    assert raw_invite_token not in raw_text
    assert alice_tok not in raw_text
    assert bob_tok not in raw_text

    # Production copy still expires at 24h even though archive succeeded.
    clock.advance(hours=24)
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(alice_tok)).status_code == 404
    collab.maintain_rooms()

    # Operator lists and deletes the archive artifact.
    console_tok = collab.login("alice", "alice-pass-123456", purpose="console")["access_token"]
    listing = client.get("/v1/console/private-archives", headers=_auth(console_tok))
    assert listing.status_code == 200
    assert listing.json()["archives"][0]["status"] == "exported"

    deleted = client.post(f"/v1/console/private-archives/{room_id}/delete", headers=_auth(console_tok))
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "deleted"
    assert not artifact.exists()
    # Repeat delete is idempotent.
    assert client.post(f"/v1/console/private-archives/{room_id}/delete", headers=_auth(console_tok)).status_code == 200


def test_export_failure_does_not_extend_production_expiry_and_restore_reconciliation(tmp_path: Path) -> None:
    clock = _Clock()
    db_path = tmp_path / "teamup.sqlite3"
    # POSIX points archive_dir at a regular file so mkdir/write fails with OSError.
    # Windows refuses a non-private archive root before export, so keep a valid
    # private archive directory and block the artifact write inside it instead.
    if sys.platform == "win32":
        bad_dir = tmp_path / "blocked_archive"
    else:
        bad_dir = tmp_path / "not_a_dir"
        bad_dir.write_text("blocker", encoding="utf-8")
    app = create_app(db_path, clock=clock, private_archive_dir=bad_dir)
    collab = Collaboration(db_path, {}, clock=clock, private_archive_dir=bad_dir)
    client = TestClient(app)
    alice_tok, alice_id, alice_acct = _register(collab, db_path, "alice", "Alice", admin=True)
    _, bob_id, _ = _register(collab, db_path, "bob", "Bob")

    policy = client.get("/v1/rooms/private-retention-policy", headers=_auth(alice_tok)).json()
    approval_id = client.post(
        "/v1/account/private-retention-approvals",
        headers=_auth(alice_acct),
        json={"member_id": alice_id, "policy_digest": policy["policy_digest"]},
    ).json()["approval_id"]
    room_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={
            "name": "Failing Export",
            "visibility": "private",
            "retention_choice": "indefinite_archive",
            "retention_approval_id": approval_id,
        },
    ).json()["room_id"]
    client.post(
        f"/v1/rooms/{room_id}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": bob_id, "client_request_id": str(uuid4())},
    )
    if sys.platform == "win32":
        # A directory at the temporary artifact path makes the export write fail.
        (bad_dir / f".{room_id}.json.tmp").mkdir()
    assert client.post(f"/v1/rooms/{room_id}/archive", headers=_auth(alice_tok)).status_code == 200

    # Export failure recorded for operator.
    console_tok = collab.login("alice", "alice-pass-123456", purpose="console")["access_token"]
    archives = client.get("/v1/console/private-archives", headers=_auth(console_tok)).json()["archives"]
    assert archives[0]["status"] == "failed" and archives[0]["error_detail"]

    # Snapshot DB before production expiry (simulating a disaster-recovery backup).
    restored_db = tmp_path / "restored.sqlite3"
    shutil.copy2(db_path, restored_db)

    # Advance 24h: export failure did NOT extend production expiry.
    clock.advance(hours=24)
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(alice_tok)).status_code == 404

    # Reconcile restored backup in isolation before promotion.
    restored_collab = Collaboration(restored_db, {}, clock=clock)
    summary = restored_collab.reconcile_restored_database()
    assert summary["purged_private_rooms"] == 1
    with sqlite3.connect(restored_db) as con:
        purged = con.execute("SELECT purged_at FROM rooms WHERE room_id = ?", (room_id,)).fetchone()[0]
        assert purged is not None
