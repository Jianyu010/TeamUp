"""Test-only seeding for pre-retirement member-bound invitation tokens (#506)."""

import base64
import hashlib
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4


def seed_legacy_invitation(
    db_path,
    *,
    room_id: str,
    invitee_member_id: str,
    issuer_token: str,
    client_request_id: str,
    token: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Insert one pending invitation carrying a legacy token digest.

    The public API no longer issues member-bound tokens. Tests that verify an
    already-issued token still redeems once seed the row directly, exactly as an
    upgrade from an older database would leave it.
    """
    raw_token = token or secrets.token_urlsafe(32)
    issued = now or datetime.now(UTC)
    expires_us = int((issued + timedelta(hours=24)).timestamp() * 1_000_000)
    invitation_id = str(uuid4())
    issuer_digest = hashlib.sha256(
        base64.urlsafe_b64decode(issuer_token + "=")
    ).digest()
    with sqlite3.connect(db_path) as connection:
        issuer = connection.execute(
            "SELECT member_id FROM members WHERE token_digest = ?",
            (issuer_digest,),
        ).fetchone()
        assert issuer is not None
        connection.execute(
            """
            INSERT INTO room_invitations (
                invitation_id, room_id, invitee_member_id, issuer_member_id,
                client_request_id, token_digest, status, created_at, expires_us
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                invitation_id,
                room_id,
                invitee_member_id,
                issuer[0],
                client_request_id,
                hashlib.sha256(raw_token.encode("utf-8")).digest(),
                issued.isoformat(),
                expires_us,
            ),
        )
    return {
        "invitation_id": invitation_id,
        "invitation_token": raw_token,
        "expires_at": (issued + timedelta(hours=24)).isoformat(),
    }
