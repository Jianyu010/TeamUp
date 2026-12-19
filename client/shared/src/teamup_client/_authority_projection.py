"""Ordered one-way public copies. See docs/modules/authority-projection.md."""

import asyncio
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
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
STALL_AFTER_SECONDS = 300
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 600
# Per-row evidence. Absent columns are added on open; nothing is fabricated.
_EVIDENCE_COLUMNS = {
    "pending_since": "TEXT",
    "reconcile_attempts": "INTEGER NOT NULL DEFAULT 0",
    "last_reconcile_at": "TEXT",
    "last_evidence_at": "TEXT",
    "last_evidence": "TEXT",
    "reason_code": "TEXT",
    "attempts": "TEXT",
}
# A row ends here. The last successful evidence stays until the next operation resets it.
_ROW_RESET = (
    "pending=NULL, operation=NULL, digest=NULL, pending_since=NULL, "
    "reconcile_attempts=0, last_reconcile_at=NULL, reason_code=NULL, attempts=NULL"
)


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def initialize_projection(state_path: Path) -> str:
    """Create a fresh projection only during explicit profile provisioning."""
    private_directory(state_path)
    path = state_path / "projection.sqlite3"
    projection_id = str(uuid4())
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    columns = "".join(f", {name} {definition}" for name, definition in _EVIDENCE_COLUMNS.items())
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(f"""
            CREATE TABLE projection(
              singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
              projection_id TEXT NOT NULL, pin TEXT,
              cursor INTEGER NOT NULL DEFAULT 0, pending INTEGER,
              operation TEXT, digest BLOB, fenced INTEGER NOT NULL DEFAULT 0{columns}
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
        self._intent = 0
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
                present = {
                    row["name"] for row in self._db.execute("PRAGMA table_info(projection)")
                }
                for name, definition in _EVIDENCE_COLUMNS.items():
                    if name not in present:
                        self._db.execute(f"ALTER TABLE projection ADD COLUMN {name} {definition}")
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

    @property
    def busy(self) -> bool:
        """Whether a pass currently holds the lock, so a timer can coalesce."""
        return self._lock.locked()

    def _state(self) -> sqlite3.Row:
        return self._db.execute("SELECT * FROM projection WHERE singleton=1").fetchone()

    def _age(self, row: sqlite3.Row) -> float | None:
        since = _parse(row["pending_since"])
        if since is None:
            return None
        # Wall-clock time: a backwards step must never report a negative age.
        return max(0.0, (datetime.now(UTC) - since).total_seconds())

    def _next_retry(self, row: sqlite3.Row) -> str | None:
        if row["pending"] is None:
            return None
        base = _parse(row["last_reconcile_at"]) or _parse(row["pending_since"])
        if base is None:
            return None
        attempts = max(int(row["reconcile_attempts"] or 0) - 1, 0)
        delay = min(RETRY_BASE_SECONDS * 2**attempts, RETRY_MAX_SECONDS)
        return _stamp(base + timedelta(seconds=delay))

    def _evidence(self, row: sqlite3.Row) -> dict | None:
        raw = row["last_evidence"]
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def _stalled(self, row: sqlite3.Row) -> bool:
        evidence = self._evidence(row)
        if row["pending"] is None or evidence is None or evidence.get("marker_in_page") is not False:
            return False
        age = self._age(row)
        return age is not None and age >= STALL_AFTER_SECONDS

    def status(self) -> dict:
        """Owner-only diagnostics. Reading them has no side effects."""
        row = self._state()
        state = "ready" if self._available else "unavailable"
        if row["fenced"]:
            state = "fenced"
        elif row["pending"] is not None:
            state = "stalled" if self._stalled(row) else "uncertain"
        evidence = self._evidence(row) or {}
        return {
            "state": state,
            "cursor": row["cursor"],
            "pending": row["pending"],
            "pending_since": row["pending_since"],
            "pending_age_seconds": self._age(row) if row["pending"] is not None else None,
            "reconcile_attempts": row["reconcile_attempts"],
            "last_reconcile_at": row["last_reconcile_at"],
            "last_evidence_at": row["last_evidence_at"],
            "marker_in_page": evidence.get("marker_in_page"),
            "page_count": evidence.get("page_count"),
            "page_size": evidence.get("page_size"),
            "more_history": evidence.get("more_history"),
            # One newest page cannot prove a distance.
            "distance": None,
            "reason_code": row["reason_code"],
            "next_retry_at": self._next_retry(row),
        }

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

    def _advance(
        self, message_id: int, *, reason: str | None = None, expect: tuple | None = None
    ) -> bool:
        """Advance the cursor in one transaction, optionally only for an exact row."""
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
            if expect is None:
                applied = self._db.execute(
                    f"UPDATE projection SET cursor=?, {_ROW_RESET}", (message_id,)
                )
            else:
                # Compare-and-set: a concurrent change must never be overwritten.
                applied = self._db.execute(
                    f"UPDATE projection SET cursor=?, {_ROW_RESET} "
                    "WHERE singleton=1 AND pending IS ? AND operation IS ? AND attempts IS ?",
                    (message_id, *expect),
                )
            return applied.rowcount == 1

    def _fence(self) -> None:
        with self._db:
            self._db.execute("UPDATE projection SET fenced=1")
        raise ProviderError("pin_mismatch")

    def _record_baseline(self) -> None:
        with self._db:
            self._db.execute(
                "UPDATE projection SET pending_since=?, reason_code=COALESCE(reason_code, ?) "
                "WHERE singleton=1 AND pending_since IS NULL",
                (_now(), "legacy_baseline"),
            )

    def _note_attempt(self, reason: str | None) -> None:
        with self._db:
            self._db.execute(
                "UPDATE projection SET reconcile_attempts = reconcile_attempts + 1, "
                "last_reconcile_at = ?, reason_code = ?",
                (_now(), reason),
            )

    def _record_evidence(self, page, found: bool) -> None:
        evidence = {
            "page_count": 1,
            "page_size": len(page.changes),
            "more_history": page.continuation is not None,
            "marker_in_page": found,
        }
        with self._db:
            self._db.execute(
                "UPDATE projection SET last_evidence_at = ?, last_evidence = ?",
                (_now(), json.dumps(evidence)),
            )

    def _attempt_pairs(self, row: sqlite3.Row) -> list[tuple[str, str]]:
        """Every attempt for this row. Metadata can confirm; it never authorizes a resend."""
        pairs: list[tuple[str, str]] = []
        raw = row["attempts"]
        if raw:
            try:
                stored = json.loads(raw)
            except ValueError:
                stored = []
            if isinstance(stored, list):
                for item in stored:
                    if isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) for x in item):
                        pairs.append((item[0], item[1]))
        if not pairs and row["operation"] and row["digest"]:
            pairs.append((row["operation"], bytes(row["digest"]).hex()))
        return pairs

    def _definite_codes(self) -> frozenset[str]:
        """Codes an adapter proves mean the provider did not accept the message."""
        declared = getattr(self._provider, "definite_non_acceptance", ())
        if isinstance(declared, (set, frozenset, tuple, list)):
            return frozenset(code for code in declared if isinstance(code, str))
        return frozenset()

    def _still_authorized(self, row: sqlite3.Row) -> bool:
        """Recheck core authority and row eligibility after awaited provider I/O."""
        try:
            following = self._core.next_public_projection(
                self._token, self.room_id, row["cursor"]
            )
        except CollaborationError as exc:
            # Record the reason, then let the pass classify it: a history gap
            # fences immediately, exactly as one found before the read does.
            self._note_attempt(f"authority_{exc.code}")
            raise
        pending = row["pending"]
        if following is not None and pending is not None and following["message_id"] != pending:
            self._fence()
        current = self._state()
        return (
            current["pending"] == pending
            and current["operation"] == row["operation"]
            and current["attempts"] == row["attempts"]
        )

    async def _reconcile(self, row: sqlite3.Row, *, before_post: bool = False) -> None:
        await self._provider.authorize()
        if self._provider.author_id != self._author:
            self._fence()
        try:
            page = await self._provider.read_changes(None)
        except (ProviderError, OSError) as exc:
            code = getattr(exc, "code", None) or "unavailable"
            self._note_attempt(f"page_{code}")
            if before_post:
                # The foreign-writer check could not run: never post on an unread page.
                raise
            # A page error is not a miss: the row stays uncertain with a reason.
            return
        if not self._still_authorized(row):
            # Authority or eligibility changed during the awaited read. Keep the
            # pending row and the cursor, and record nothing that would confirm it.
            return
        pairs = self._attempt_pairs(row)
        operations = {operation for operation, _ in pairs}
        digests = dict(pairs)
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
            if match[4] in operations:
                if sha256(event.text.encode()).hexdigest() != digests[match[4]]:
                    self._fence()
                found = True
        # The whole bounded page is inspected for a foreign writer before advancing.
        self._note_attempt(None if found else "marker_absent")
        self._record_evidence(page, found)
        if not found:
            return
        current = self._state()
        expect = (row["pending"], row["operation"], row["attempts"])
        if (current["pending"], current["operation"], current["attempts"]) != expect:
            # Another pass owns the row now.
            return
        self._advance(row["pending"], expect=expect)

    async def _post(self, message_id: int, operation: str, text: str) -> None:
        digest = sha256(text.encode()).digest()
        with self._db:
            self._db.execute(
                "UPDATE projection SET pending=?, operation=?, digest=?, pending_since=?, "
                "reconcile_attempts=0, last_reconcile_at=NULL, last_evidence_at=NULL, "
                "last_evidence=NULL, reason_code=NULL, attempts=?",
                (message_id, operation, digest, _now(), json.dumps([[operation, digest.hex()]])),
            )
        try:
            ref = await self._provider.send_message(
                TextMessage(self._group, operation, text)
            )
        except ProviderError as exc:
            if exc.code == "invalid_request":
                self._advance(message_id, reason="invalid_request")
                return
            if exc.code in self._definite_codes():
                # Proven non-acceptance: the row stays eligible for a later authorized retry.
                with self._db:
                    self._db.execute(
                        "UPDATE projection SET pending=NULL, operation=NULL, digest=NULL, "
                        "pending_since=NULL, reconcile_attempts=0, last_reconcile_at=NULL, "
                        "last_evidence_at=NULL, last_evidence=NULL, attempts=NULL, reason_code=?",
                        (exc.code,),
                    )
                raise
            # Unknown by default: keep the head-of-line fence and never resend on absence.
            with self._db:
                self._db.execute("UPDATE projection SET reason_code=?", (exc.code,))
            raise
        if not isinstance(ref, str) or not ref:
            with self._db:
                self._db.execute("UPDATE projection SET reason_code=?", ("outcome_unknown",))
            raise ProviderError("outcome_unknown")
        self._advance(message_id)

    async def _pass(self, post: bool) -> None:
        checked_writer = False
        self._available = True
        try:
            while True:
                row = self._state()
                # Core authorization and the history-gap fence run before any provider I/O.
                message = self._core.next_public_projection(
                    self._token, self.room_id, row["cursor"]
                )
                if row["pending"] is not None:
                    if row["pending_since"] is None:
                        # A legacy row records its first observation, never a send time.
                        self._record_baseline()
                        row = self._state()
                    if message is not None and message["message_id"] != row["pending"]:
                        self._fence()
                    # An authorized None or a matching pending row may reconcile.
                    await self._reconcile(row)
                    if self._state()["pending"] is not None:
                        return
                    checked_writer = True
                    continue
                if message is None or not post:
                    # Nothing to confirm, or a reconciliation-only pass never posts.
                    return
                message_id = message["message_id"]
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
                    await self._reconcile(row, before_post=True)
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

    @property
    def pending_intent(self) -> str | None:
        """The strongest request that arrived while a pass held the lock."""
        return {0: None, 1: "reconcile", 2: "post"}.get(self._intent)

    async def flush(self, *, post: bool = True) -> dict:
        """Run one serialized pass. `post=False` is reconciliation-only.

        A foreground request waits for the lock, so a timer holding it never
        drops a mapped send; the timer coalesces only its own reads and can
        never grant posting authority.
        """
        self._intent = max(self._intent, 2 if post else 1)
        async with self._lock:
            self._intent = 0
            if not self._state()["fenced"]:
                await self._pass(post)
            return self.status()
