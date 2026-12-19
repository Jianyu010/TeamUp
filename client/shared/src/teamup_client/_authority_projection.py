"""Ordered one-way public copies. See docs/modules/authority-projection.md."""

import asyncio
import json
import os
import re
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from teamup_core import Collaboration, CollaborationError

from ._local import private_directory, private_file
from .communication import HistoryRoom, ProviderError, TextMessage

_PIN = r"[A-Za-z0-9_-]{1,128}"
_MARKER = re.compile(
    rf"\[TeamUp-v1 ({_PIN}) ([1-9][0-9]*) ({_PIN}) ([0-9a-f-]{{36}})\]\n"
)


def initialize_projection(state_path: Path) -> str:
    """Create a fresh projection only during explicit profile provisioning."""
    private_directory(state_path)
    path = state_path / "projection.sqlite3"
    projection_id = str(uuid4())
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE projection(
              singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
              projection_id TEXT NOT NULL, pin TEXT,
              cursor INTEGER NOT NULL DEFAULT 0, pending INTEGER,
              operation TEXT, digest BLOB, fenced INTEGER NOT NULL DEFAULT 0
            )
        """)
        db.execute(
            "INSERT INTO projection(singleton, projection_id) VALUES (1,?)",
            (projection_id,),
        )
    return projection_id


class Projection:
    """A single owner-locked profile. Provider reads can only confirm a pending copy."""

    def __init__(
        self,
        core: Collaboration,
        history_room: HistoryRoom,
        state_path: Path,
        *,
        room_id: str,
        group_id: str,
        deployment: str,
        epoch: int,
        writer: str,
        author_id: str,
        token: str,
        projection_id: str,
    ):
        if (
            core.deployment_id != deployment
            or not re.fullmatch(_PIN, deployment)
            or not re.fullmatch(_PIN, writer)
            or type(epoch) is not int
            or epoch < 1
            or not author_id
            or not token
            or not room_id
            or not group_id
        ):
            raise ProviderError("pin_mismatch")
        self.room_id = room_id
        self._core, self._provider = core, history_room
        self._token, self._group, self._author = token, group_id, author_id
        self._marker = deployment, str(epoch), writer
        self._lock = asyncio.Lock()
        self._available = True
        private_directory(state_path)
        path = state_path / "projection.sqlite3"
        try:
            with os.fdopen(private_file(path), "rb") as file:
                if not os.fstat(file.fileno()).st_size:
                    raise ProviderError("pin_mismatch")
        except FileNotFoundError:
            raise ProviderError("pin_mismatch") from None
        self._db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
        self._db.row_factory = sqlite3.Row
        pin = json.dumps([room_id, group_id, *self._marker, author_id])
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute("""
                    CREATE TABLE IF NOT EXISTS projection_audit(
                      message_id INTEGER PRIMARY KEY,
                      decision TEXT NOT NULL, role TEXT NOT NULL, reason TEXT NOT NULL,
                      recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                    )
                """)
                row = self._state()
                if row is None or row["projection_id"] != projection_id:
                    raise ProviderError("pin_mismatch")
                if row["pin"] is None:
                    self._db.execute("UPDATE projection SET pin=?", (pin,))
                elif row["pin"] != pin:
                    raise ProviderError("pin_mismatch")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._db.close()

    def _state(self) -> sqlite3.Row:
        return self._db.execute("SELECT * FROM projection WHERE singleton=1").fetchone()

    def status(self) -> dict:
        row = self._state()
        state = "ready" if self._available else "unavailable"
        if row["fenced"]:
            state = "fenced"
        elif row["pending"] is not None:
            state = "uncertain"
        return {"state": state, "cursor": row["cursor"], "pending": row["pending"]}

    def audit(self, after: int = 0, limit: int = 50) -> list[dict]:
        """Owner-only decisions, without message bodies or provider credentials."""
        if (
            type(after) is not int
            or not 0 <= after < 2**63
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise ValueError("Invalid projection audit page")
        return [
            dict(row)
            for row in self._db.execute(
                "SELECT * FROM projection_audit WHERE message_id > ? ORDER BY message_id LIMIT ?",
                (after, limit),
            )
        ]

    def abandon(self, message_id: int) -> dict:
        row = self._state()
        if (
            self._lock.locked()
            or row["fenced"]
            or type(message_id) is not int
            or row["pending"] != message_id
        ):
            raise ValueError("No matching abandonable projection")
        self._advance(message_id, reason="owner_abandon")
        self._available = True
        return self.status()

    def _advance(self, message_id: int, *, reason: str | None = None) -> None:
        with self._db:
            if reason is not None:
                abandoned = reason == "owner_abandon"
                self._db.execute(
                    "INSERT INTO projection_audit(message_id, decision, role, reason) VALUES (?,?,?,?)",
                    (
                        message_id,
                        "abandoned" if abandoned else "rejected",
                        "profile_owner" if abandoned else "projector",
                        reason,
                    ),
                )
            self._db.execute(
                "UPDATE projection SET cursor=?, pending=NULL, operation=NULL, digest=NULL",
                (message_id,),
            )

    def _fence(self) -> None:
        with self._db:
            self._db.execute("UPDATE projection SET fenced=1")
        raise ProviderError("pin_mismatch")

    async def _reconcile(self, row: sqlite3.Row) -> None:
        await self._provider.authorize()
        if self._provider.author_id != self._author:
            self._fence()
        page = await self._provider.read_changes(None)
        found = False
        for event in page.changes:
            if (
                event.kind != "message"
                or event.author != self._author
                or event.conversation != self._group
                or not event.text
            ):
                continue
            match = _MARKER.match(event.text)
            if not match or match[1] != self._marker[0]:
                continue
            if match.groups()[:3] != self._marker:
                self._fence()
            if match[4] == row["operation"]:
                if sha256(event.text.encode()).digest() != row["digest"]:
                    self._fence()
                found = True
        # Inspect the whole bounded page for a foreign writer before advancing.
        if found:
            self._advance(row["pending"])

    async def _post(self, message_id: int, operation: str, text: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE projection SET pending=?, operation=?, digest=?",
                (message_id, operation, sha256(text.encode()).digest()),
            )
        try:
            ref = await self._provider.send_message(
                TextMessage(self._group, operation, text)
            )
        except ProviderError as exc:
            if exc.code == "invalid_request":
                self._advance(message_id, reason="invalid_request")
                return
            if exc.code in {
                "not_sent",
                "access_denied",
                "rate_limited",
            }:
                with self._db:
                    self._db.execute(
                        "UPDATE projection SET pending=NULL, operation=NULL, digest=NULL"
                    )
            raise
        if not isinstance(ref, str) or not ref:
            raise ProviderError("outcome_unknown")
        self._advance(message_id)

    async def flush(self) -> dict:
        async with self._lock:
            row = self._state()
            if row["fenced"]:
                return self.status()
            checked_writer = False
            self._available = True
            try:
                while True:
                    row = self._state()
                    message = self._core.next_public_projection(
                        self._token, self.room_id, row["cursor"]
                    )
                    if message is None:
                        break
                    message_id = message["message_id"]
                    if row["pending"] is not None:
                        if row["pending"] != message_id:
                            self._fence()
                        await self._reconcile(row)
                        if self._state()["pending"] is not None:
                            break
                        checked_writer = True
                        continue
                    body = message["text"]
                    if body is None:
                        self._advance(message_id)
                        continue
                    operation = str(uuid4())
                    text = f"[TeamUp-v1 {' '.join(self._marker)} {operation}]\n{body}"
                    if len(text.encode()) > 3000:
                        self._advance(message_id, reason="oversized")
                        continue
                    if (
                        "<!" in body
                        or "<@" in body
                        or re.search(r"<at(?:\s[^>]*)?>", body, re.IGNORECASE)
                    ):
                        self._advance(message_id, reason="unsafe_mention")
                        continue
                    if not checked_writer:
                        await self._reconcile(row)
                        checked_writer = True
                        # Revalidate the committed row after the awaited history request.
                        continue
                    await self._post(message_id, operation, text)
            except CollaborationError as exc:
                if exc.code == "history_gap":
                    with self._db:
                        self._db.execute("UPDATE projection SET fenced=1")
                self._available = False
            except (ProviderError, OSError):
                self._available = False
            return self.status()
