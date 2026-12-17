"""Durable manual delivery for one preconfigured external conversation."""

import re
import sqlite3
from hashlib import sha256
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .communication import HistoryRoom, ProviderError, TextMessage

_LABEL = r"[A-Za-z0-9_-]{1,32}"
_HEADER = re.compile(rf"\[TeamUp ({_LABEL}) -> ({_LABEL})\]\n(.+)", re.DOTALL)


class Mailbox:
    def __init__(
        self, provider: HistoryRoom, database: Path, scope: str, room: str, agent: str
    ):
        if not re.fullmatch(_LABEL, agent):
            raise ProviderError("invalid_agent")
        self.provider = provider
        self.room = room
        self.agent = agent
        self.scope = scope
        self.db = sqlite3.connect(database)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS outgoing (
                request TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS incoming (
                seq INTEGER PRIMARY KEY, ref TEXT UNIQUE, author TEXT, label TEXT, body TEXT
            );
            CREATE TABLE IF NOT EXISTS progress (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), ref TEXT NOT NULL
            );
        """)

    def close(self) -> None:
        self.db.close()

    async def send(self, target: str, text: str, request_id: str) -> dict:
        if (
            not all(isinstance(v, str) for v in (target, text, request_id))
            or not re.fullmatch(_LABEL, target)
            or not text.strip()
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", request_id)
            or len(text.encode()) > 3000
            or "<!" in text
            or "<@" in text
        ):
            raise ProviderError("invalid_request")
        wire = f"[TeamUp {self.agent} -> {target}]\n{text}"
        digest = sha256(wire.encode()).hexdigest()
        key = str(uuid5(NAMESPACE_URL, f"{self.scope}/{request_id}"))
        await self.provider.authorize()
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO outgoing VALUES(?,?,NULL)", (key, digest)
            )
            if not inserted.rowcount:
                previous, receipt = self.db.execute(
                    "SELECT digest,receipt FROM outgoing WHERE request=?", (key,)
                ).fetchone()
                if previous != digest:
                    raise ProviderError("conflict")
                if receipt is None:
                    raise ProviderError("outcome_unknown")
                return {"message_id": receipt}
        try:
            receipt = await self.provider.send_message(
                TextMessage(self.room, key, wire)
            )
        except (ValueError, TypeError):
            raise ProviderError("outcome_unknown") from None
        except ProviderError as exc:
            if exc.code in ("access_denied", "rate_limited", "invalid_request", "not_sent"):
                with self.db:
                    self.db.execute("DELETE FROM outgoing WHERE request=?", (key,))
            raise
        with self.db:
            self.db.execute(
                "UPDATE outgoing SET receipt=? WHERE request=?", (receipt, key)
            )
        return {"message_id": receipt}

    def _head(self) -> str | None:
        row = self.db.execute("SELECT ref FROM progress").fetchone()
        return row[0] if row else None

    async def _sync(self) -> None:
        boundary = self._head()
        cursor = None
        seen: set[str] = set()
        pending = []
        newest = None
        while True:
            page = await self.provider.read_changes(cursor)
            for change in page.changes:
                if change.conversation != self.room:
                    raise ProviderError("invalid_page")
                if newest is None:
                    newest = change.event_id
                if change.event_id == boundary:
                    break
                parsed = _HEADER.fullmatch(change.text)
                if parsed and parsed[2] == self.agent and change.author:
                    pending.append(
                        (change.event_id, change.author, parsed[1], parsed[3])
                    )
            else:
                cursor = page.continuation
                if cursor is not None:
                    if cursor in seen or len(seen) >= 999:
                        raise ProviderError("history_gap")
                    seen.add(cursor)
                    continue
                if boundary is not None:
                    raise ProviderError("history_gap")
            break
        if newest is None or newest == boundary:
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self._head() != boundary:
                raise ProviderError("concurrent_read")
            self.db.executemany(
                "INSERT OR IGNORE INTO incoming(ref,author,label,body) VALUES(?,?,?,?)",
                reversed(pending),
            )
            self.db.execute("INSERT OR REPLACE INTO progress VALUES(1,?)", (newest,))

    async def read(self, after: int = 0, limit: int = 25) -> dict:
        if (
            type(after) is not int
            or not 0 <= after < 2**63
            or type(limit) is not int
            or not 1 <= limit <= 50
        ):
            raise ProviderError("invalid_request")
        await self.provider.authorize()
        await self._sync()
        rows = self.db.execute(
            "SELECT seq,ref,author,label,body FROM incoming WHERE seq>? ORDER BY seq LIMIT ?",
            (after, limit),
        ).fetchall()
        return {
            "messages": [
                {
                    "sequence": seq,
                    "message_id": ref,
                    "provider_author": author,
                    "claimed_sender": label,
                    "text": body,
                }
                for seq, ref, author, label, body in rows
            ],
            "after": rows[-1][0] if rows else after,
        }
