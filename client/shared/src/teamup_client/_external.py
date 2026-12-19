"""Durable room history and delivery for one preconfigured external conversation."""

import asyncio
import json
import re
import sqlite3
from hashlib import sha256
from pathlib import Path
from time import time_ns
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid5

from .communication import Change, HistoryRoom, ProviderError, TextMessage
from .ipc import ClientError

_LABEL = r"[A-Za-z0-9_-]{1,32}"
_TARGETS = rf"(?:\*|{_LABEL}(?:,{_LABEL}){{0,15}})"
_HEADER = re.compile(rf"\[TeamUp ({_LABEL}) -> ({_TARGETS})\]\n(.+)", re.DOTALL)

# The declared evidence kinds that carry ordering. Anything else, including an
# unknown value, is read as `none`: an adapter never presents page position as
# evidence the provider does not promise.
_EVIDENCE = ("contract_newest_first", "timestamp")
# Terminal history refusals. Each one stores the refusal state; a transient or
# authorization failure never does.
_REFUSALS = ("history_gap", "invalid_page", "duplicate_reference")
_TIEBREAKS = ("page_position", "arrival")
_PAGE_CAP = 999


class _Row(NamedTuple):
    """One scanned row with the evidence the page it came from declared."""

    change: Change
    order: str
    position: int
    ref: str


def _reference(change: Change) -> str:
    """The opaque provider reference normalized to text, as the checkpoint stores it."""
    ref = change.event_id
    return ref if isinstance(ref, str) else str(ref)


def _digest(parsed: re.Match[str]) -> str:
    """The content of a row, as the stable digest that detects an edit."""
    return sha256("\n".join(parsed.groups()).encode()).hexdigest()


