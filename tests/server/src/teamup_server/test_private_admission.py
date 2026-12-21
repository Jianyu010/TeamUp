"""Tests for invite-only room admission (#290)."""

import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from legacy_invitations import seed_legacy_invitation
from teamup_server.main import create_app


class _Clock:
    def __init__(self, start: datetime | None = None):
        self.now = start or datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance_hours(self, hours: float) -> None:
        self.now += timedelta(hours=hours)


def _setup_client(
    tmp_path: Path,
    *,
    allow_private: bool = True,
    clock: _Clock | None = None,
) -> tuple[TestClient, Path]:
    db_path = tmp_path / "teamup.sqlite3"
    app = create_app(
        db_path,
        clock=clock,
        allow_private_room_creation=allow_private,
    )
    return TestClient(app), db_path


def _register_account_member(
    client: TestClient,
    db_path: Path,
    username: str,
    name: str,
    *,
    role: str = "member",
    clock: _Clock | None = None,
) -> tuple[str, str, str]:
    """Create an enabled human account and register an active member; returns (token, member_id, owner_id)."""
    from teamup_server.collaboration import Collaboration

    collab = Collaboration(db_path, {}, clock=clock)
    password = f"{username}-pass-123456"
    collab.create_account(username, password)
    with sqlite3.connect(db_path) as con:
        owner_id = con.execute(
            "SELECT owner_id FROM accounts WHERE username = ?", (username,)
        ).fetchone()[0]
    access_token = collab.login(username, password)["access_token"]
    member_token = secrets.token_urlsafe(32)
    profile = collab.enroll(
        access_token,
        harness_instance_id=f"harness-{username}",
        session_key=f"session-{username}",
        member_token=member_token,
        name=name,
        description=f"{role} role.",
    )
    return member_token, profile["member_id"], owner_id


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_private_room_creation_is_gated_by_default(tmp_path: Path) -> None:
    client, db_path = _setup_client(tmp_path, allow_private=False)
    alice_tok, _, _ = _register_account_member(client, db_path, "alice", "Alice")

    # Public room creation still succeeds.
    pub = client.post("/v1/rooms", headers=_auth(alice_tok), json={"name": "Public Room"})
    assert pub.status_code == 200
    assert pub.json()["visibility"] == "public"

    # Private room creation is gated off by default.
    priv = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Secret Room", "visibility": "private"},
    )
    assert priv.status_code == 409
    assert priv.json()["error"]["code"] == "conflict"


def test_private_directory_and_non_member_denial(tmp_path: Path) -> None:
    client, db_path = _setup_client(tmp_path, allow_private=True)
    alice_tok, _, _ = _register_account_member(client, db_path, "alice", "Alice")
    bob_tok, _, _ = _register_account_member(client, db_path, "bob", "Bob")

    pub = client.post("/v1/rooms", headers=_auth(alice_tok), json={"name": "Open Room"}).json()
    priv = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Vault", "visibility": "private", "rules": "Top secret"},
    ).json()
    assert priv["visibility"] == "private"

    # Room directory shows both with visibility metadata, no private contents.
    directory = client.get("/v1/room-directory", headers=_auth(bob_tok)).json()["rooms"]
    by_id = {entry["room_id"]: entry for entry in directory}
    assert by_id[pub["room_id"]]["visibility"] == "public"
    assert by_id[priv["room_id"]]["visibility"] == "private"
    assert "rules" not in by_id[priv["room_id"]]

    # Non-member Bob is denied joining, reading board, roster, messages, tasks, search, detail.
    room_id = priv["room_id"]
    assert client.post(f"/v1/rooms/{room_id}/join", headers=_auth(bob_tok)).status_code == 403
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(bob_tok)).status_code == 404
    assert client.get(f"/v1/rooms/{room_id}/members", headers=_auth(bob_tok)).status_code == 404
    assert client.get(f"/v1/rooms/{room_id}/messages", headers=_auth(bob_tok)).status_code == 404
    assert client.get(f"/v1/rooms/{room_id}/tasks", headers=_auth(bob_tok)).status_code == 404
    assert client.get(f"/v1/rooms/{room_id}/search?q=secret", headers=_auth(bob_tok)).status_code == 404
    assert client.get(f"/v1/rooms/{room_id}", headers=_auth(bob_tok)).status_code == 404

    # Alice (member) can read detail and sees visibility="private".
    detail = client.get(f"/v1/rooms/{room_id}", headers=_auth(alice_tok)).json()
    assert detail["visibility"] == "private"


