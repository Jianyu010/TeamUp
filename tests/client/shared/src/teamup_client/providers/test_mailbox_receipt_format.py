"""#417: old Mailbox rows migrate receipt format without sniffing at read time."""

import asyncio
import json
import sqlite3
from hashlib import sha256
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from teamup_client._external import Mailbox


class Provider:
    def __init__(self):
        self.sent = []

    async def authorize(self):
        return None

    async def send_message(self, message):
        self.sent.append(message)
        return "new-receipt"


def _legacy_row(path: Path, request_id: str, receipt: str) -> None:
    db = sqlite3.connect(path)
    with db:
        db.executescript(
            """
            CREATE TABLE outgoing (
                request TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT
            );
            """
        )
        wire = "[TeamUp agent -> peer]\ntext"
        key = str(uuid5(NAMESPACE_URL, f"scope/{request_id}"))
        digest = sha256(wire.encode()).hexdigest()
        db.execute("INSERT INTO outgoing VALUES (?, ?, ?)", (key, digest, receipt))
        if request_id == "old-json":
            text_key = str(uuid5(NAMESPACE_URL, "scope/old-text"))
            db.execute(
                "INSERT INTO outgoing VALUES (?, ?, ?)",
                (text_key, digest, "slack-42"),
            )
            # Simulate a crash after the format table was created but before
            # backfill committed: reopening must repair it atomically.
            db.execute(
                "CREATE TABLE outgoing_format (request TEXT PRIMARY KEY, "
                "format TEXT NOT NULL CHECK(format IN ('text','json')))"
            )
    db.close()


def test_legacy_json_and_text_receipts_migrate_atomically_without_resending(tmp_path):
    database = tmp_path / "outgoing"

    async def scenario():
        _legacy_row(database, "old-json", json.dumps({"message_id": 42}))
        provider = Provider()
        mailbox = Mailbox(provider, database, "scope", "room", "agent")
        try:
            assert await mailbox.send("peer", "text", "old-json") == {
                "message_id": {"message_id": 42}
            }
            assert await mailbox.send("peer", "text", "old-text") == {
                "message_id": "slack-42"
            }
            assert provider.sent == []
        finally:
            mailbox.close()

        # A second open is idempotent: the backfill does not duplicate or fail.
        mailbox = Mailbox(provider, database, "scope", "room", "agent")
        try:
            assert await mailbox.send("peer", "text", "old-json") == {
                "message_id": {"message_id": 42}
            }
            assert provider.sent == []
        finally:
            mailbox.close()

    asyncio.run(scenario())


def test_new_json_receipt_is_stored_with_explicit_format_and_old_client_schema_works(
    tmp_path,
):
    database = tmp_path / "outgoing"

    async def scenario():
        provider = Provider()
        mailbox = Mailbox(provider, database, "scope", "room", "agent")

        async def send_dict(message):
            provider.sent.append(message)
            return {"message_id": 7}

        provider.send_message = send_dict
        try:
            assert await mailbox.send("peer", "text", "new-json") == {
                "message_id": {"message_id": 7}
            }
            row = mailbox.db.execute(
                "SELECT o.receipt, f.format FROM outgoing o "
                "JOIN outgoing_format f ON f.request=o.request"
            ).fetchone()
            assert row == ('{"message_id":7}', "json")
        finally:
            mailbox.close()

        # A downgraded old Client can still insert its three-column row and
        # does not see the new table; nothing reads as a rejected outcome.
        old = sqlite3.connect(database)
        try:
            with old:
                old.execute(
                    "INSERT OR IGNORE INTO outgoing VALUES (?, ?, NULL)", ("k", "d")
                )
        finally:
            old.close()

    asyncio.run(scenario())
