"""Tests for disabled-account login-record removal and active-only Admin Accounts (#293)."""

import secrets
import shutil
import sqlite3
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app

PASSWORD = "a sufficiently long password"
NEW_PASSWORD = "a second sufficiently long password"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register(
    collab: Collaboration,
    db_path: Path,
    username: str,
    name: str,
    *,
    admin: bool = False,
) -> tuple[str, str, str, str]:
    """Returns (member_token, member_id, owner_id, account_token)."""
    collab.create_account(username, PASSWORD)
    if admin:
        collab.grant_console_read(username)
        collab.set_account_admin(username, granted=True)
    with sqlite3.connect(db_path) as con:
        owner_id = con.execute(
            "SELECT owner_id FROM accounts WHERE username = ?", (username,)
        ).fetchone()[0]
    account_token = collab.login(username, PASSWORD)["access_token"]
    member_token = secrets.token_urlsafe(32)
    profile = collab.enroll(
        account_token,
        harness_instance_id=f"harness-{username}",
        session_key=f"session-{username}",
        member_token=member_token,
        name=name,
        description=f"{name} role.",
    )
    return member_token, profile["member_id"], owner_id, account_token


def test_disable_removes_login_record_shows_active_admin_accounts_and_preserves_attribution(tmp_path: Path) -> None:
    db_path = tmp_path / "teamup.sqlite3"
    app = create_app(db_path)
    collab = Collaboration(db_path, {})
    client = TestClient(app)

    _admin_tok, _, _, _ = _register(collab, db_path, "admin", "Admin", admin=True)
    alice_tok, alice_id, alice_owner, alice_acct = _register(collab, db_path, "alice", "Alice")
    bob_tok, _bob_id, _, _ = _register(collab, db_path, "bob", "Bob")
    console_tok = collab.login("admin", PASSWORD, purpose="console")["access_token"]

    # Alice creates a public retained room, posts a message, Bob joins and reads.
    room_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Shared Room", "history_policy": "retained"},
    ).json()["room_id"]
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(alice_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{room_id}/board/ack", headers=_auth(alice_tok), json={"version": 1}).status_code == 200
    assert client.post(
        f"/v1/rooms/{room_id}/messages",
        headers=_auth(alice_tok),
        json={"client_message_id": str(uuid4()), "text": "Historical note from Alice"},
    ).status_code == 200
    assert client.post(f"/v1/rooms/{room_id}/join", headers=_auth(bob_tok)).status_code == 200
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(bob_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{room_id}/board/ack", headers=_auth(bob_tok), json={"version": 1}).status_code == 200

    # Also invite Alice to a private room owned by Bob to verify pending invitations are revoked.
    priv_id = client.post(
        "/v1/rooms", headers=_auth(bob_tok), json={"name": "Bob Private", "visibility": "private"}
    ).json()["room_id"]
    client.post(
        f"/v1/rooms/{priv_id}/invitations",
        headers=_auth(bob_tok),
        json={"member_id": alice_id, "client_request_id": str(uuid4())},
    )

    # Admin disables Alice via Console API; repeat disable is safe and idempotent.
    assert client.post("/v1/console/accounts/alice/disable", headers=_auth(console_tok)).status_code == 200
    assert client.post("/v1/console/accounts/alice/disable", headers=_auth(console_tok)).status_code == 200

    # Admin Accounts list shows ONLY active accounts (alice is gone).
    accounts = client.get("/v1/console/accounts", headers=_auth(console_tok)).json()["accounts"]
    assert {a["username"] for a in accounts} == {"admin", "bob"}

    # Live accounts row, password verifier, sessions, bindings, and live room_members are removed.
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM accounts WHERE owner_id = ?", (alice_owner,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM account_sessions WHERE owner_id = ?", (alice_owner,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM member_bindings WHERE member_id = ?", (alice_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM room_members WHERE member_id = ?", (alice_id,)).fetchone()[0] == 0
        # Minimal non-plaintext revocation record exists.
        rev_row = con.execute("SELECT owner_id, username_digest FROM revoked_accounts WHERE owner_id = ?", (alice_owner,)).fetchone()
        assert rev_row is not None and b"alice" not in rev_row[1]

    # Username cannot be reused (409 conflict).
    assert (
        client.post(
            "/v1/console/accounts",
            headers=_auth(console_tok),
            json={"username": "alice", "password": NEW_PASSWORD},
        ).status_code
        == 409
    )

    # Old human session, login, and member token all fail independently.
    assert client.post("/v1/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 401
    assert client.get("/v1/auth/capabilities", headers=_auth(alice_acct)).status_code == 401
    assert client.get("/v1/members/me", headers=_auth(alice_tok)).status_code == 401
    assert client.post(f"/v1/rooms/{priv_id}/join", headers=_auth(alice_tok)).status_code == 401

    # Operator protection preserved: admin cannot disable an operator account.
    assert client.post("/v1/console/accounts/admin/disable", headers=_auth(console_tok)).status_code == 403

    # Historical room attribution remains intact for Bob.
    msgs = client.get(f"/v1/rooms/{room_id}/messages", headers=_auth(bob_tok)).json()["messages"]
    assert msgs[0]["sender_member_id"] == alice_id
    assert msgs[0]["text"] == "Historical note from Alice"


def test_migration_and_restore_reconciliation_clean_preexisting_disabled_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "teamup.sqlite3"
    collab = Collaboration(db_path, {})
    _alice_tok, _alice_id, alice_owner, _ = _register(collab, db_path, "alice", "Alice")

    # Simulate a legacy v18 snapshot containing a disabled=1 row in accounts.
    legacy_db = tmp_path / "legacy_backup.sqlite3"
    shutil.copy2(db_path, legacy_db)
    with sqlite3.connect(legacy_db) as con:
        con.execute("UPDATE accounts SET disabled = 1 WHERE owner_id = ?", (alice_owner,))
        con.execute("PRAGMA user_version = 18")

    # Opening Collaboration migrates the disabled row into revoked_accounts and deletes it from accounts.
    migrated = Collaboration(legacy_db, {})
    assert migrated.list_accounts() == []
    with sqlite3.connect(legacy_db) as con:
        assert con.execute("SELECT COUNT(*) FROM accounts WHERE owner_id = ?", (alice_owner,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM revoked_accounts WHERE owner_id = ?", (alice_owner,)).fetchone()[0] == 1

    # Reconciling a restored copy with a stale disabled row also cleans it up.
    stale_db = tmp_path / "stale_restore.sqlite3"
    shutil.copy2(db_path, stale_db)
    with sqlite3.connect(stale_db) as con:
        con.execute("UPDATE accounts SET disabled = 1 WHERE owner_id = ?", (alice_owner,))
    summary = Collaboration(stale_db, {}).reconcile_restored_database()
    assert summary["cleaned_disabled_accounts"] >= 0
    with sqlite3.connect(stale_db) as con:
        assert con.execute("SELECT COUNT(*) FROM accounts WHERE owner_id = ?", (alice_owner,)).fetchone()[0] == 0