def test_private_parent_enforces_private_child(tmp_path: Path) -> None:
    client, db_path = _setup_client(tmp_path, allow_private=True)
    alice_tok, _, _ = _register_account_member(client, db_path, "alice", "Alice")

    parent = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Private Parent", "visibility": "private"},
    ).json()
    parent_id = parent["room_id"]

    # Explicit public child under private parent is rejected.
    bad = client.post(
        f"/v1/rooms/{parent_id}/children",
        headers=_auth(alice_tok),
        json={"name": "Bad Child", "client_request_id": str(uuid4()), "visibility": "public"},
    )
    assert bad.status_code == 409

    # Omitted visibility defaults to private.
    child = client.post(
        f"/v1/rooms/{parent_id}/children",
        headers=_auth(alice_tok),
        json={"name": "Private Child", "client_request_id": str(uuid4())},
    )
    assert child.status_code == 200
    assert child.json()["visibility"] == "private"


def test_tokenized_invitation_lifecycle_and_security(tmp_path: Path) -> None:
    clock = _Clock()
    client, db_path = _setup_client(tmp_path, allow_private=True, clock=clock)
    alice_tok, _, _ = _register_account_member(client, db_path, "alice", "Alice")
    bob_tok, bob_id, _ = _register_account_member(client, db_path, "bob", "Bob")
    carol_tok, carol_id, _ = _register_account_member(client, db_path, "carol", "Carol")

    room_a = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Room A", "visibility": "private"},
    ).json()["room_id"]
    room_b = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Room B", "visibility": "private"},
    ).json()["room_id"]

    req_id = str(uuid4())
    legacy = seed_legacy_invitation(
        db_path,
        room_id=room_a,
        invitee_member_id=bob_id,
        issuer_token=alice_tok,
        client_request_id=req_id,
        now=clock.now,
    )
    inv_id = legacy["invitation_id"]
    raw_token = legacy["invitation_token"]

    # The retired option is refused and creates no invitation or DM.
    retired = client.post(
        f"/v1/rooms/{room_a}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": carol_id, "client_request_id": str(uuid4()), "issue_token": True},
    )
    assert retired.status_code == 409
    assert retired.json()["error"]["code"] == "invitation_token_retired"
    with sqlite3.connect(db_path) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM room_invitations WHERE invitee_member_id = ?",
            (carol_id,),
        ).fetchone()[0] == 0

    # Raw token is never stored in SQLite or returned by list endpoints.
    with sqlite3.connect(db_path) as con:
        rows = con.execute("SELECT * FROM room_invitations").fetchall()
        assert raw_token not in repr(rows)
    room_invs = client.get(f"/v1/rooms/{room_a}/invitations", headers=_auth(alice_tok)).json()["invitations"]
    assert len(room_invs) == 1 and room_invs[0]["invitation_id"] == inv_id
    assert "invitation_token" not in room_invs[0]
    my_invs = client.get("/v1/invitations", headers=_auth(bob_tok)).json()["invitations"]
    assert len(my_invs) == 1 and my_invs[0]["invitation_id"] == inv_id
    assert "invitation_token" not in my_invs[0]

    # Forwarded token (Carol using Bob's token) is rejected.
    fwd = client.post(
        f"/v1/rooms/{room_a}/join",
        headers=_auth(carol_tok),
        json={"invitation_id": inv_id, "invitation_token": raw_token},
    )
    assert fwd.status_code == 403

    # Cross-room token (Bob using Room A's token on Room B) is rejected.
    cross = client.post(
        f"/v1/rooms/{room_b}/join",
        headers=_auth(bob_tok),
        json={"invitation_id": inv_id, "invitation_token": raw_token},
    )
    assert cross.status_code == 403

    # Wrong token is rejected.
    wrong = client.post(
        f"/v1/rooms/{room_a}/join",
        headers=_auth(bob_tok),
        json={"invitation_id": inv_id, "invitation_token": "wrong-token"},
    )
    assert wrong.status_code == 403

    # Valid acceptance admits Bob.
    joined = client.post(
        f"/v1/rooms/{room_a}/join",
        headers=_auth(bob_tok),
        json={"invitation_id": inv_id, "invitation_token": raw_token},
    )
    assert joined.status_code == 200, joined.text

    # Inviting already-joined member on private room is rejected.
    dup_inv = client.post(
        f"/v1/rooms/{room_a}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": bob_id, "client_request_id": str(uuid4())},
    )
    assert dup_inv.status_code == 409

    # Current member reconnects idempotently without a new invitation.
    reconnect = client.post(f"/v1/rooms/{room_a}/join", headers=_auth(bob_tok))
    assert reconnect.status_code == 200

    # After Bob leaves, the already-used token cannot be reused.
    assert client.post(f"/v1/rooms/{room_a}/leave", headers=_auth(bob_tok)).status_code == 200
    reuse = client.post(
        f"/v1/rooms/{room_a}/join",
        headers=_auth(bob_tok),
        json={"invitation_id": inv_id, "invitation_token": raw_token},
    )
    assert reuse.status_code == 403

    # Test 24h expiry.
    exp_inv = client.post(
        f"/v1/rooms/{room_a}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": carol_id, "client_request_id": str(uuid4())},
    ).json()
    clock.advance_hours(24.1)
    assert (
        client.post(
            f"/v1/rooms/{room_a}/join",
            headers=_auth(carol_tok),
            json={"invitation_id": exp_inv["invitation_id"]},
        ).status_code
        == 403
    )

    # Test explicit revocation.
    rev_inv = client.post(
        f"/v1/rooms/{room_a}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": carol_id, "client_request_id": str(uuid4())},
    ).json()
    rev = client.post(
        f"/v1/rooms/{room_a}/invitations/{rev_inv['invitation_id']}/revoke",
        headers=_auth(alice_tok),
    )
    assert rev.status_code == 200
    assert (
        client.post(
            f"/v1/rooms/{room_a}/join",
            headers=_auth(carol_tok),
            json={"invitation_id": rev_inv["invitation_id"]},
        ).status_code
        == 403
    )