class _Refusal(ProviderError):
    """A history refusal that carries the anomalous reference it must record."""

    def __init__(self, code: str, reference: str | None):
        super().__init__(code)
        self.reference = reference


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
        # Syncs are serialized per mailbox. The timeout bounds a stuck read; the
        # loser retries once after re-reading the first page and then reports
        # `concurrent_read`.
        self.lock_timeout = 10.0
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self.db = sqlite3.connect(database)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS outgoing (
                request TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT
            );
            CREATE TABLE IF NOT EXISTS outgoing_format (
                request TEXT PRIMARY KEY, format TEXT NOT NULL CHECK(format IN ('text','json'))
            );
            CREATE TABLE IF NOT EXISTS incoming (
                seq INTEGER PRIMARY KEY, ref TEXT UNIQUE, author TEXT, label TEXT, body TEXT
            );
            CREATE TABLE IF NOT EXISTS timeline (
                seq INTEGER PRIMARY KEY, ref TEXT UNIQUE, author TEXT, label TEXT, targets TEXT, body TEXT, digest TEXT
            );
            CREATE TABLE IF NOT EXISTS delivered_mentions (
                target TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(target,seq)
            );
            CREATE TABLE IF NOT EXISTS timeline_progress (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), ref TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history_order (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), declared TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history_refusal (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                code TEXT NOT NULL, ref TEXT, time INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history_acknowledged (
                ref TEXT PRIMARY KEY, time INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history_skipped (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                from_ref TEXT, to_ref TEXT, time INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history_edits (
                ref TEXT PRIMARY KEY, count INTEGER NOT NULL
            );
        """)
        # A mailbox created before the last-seen content digest keeps its rows.
        # The column is added in place, and a missing digest seeds from the
        # stored content, so an upgrade cannot double-count an edit.
        if "digest" not in {
            row[1] for row in self.db.execute("PRAGMA table_info(timeline)")
        }:
            self.db.execute("ALTER TABLE timeline ADD COLUMN digest TEXT")
            self.db.commit()
        # Rows written before receipt_format existed were decoded by prefix
        # sniffing; migrate them atomically into the separate format table so a
        # crash can never leave a JSON receipt reading as plain text.
        with self.db:
            self.db.execute(
                """
                INSERT OR IGNORE INTO outgoing_format (request, format)
                SELECT request, 'json' FROM outgoing
                WHERE receipt IS NOT NULL AND substr(receipt, 1, 1) IN ('{', '[')
                """
            )

    def close(self) -> None:
        self.db.close()

    async def send(self, target: str, text: str, request_id: str) -> dict:
        if not isinstance(target, str) or not re.fullmatch(_LABEL, target):
            raise ProviderError("invalid_request")
        return await self.post(self.agent, target, text, request_id)

    async def post(self, sender: str, target: str, text: str, request_id: str) -> dict:
        if (
            not all(isinstance(v, str) for v in (target, text, request_id))
            or not re.fullmatch(_TARGETS, target)
            or not re.fullmatch(_LABEL, sender)
            or not text.strip()
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", request_id)
            or len(text.encode()) > 3000
            or "<!" in text
            or "<@" in text
        ):
            raise ProviderError("invalid_request")
        wire = f"[TeamUp {sender} -> {target}]\n{text}"
        digest = sha256(wire.encode()).hexdigest()
        scope = self.scope if sender == self.agent else f"{self.scope}/{sender}"
        key = str(uuid5(NAMESPACE_URL, f"{scope}/{request_id}"))
        await self.provider.authorize()
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO outgoing (request, digest, receipt) VALUES(?,?,NULL)", (key, digest)
            )
            if not inserted.rowcount:
                previous, receipt = self.db.execute(
                    "SELECT digest,receipt FROM outgoing WHERE request=?", (key,)
                ).fetchone()
                if previous != digest:
                    raise ProviderError("conflict")
                if receipt is None:
                    raise ProviderError("outcome_unknown")
                row = self.db.execute(
                    "SELECT format FROM outgoing_format WHERE request=?", (key,)
                ).fetchone()
                receipt_format = row[0] if row is not None else "text"
                return {
                    "message_id": (
                        json.loads(receipt) if receipt_format == "json" else receipt
                    )
                }
        try:
            receipt = await self.provider.send_message(
                TextMessage(self.room, key, wire)
            )
        except (ValueError, TypeError):
            raise ProviderError("outcome_unknown") from None
        except (ProviderError, ClientError) as exc:
            if exc.code in (
                "access_denied",
                "rate_limited",
                "invalid_request",
                "not_sent",
            ):
                with self.db:
                    self.db.execute("DELETE FROM outgoing WHERE request=?", (key,))
            raise
        receipt_format = "text" if isinstance(receipt, str) else "json"
        stored = (
            receipt
            if isinstance(receipt, str)
            else json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False)
        )
        with self.db:
            self.db.execute(
                "UPDATE outgoing SET receipt=? WHERE request=?", (stored, key)
            )
            self.db.execute(
                """
                INSERT INTO outgoing_format (request, format) VALUES (?, ?)
                ON CONFLICT(request) DO UPDATE SET format=excluded.format
                """,
                (key, receipt_format),
            )
        return {"message_id": receipt}

    def _head(self) -> str | None:
        row = self.db.execute("SELECT ref FROM timeline_progress").fetchone()
        return row[0] if row else None

    def _acknowledged(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT ref FROM history_acknowledged")}

    def _declared(self) -> str:
        row = self.db.execute("SELECT declared FROM history_order").fetchone()
        return row[0] if row and row[0] in _EVIDENCE else "none"

    def _refusal(self) -> tuple[str, str | None] | None:
        row = self.db.execute("SELECT code,ref FROM history_refusal").fetchone()
        return (row[0], row[1]) if row else None

    def _declare(self, declared: str) -> None:
        """Record the declared evidence of the applied page.

        The caller owns the transaction, so a refused page rolls the recorded
        declaration back with the page.
        """
        row = self.db.execute("SELECT declared FROM history_order").fetchone()
        if row and row[0] == declared:
            return
        self.db.execute("INSERT OR REPLACE INTO history_order VALUES(1,?)", (declared,))

    def _window(self, first_page_rows: int) -> int:
        """The adapter-declared lookback window, defaulting to one provider page."""
        declared = getattr(self.provider, "lookback_window", None)
        if type(declared) is int and declared > 0:
            return declared
        return max(first_page_rows, 1)

    def _tiebreak(self, declared: str) -> str:
        tiebreak = getattr(self.provider, "tiebreak", None)
        if tiebreak in _TIEBREAKS:
            return tiebreak
        return "page_position" if declared == "contract_newest_first" else "arrival"

    @staticmethod
    def _evidenced(row: _Row) -> bool:
        """True when the row carries evidence that can move the head.

        A page that declares no evidence carries none, even when a row happens
        to hold a timestamp the adapter never promised as ordering evidence.
        """
        if row.order == "contract_newest_first":
            return True
        return row.order == "timestamp" and row.change.ordered_at is not None

    @staticmethod
    def _newer(candidate: _Row, current: _Row) -> bool:
        """True when the candidate is strictly newer than the current row by evidence.

        Equal evidence is a tie and never newer, so a tie never moves the head.
        A row from a page that declares no evidence carries none, so it can never
        be shown newer.
        """
        if candidate.order == "none" or current.order == "none":
            return False
        first, second = candidate.change.ordered_at, current.change.ordered_at
        if first is not None and second is not None:
            return first != second and first > second
        if (
            candidate.order == "contract_newest_first"
            and current.order == "contract_newest_first"
        ):
            return candidate.position < current.position
        return False

    @staticmethod
    def _tied(first: _Row, second: _Row) -> bool:
        """True when two rows carry equal evidence, which orders by the tiebreak."""
        if first.order == "none" or second.order == "none":
            return False
        one, two = first.change.ordered_at, second.change.ordered_at
        return one is not None and two is not None and one == two

    async def _scan(self, boundary: str | None) -> tuple[list[_Row], int | None, str]:
        """Read the provider pages up to and behind the stored head."""
        rows: list[_Row] = []
        boundary_at: int | None = None
        declared = "none"
        window = 1
        cursor = None
        seen: set[str] = set()
        first = True
        while True:
            page = await self.provider.read_changes(cursor)
            order = page.order if page.order in _EVIDENCE else "none"
            if first:
                declared, window, first = order, self._window(len(page.changes)), False
            stop = False
            for change in page.changes:
                if change.conversation != self.room:
                    # Never record another conversation's reference.
                    raise _Refusal("invalid_page", None)
                ref = _reference(change)
                if (
                    order != "none"
                    and change.ordered_at is not None
                    and type(change.ordered_at) is not int
                ):
                    raise _Refusal("invalid_page", ref)
                if boundary_at is None and boundary is not None and ref == boundary:
                    boundary_at = len(rows)
                rows.append(_Row(change, order, len(rows), ref))
                if (
                    declared != "none"
                    and boundary_at is not None
                    and len(rows) - 1 - boundary_at >= window
                ):
                    stop = True
                    break
            if stop or (declared == "none" and boundary_at is not None):
                # `order none` keeps today's head: the scan does not continue
                # past the stored head, and the rows it has already read behind
                # the head on the head's page are stored.
                break
            cursor = page.continuation
            if cursor is None:
                if boundary is not None and boundary_at is None:
                    raise _Refusal("history_gap", boundary)
                break
            if cursor in seen or len(seen) >= _PAGE_CAP:
                raise _Refusal("history_gap", boundary)
            seen.add(cursor)
        return rows, boundary_at, declared

    def _plan(
        self,
        rows: list[_Row],
        boundary: str | None,
        boundary_at: int | None,
        declared: str,
    ) -> tuple[str | None, list[_Row]]:
        """Decide the new head and the rows to store, refusing a detectable gap."""
        acknowledged = self._acknowledged()
        if declared == "none":
            # Today's best-effort head: the first row of the first page. It is
            # not an ordering claim, so a late row behind it moves nothing.
            head = rows[0].ref if rows else boundary
            insert = [row for row in reversed(rows) if row.ref not in acknowledged]
            return head, insert
        head_row = None
        if boundary_at is not None:
            head_row = rows[boundary_at]
            for row in rows[boundary_at + 1 :]:
                if row.ref in acknowledged:
                    continue
                if self._newer(row, head_row):
                    # A row newer by evidence positioned behind the boundary is
                    # a detectable regression.
                    raise _Refusal("history_gap", row.ref)
        candidate = None
        for row in rows[:boundary_at] if boundary_at is not None else rows:
            if row.ref in acknowledged or not self._evidenced(row):
                continue
            if candidate is None or self._newer(row, candidate):
                candidate = row
        head = boundary
        if candidate is not None and (
            head_row is None or self._newer(candidate, head_row)
        ):
            head = candidate.ref
        insert = [row for row in reversed(rows) if row.ref not in acknowledged]
        return head, self._ordered(insert, declared)

    def _ordered(self, rows: list[_Row], declared: str) -> list[_Row]:
        """Equal evidence orders by the adapter's declared tiebreak."""
        if self._tiebreak(declared) != "arrival":
            return rows
        ordered: list[_Row] = []
        group: list[_Row] = []
        for row in rows:
            if group and self._tied(row, group[-1]):
                group.append(row)
                continue
            ordered.extend(reversed(group))
            group = [row]
        ordered.extend(reversed(group))
        return ordered

    def _write(self, rows: list[_Row], head: str | None, boundary: str | None) -> None:
        """Store the planned rows and the new head. The caller owns the transaction."""
        for row in rows:
            change = row.change
            ref = row.ref
            parsed = _HEADER.fullmatch(change.text)
            stored = self.db.execute(
                "SELECT author,label,targets,body,digest FROM timeline WHERE ref=?",
                (ref,),
            ).fetchone()
            if stored is not None:
                # The first stored row wins. A different author is an anomaly; a
                # different body is an edit that keeps the stored content.
                if stored[0] != change.author:
                    raise _Refusal("duplicate_reference", ref)
                if parsed and change.author and stored[1:4] != tuple(parsed.groups()):
                    # Only a transition of the last-seen content counts, so a
                    # rescan of the same edit never inflates the counter.
                    digest = _digest(parsed)
                    if stored[4] != digest:
                        self.db.execute(
                            "UPDATE timeline SET digest=? WHERE ref=?", (digest, ref)
                        )
                        self.db.execute(
                            "INSERT INTO history_edits(ref,count) VALUES(?,1) "
                            "ON CONFLICT(ref) DO UPDATE SET count=count+1",
                            (ref,),
                        )
                continue
            if not (parsed and change.author):
                continue
            self.db.execute(
                "INSERT INTO timeline(ref,author,label,targets,body,digest) "
                "VALUES(?,?,?,?,?,?)",
                (ref, change.author, parsed[1], parsed[2], parsed[3], _digest(parsed)),
            )
            if self.agent in parsed[2].split(","):
                self.db.execute(
                    "INSERT OR IGNORE INTO incoming(ref,author,label,body) VALUES(?,?,?,?)",
                    (ref, change.author, parsed[1], parsed[3]),
                )
        if head is not None and head != boundary:
            self.db.execute(
                "INSERT OR REPLACE INTO timeline_progress VALUES(1,?)", (head,)
            )

    def _record(self, error: ProviderError) -> None:
        """Store the refusal state in its own transaction, after the rollback."""
        if error.code not in _REFUSALS:
            return
        previous = self.db.execute("SELECT time FROM history_refusal").fetchone()
        # A fresh refusal is always strictly newer, so a failed re-baseline
        # cannot look like the state it replaced.
        now = max(time_ns() // 1000, (previous[0] + 1) if previous else 0)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO history_refusal VALUES(1,?,?,?)",
                (error.code, getattr(error, "reference", None), now),
            )

    def _gate(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    async def _enter(self) -> asyncio.Lock | None:
        lock = self._gate()
        try:
            await asyncio.wait_for(lock.acquire(), self.lock_timeout)
        except TimeoutError:
            return None
        return lock

    async def _sync(self) -> None:
        for attempt in (0, 1):
            lock = await self._enter()
            if lock is None:
                # The loser retries once after re-reading the first page.
                if attempt:
                    raise ProviderError("concurrent_read")
                continue
            try:
                refusal = self._refusal()
                if refusal is not None:
                    # Nothing auto-rebaselines: only the owner's single explicit
                    # action clears the stored refusal, so a sync raises it
                    # before any provider read.
                    raise ProviderError(refusal[0])
                boundary = self._head()
                try:
                    rows, boundary_at, declared = await self._scan(boundary)
                    head, insert = self._plan(rows, boundary, boundary_at, declared)
                    if not insert and (head is None or head == boundary):
                        return
                    with self.db:
                        self.db.execute("BEGIN IMMEDIATE")
                        if self._head() != boundary:
                            raise ProviderError("concurrent_read")
                        # Inside the page transaction, so a refused page leaves
                        # the recorded declaration unchanged.
                        self._declare(declared)
                        self._write(insert, head, boundary)
                except ProviderError as error:
                    self._record(error)
                    if error.code == "concurrent_read" and not attempt:
                        continue
                    raise
                return
            finally:
                lock.release()
        raise ProviderError("concurrent_read")

    async def _skip(self) -> None:
        """Move to the provider's current newest row and record the skipped range."""
        boundary = self._head()
        try:
            page = await self.provider.read_changes(None)
            order = page.order if page.order in _EVIDENCE else "none"
            rows: list[_Row] = []
            for change in page.changes:
                if change.conversation != self.room:
                    raise _Refusal("invalid_page", None)
                rows.append(_Row(change, order, len(rows), _reference(change)))
            if not rows:
                raise ProviderError("history_gap")
            pool = [row for row in rows if self._evidenced(row)] or rows
            newest = pool[0]
            for row in pool[1:]:
                if self._newer(row, newest):
                    newest = row
            insert = [] if newest.ref in self._acknowledged() else [newest]
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self._head() != boundary:
                    raise ProviderError("concurrent_read")
                self._declare(order)
                self._write(insert, newest.ref, boundary)
                self.db.execute(
                    "INSERT OR REPLACE INTO history_skipped VALUES(1,?,?,?)",
                    (boundary, newest.ref, time_ns() // 1000),
                )
                self.db.execute("DELETE FROM history_refusal")
        except ProviderError as error:
            self._record(error)
            raise

    async def rebaseline(self, *, skip: bool = False) -> None:
        """The owner's single explicit action: clear the refusal and rescan.

        It acknowledges the anomalous reference, so later scans skip it. Skip is
        a parameter of this one action, not a second action: for a stored head
        that is no longer found it moves to the provider's current newest row
        and records the skipped range in the status output.
        """
        await self.provider.authorize()
        refusal = self.db.execute("SELECT code,ref FROM history_refusal").fetchone()
        head = self._head()
        with self.db:
            self.db.execute("DELETE FROM history_refusal")
            if refusal and refusal[1] and (
                refusal[0] == "duplicate_reference"
                or (refusal[0] == "history_gap" and refusal[1] != head)
            ):
                self.db.execute(
                    "INSERT OR IGNORE INTO history_acknowledged VALUES(?,?)",
                    (refusal[1], time_ns() // 1000),
                )
        try:
            await self._sync()
        except ProviderError as error:
            if not skip or error.code != "history_gap":
                raise
            await self._skip()

    def status(self) -> dict:
        """The stored refusal state, acknowledgements, skipped range and ordering.

        `ordering` is the declaration of the last applied page: a no-op sync
        returns before the transaction, so a declaration that changed without
        new rows is recorded on the next applied page.
        """
        declared = self._declared()
        refusal = self.db.execute("SELECT code,ref,time FROM history_refusal").fetchone()
        skipped = self.db.execute(
            "SELECT from_ref,to_ref,time FROM history_skipped"
        ).fetchone()
        state = None
        if refusal is not None:
            state = {"code": refusal[0], "reference": refusal[1], "time": refusal[2]}
            if refusal[0] == "invalid_page" and refusal[1]:
                # A malformed row is an adapter defect, not an anomaly, so it
                # has no re-baseline exit before the adapter is fixed.
                state["requires"] = "adapter_fix"
        return {
            "ordering": "unsupported" if declared == "none" else declared,
            "head": self._head(),
            "refusal": state,
            "acknowledged": [
                row[0]
                for row in self.db.execute("SELECT ref FROM history_acknowledged")
            ],
            "skipped": (
                None
                if skipped is None
                else {"from": skipped[0], "to": skipped[1], "time": skipped[2]}
            ),
            "edits": {
                row[0]: row[1]
                for row in self.db.execute("SELECT ref,count FROM history_edits")
            },
        }

    async def synchronize(self) -> str:
        await self.provider.authorize()
        await self._sync()
        return self.provider.author_id

    def unread_count(self, label):
        return self.db.execute(
            """
            SELECT count(*) FROM timeline t
            WHERE instr(','||t.targets||',', ','||?||',')>0
            AND NOT EXISTS (SELECT 1 FROM delivered_mentions d WHERE d.target=? AND d.seq=t.seq)
        """,
            (label, label),
        ).fetchone()[0]

    def mentions(self, label, *, after, limit):
        rows = self.timeline(target=label, after=after, limit=limit)
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO delivered_mentions(target,seq) VALUES(?,?)",
                ((label, row[0]) for row in rows),
            )
        return rows

    def timeline(
        self, *, after=0, before=None, limit=50, target=None, query="", ref=None
    ):
        where = ["seq>?", "instr(lower(body),lower(?))>0"]
        args = [after, query]
        if before is not None:
            where.append("seq<?")
            args.append(before)
        if target is not None:
            where.append("instr(','||targets||',', ','||?||',')>0")
            args.append(target)
        if ref is not None:
            where.append("ref=?")
            args.append(ref)
        order = "DESC" if before is not None else "ASC"
        sql = (
            "SELECT seq, ref, author, label, targets, body FROM timeline WHERE "
            + " AND ".join(where)
            + " ORDER BY seq "
            + order
            + " LIMIT ?"
        )
        rows = self.db.execute(sql, [*args, limit]).fetchall()
        return rows[::-1] if before is not None else rows

    def speakers(self):
        return self.db.execute(
            "SELECT DISTINCT author,label FROM timeline ORDER BY author,label"
        ).fetchall()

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