def test_removal_revokes_invites_and_durable_join_strips_token(tmp_path: Path) -> None:
    client, db_path = _setup_client(tmp_path, allow_private=True)
    alice_tok, _, _ = _register_account_member(client, db_path, "alice", "Alice")
    bob_tok, bob_id, _ = _register_account_member(client, db_path, "bob", "Bob")

    room_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Durable Private", "visibility": "private"},
    ).json()["room_id"]

    legacy = seed_legacy_invitation(
        db_path,
        room_id=room_id,
        invitee_member_id=bob_id,
        issuer_token=alice_tok,
        client_request_id=str(uuid4()),
    )
    inv_id = legacy["invitation_id"]
    raw_token = legacy["invitation_token"]

    caps = client.get("/v1/sync/capabilities", headers=_auth(bob_tok)).json()
    gen = caps["server_generation"]
    op_id = str(uuid4())

    # Durable join_room with invitation_token succeeds.
    cmd = client.post(
        "/v1/room-commands",
        headers=_auth(bob_tok),
        json={
            "operation_id": op_id,
            "expected_member_id": bob_id,
            "server_generation": gen,
            "kind": "join_room",
            "room_id": room_id,
            "parameters": {
                "membership_revision": 0,
                "invitation_id": inv_id,
                "invitation_token": raw_token,
            },
        },
    )
    assert cmd.status_code == 200, cmd.text
    membership_id = cmd.json()["receipt"]["membership_id"]

    # Raw token is never persisted in room_command_receipts.
    with sqlite3.connect(db_path) as con:
        receipts = con.execute("SELECT receipt FROM room_command_receipts").fetchall()
        assert raw_token not in repr(receipts)

    # Retrying durable join_room without the raw token recovers the same receipt idempotently.
    cmd_retry = client.post(
        "/v1/room-commands",
        headers=_auth(bob_tok),
        json={
            "operation_id": op_id,
            "expected_member_id": bob_id,
            "server_generation": gen,
            "kind": "join_room",
            "room_id": room_id,
            "parameters": {
                "membership_revision": 0,
                "invitation_id": inv_id,
            },
        },
    )
    assert cmd_retry.status_code == 200
    assert cmd_retry.json()["receipt"]["membership_id"] == membership_id

    # Alice removes Bob; replaying durable join_room cannot restore Bob's membership.
    rm = client.post(
        f"/v1/rooms/{room_id}/members/{bob_id}/remove",
        headers=_auth(alice_tok),
        json={"membership_id": membership_id},
    )
    assert rm.status_code == 200

    replay = client.post(
        "/v1/room-commands",
        headers=_auth(bob_tok),
        json={
            "operation_id": op_id,
            "expected_member_id": bob_id,
            "server_generation": gen,
            "kind": "join_room",
            "room_id": room_id,
            "parameters": {
                "membership_revision": 0,
                "invitation_id": inv_id,
            },
        },
    )
    assert replay.status_code in (403, 404, 409)
