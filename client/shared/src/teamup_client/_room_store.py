"""Client-owned SQLite room projections and command intents."""

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from hashlib import sha256
from itertools import groupby
from pathlib import Path
from uuid import UUID, uuid4

from ._local import private_directory, private_file


@dataclass(frozen=True)
class RoomScope:
    server_profile: str
    server_generation: str
    account_id: str
    member_id: str
    room_id: str
    membership_id: str


@dataclass(frozen=True)
class RoomChange:
    collection: str
    entity_id: str
    record: dict[str, object] | None


@dataclass(frozen=True)
class RoomProjection:
    revision: str
    cursor: str | None
    records: tuple[RoomChange, ...]


@dataclass(frozen=True)
class CommandScope:
    server_profile: str
    account_id: str
    member_id: str
    room_id: str

    @property
    def actor(self) -> str:
        return json.dumps(astuple(self)[:3], separators=(",", ":"))


@dataclass(frozen=True)
class StoredCommand:
    operation_id: str
    room_id: str
    generation: str
    membership_id: str | None
    intent: str
    request: dict | None
    attempts: int
    blocked: bool
    receipt: dict | None
    state: str = "never_sent"
    reason: str | None = None
    refusal_code: str | None = None
    chat_mark: str | None = None

    @property
    def board_recovery(self) -> bool:
        return self.blocked and self.reason == "board_changed" and self.request is not None


@dataclass(frozen=True)
class MessageOrigin:
    binding: str
    epoch: int
    incarnation: str


def _current_message(rows: list[sqlite3.Row]) -> str | None:
    """Older writers can leave unlinked refusals. Never guess their order."""
    holders = [r["operation_id"] for r in rows if r["rejection"] is None]
    if holders:
        return holders[0] if len(holders) == 1 else None
    links = {r["operation_id"]: r["predecessor"] for r in rows}
    ends = links.keys() - set(links.values())
    if len(ends) != 1:
        return None
    end = current = ends.pop()
    while current in links:
        current = links.pop(current)
    return end if current is None and not links else None


def _upgrade_message_details(db: sqlite3.Connection, columns: set[str]) -> None:
    for name in ("origin_binding", "incarnation", "created_at", "operation_ref", "predecessor", "binding_epoch", "message_key_hash"):
        if name not in columns:
            sql_type = "INTEGER" if name == "binding_epoch" else "TEXT"
            db.execute(f"ALTER TABLE room_commands ADD COLUMN {name} {sql_type}")
    db.execute("""
        UPDATE room_commands SET operation_ref = lower(hex(randomblob(16)))
        WHERE kind = 'send_message' AND operation_ref IS NULL
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS room_message_reference_index
        ON room_commands(operation_ref) WHERE operation_ref IS NOT NULL
    """)


@contextmanager
def open_room_store(socket_path: Path) -> Iterator["RoomStore"]:
    private_directory(socket_path.parent)
    path = socket_path.with_name(f"{socket_path.name}.rooms.sqlite3")
    os.close(private_file(path, create=True))
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA secure_delete = ON")
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS room_scopes (
                scope TEXT PRIMARY KEY,
                revision TEXT NOT NULL,
                cursor TEXT
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS room_records (
                scope TEXT NOT NULL REFERENCES room_scopes(scope) ON DELETE CASCADE,
                collection TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                record TEXT NOT NULL,
                PRIMARY KEY (scope, collection, entity_id)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS direct_send_marks (
                key_hash TEXT PRIMARY KEY,
                chat_mark TEXT,
                uncertain INTEGER NOT NULL DEFAULT 0
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS room_commands (
                operation_id TEXT PRIMARY KEY,
                actor TEXT NOT NULL,
                room_id TEXT NOT NULL,
                generation TEXT NOT NULL,
                membership_id TEXT,
                kind TEXT NOT NULL,
                retry_key TEXT,
                intent TEXT NOT NULL,
                request_fingerprint TEXT NOT NULL,
                request TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                automatic_attempted INTEGER NOT NULL DEFAULT 0,
                blocked INTEGER NOT NULL DEFAULT 0,
                rejection TEXT,
                receipt TEXT,
                released INTEGER NOT NULL DEFAULT 0
            ) WITHOUT ROWID;
            CREATE UNIQUE INDEX IF NOT EXISTS room_command_queue
                ON room_commands (actor, room_id)
                WHERE blocked = 0 AND rejection IS NULL AND receipt IS NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS room_command_retry_key
                ON room_commands (actor, kind, retry_key)
                WHERE retry_key IS NOT NULL AND rejection IS NULL;
            CREATE INDEX IF NOT EXISTS room_command_intent
                ON room_commands (actor, room_id, kind, intent);
        """)
        # The schema check and additive migration share the writer lock. Older
        # writers name their columns, so their inserts may still have null state.
        with db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(room_commands)")}
            for column in ("state", "reason", "refusal_code"):
                if column not in columns:
                    db.execute(f"ALTER TABLE room_commands ADD COLUMN {column} TEXT")
            for name, kind in (("chat_mark", "TEXT"), ("mark_attempt", "INTEGER")):
                if name not in columns:
                    db.execute(f"ALTER TABLE room_commands ADD COLUMN {name} {kind}")
            _upgrade_message_details(db, columns)
            db.execute("""
                UPDATE room_commands SET state = CASE
                    WHEN receipt IS NOT NULL THEN 'confirmed'
                    WHEN rejection IS NOT NULL THEN 'refused'
                    WHEN attempts > 0 THEN 'unknown'
                    WHEN blocked THEN 'refused' ELSE 'never_sent' END,
                    reason = COALESCE(reason, rejection)
                WHERE state IS NULL
            """)
            # An older writer sets only the block bit. A previous temporary
            # read failure is not evidence of why recovery ended.
            db.execute("""
                UPDATE room_commands SET reason = 'legacy_unclassified',
                    state = CASE WHEN receipt IS NOT NULL THEN 'confirmed'
                                 WHEN attempts > 0 THEN 'unknown' ELSE 'refused' END,
                    request = NULL, attempts = attempts + (attempts > 0 AND receipt IS NULL)
                WHERE blocked = 1 AND rejection IS NULL AND
                    (reason IS NULL OR reason = 'unavailable'
                     OR (reason = 'board_changed' AND request IS NULL AND receipt IS NULL))
            """)
        yield RoomStore(db)


def _scope_key(scope: RoomScope) -> str:
    return json.dumps(astuple(scope), separators=(",", ":"))


class RoomStore:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def find_command(
        self, scope: CommandScope, kind: str, retry_key: str | None, intent: str, *, include_closed: bool = False,
    ) -> StoredCommand | None:
        selector = (
            ("retry_key = ?", (retry_key,))
            if retry_key is not None
            else (
                "room_id = ? AND intent = ? AND retry_key IS NULL AND released = 0",
                (scope.room_id, intent),
            )
        )
        where = f"actor = ? AND kind = ? AND rejection IS NULL AND {selector[0]}"
        if kind == "acknowledge_board" and retry_key is None and not include_closed:
            # Keep a confirmed acknowledgement until its result is released or blocked.
            where += " AND NOT (blocked = 1 AND attempts > 0)"
        return self._get_command(where, (scope.actor, kind, *selector[1]))

    def reviewable_draft(
        self, scope: CommandScope, kind: str, retry_key: str | None, intent: str
    ) -> StoredCommand | None:
        return self._get_command(
            """actor = ? AND kind = ? AND retry_key IS ? AND blocked = 0
               AND rejection IS NOT NULL AND request IS NOT NULL AND receipt IS NULL
               AND (retry_key IS NOT NULL OR (room_id = ? AND intent = ?))""",
            (scope.actor, kind, retry_key, scope.room_id, intent),
        )

    def worker_answer(self, scope: CommandScope, retry_key: str, *, give_up: bool) -> str:
        """Leave a receipt intact, or retain the key without the message body."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("""
                SELECT operation_id, receipt IS NOT NULL, blocked, request IS NULL
                FROM room_commands WHERE actor=? AND room_id=? AND kind='send_message'
                  AND retry_key=? AND (rejection IS NULL OR request IS NOT NULL)
            """, (scope.actor, scope.room_id, retry_key)).fetchone()
            if row is None:
                return "missing"
            operation, confirmed, blocked, erased = row
            if confirmed:
                return "confirmed"
            if blocked and erased:
                return "closed"
            if give_up:
                self._db.execute("""
                    UPDATE room_commands SET blocked=1, request=NULL, rejection=NULL,
                        state=CASE WHEN attempts>0 AND rejection IS NULL THEN 'unknown' ELSE 'refused' END,
                        attempts=attempts+(attempts>0 AND blocked=0),
                        reason=COALESCE(reason, 'legacy_unclassified')
                    WHERE operation_id=? AND receipt IS NULL
                """, (operation,))
            return "closed" if give_up else "pending"

    def pending_command(self, scope: CommandScope) -> StoredCommand | None:
        return self._get_command(
            "actor = ? AND room_id = ? AND blocked = 0 AND rejection IS NULL AND receipt IS NULL",
            (scope.actor, scope.room_id),
        )

    def reconnect_queue(self, scope: CommandScope, limit: int) -> list[tuple[str, str]]:
        rows = self._db.execute(
            """
            SELECT room_id, operation_id FROM room_commands
            WHERE actor = ? AND blocked = 0 AND rejection IS NULL
                AND receipt IS NULL AND attempts = 0 AND automatic_attempted = 0
            ORDER BY room_id LIMIT ?
            """,
            (scope.actor, limit),
        )
        return [(room_id, operation_id) for room_id, operation_id in rows]

    def command_by_id(self, operation_id: str) -> StoredCommand | None:
        return self._get_command("operation_id = ?", (operation_id,))

    def _get_command(self, where: str, params: tuple) -> StoredCommand | None:
        row = self._db.execute(
            f"""
            SELECT operation_id, room_id, generation, membership_id, intent,
                request, attempts, blocked, receipt, request_fingerprint, state, COALESCE(reason, rejection), COALESCE(refusal_code, rejection),
                CASE WHEN mark_attempt = attempts THEN chat_mark END
            FROM room_commands WHERE {where}
            """,
            params,
        ).fetchone()
        if row is None:
            return None
        operation_id, room_id, generation, membership_id, intent, request, attempts, blocked, receipt, fingerprint, state, reason, refusal, chat_mark = row
        if request is not None and sha256(request.encode()).hexdigest() != fingerprint:
            raise ValueError("Stored room command does not match its fingerprint")
        return StoredCommand(
            operation_id, room_id, generation, membership_id, intent,
            json.loads(request) if request is not None else None, attempts, bool(blocked),
            json.loads(receipt) if receipt is not None else None,
            "confirmed" if receipt else "refused" if refusal or state == "refused" or (blocked and not attempts)
            else "unknown" if attempts else "temporary" if state == "temporary" else "never_sent",
            reason or ("legacy_unclassified" if blocked else None), refusal, chat_mark,
        )

    def message_groups(
        self, *, actor: str | None = None, room_id: str | None = None,
        keys: tuple[str, ...] = (), reference: str | None = None,
    ) -> Iterator[tuple[sqlite3.Row, bool]]:
        """Read the whole matching history in one snapshot, without selecting text or receipts."""
        where = ["kind = 'send_message'", "retry_key IS NOT NULL"]
        args: list[str] = []
        if actor is not None:
            # A wake alias can match only part of a chain by public key.
            # Include older rows under that internal key before choosing a winner.
            where.append("""(actor, room_id, retry_key) IN (
                SELECT actor, room_id, retry_key FROM room_commands
                WHERE kind = 'send_message' AND actor = ? AND room_id = ?
                AND (message_key_hash = ? OR retry_key IN (SELECT value FROM json_each(?)))
            )""")
            args.extend((actor, room_id or "", keys[0], json.dumps(keys)))
        if reference is not None:
            where.append("""(actor, room_id, retry_key) IN (
                SELECT actor, room_id, retry_key FROM room_commands
                WHERE kind = 'send_message' AND operation_ref = ?
            )""")
            args.append(UUID(reference).hex)
        query = f"""
            SELECT actor, room_id, retry_key, operation_id, predecessor, operation_ref,
                   origin_binding, binding_epoch, incarnation, created_at,
                   request IS NOT NULL AS retained, receipt IS NOT NULL AS confirmed,
                   attempts, blocked, rejection, state, reason
            FROM room_commands WHERE {" AND ".join(where)}
            ORDER BY actor, room_id, retry_key
        """
        # A failed text decode can keep the cursor alive through its traceback.
        # Release the snapshot even when the caller retains that exception.
        with closing(self._db.cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            rows = cursor.execute(query, args).fetchall()
            # Still-open older writers can insert after migration. Only take the
            # writer lock if this snapshot needs repair, then read it again under
            # that lock. Never yield to a caller while holding the transaction.
            if actor is None and reference is None and any(row["operation_ref"] is None for row in rows):
                with self._db:
                    self._db.execute("""
                        UPDATE room_commands SET operation_ref = lower(hex(randomblob(16)))
                        WHERE kind = 'send_message' AND operation_ref IS NULL
                    """)
                    rows = cursor.execute(query, args).fetchall()
        for _, history in groupby(rows, lambda row: row[:3]):
            chain = list(history)
            current = _current_message(chain)
            for row in chain:
                if current is None or row["operation_id"] == current:
                    yield row, current is not None

    @staticmethod
    def direct_key(profile: str, member: str, path: str, key: str) -> str:
        identity = json.dumps([profile, member, path.lower(), key], separators=(",", ":"))
        return sha256(identity.encode()).hexdigest()

    def claim_direct_send(self, key: str, mark: str | None, *, allow_new: bool) -> tuple[bool, bool]:
        """Remember a direct send's initial decision without storing private text."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT chat_mark, uncertain FROM direct_send_marks WHERE key_hash=?", (key,)
            ).fetchone()
            if row is None:
                if not allow_new:
                    mark = None
                self._db.execute(
                    "INSERT INTO direct_send_marks VALUES (?, ?, 1)", (key, mark)
                )
                return mark is not None, False
            keep = mark is not None and row[0] == mark
            self._db.execute(
                "UPDATE direct_send_marks SET chat_mark=?, uncertain=1 WHERE key_hash=?",
                (mark if keep else None, key),
            )
            return keep, bool(row[1])

    def confirm_direct_send(self, key: str) -> None:
        with self._db:
            self._db.execute("UPDATE direct_send_marks SET uncertain=0 WHERE key_hash=?", (key,))

    def stage_command(
        self,
        scope: CommandScope,
        generation: str,
        membership_id: str | None,
        retry_key: str | None,
        intent: str,
        body: dict,
        *,
        blocked: bool = False,
        dispatching: bool = False,
        predecessor: str | None = None,
        origin: MessageOrigin | None = None,
        chat_mark: str | None = None,
    ) -> StoredCommand | None:
        """Record a new command, with its first dispatch marker if ``dispatching``.

        The returned command carries the state and reason of the row that was written. Its
        attempt count is the one before that first dispatch marker.
        """
        request = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
        operation_id = body["operation_id"]
        with self._db:
            # Recheck the exact draft under the same writer lock as the insert.
            # Another process may have consumed or invalidated it during admission.
            self._db.execute("BEGIN IMMEDIATE")
            draft = self.reviewable_draft(scope, body["kind"], retry_key, intent)
            if (draft.operation_id if draft else None) != predecessor:
                return None
            if draft and (draft.room_id != scope.room_id or draft.generation != generation
                          or draft.membership_id != membership_id):
                return None
            # Wake replies can have a different internal key. Keep the public
            # fingerprint for status after the original request is erased.
            message = body["kind"] == "send_message"
            key = body.get("parameters", {}).get("client_message_id") if message else None
            if not isinstance(key, str) or not key or (draft and draft.chat_mark != chat_mark):
                chat_mark = None
            elif chat_mark:
                # A previous send on the direct route was not this command.
                # Do not transfer its proof or upgrade an unmarked message.
                direct = self.direct_key(scope.server_profile, scope.member_id, f"/rooms/{scope.room_id}/messages", key)
                if self._db.execute("SELECT 1 FROM direct_send_marks WHERE key_hash=?", (direct,)).fetchone():
                    chat_mark = None
            inserted = self._db.execute(
                """
                INSERT OR IGNORE INTO room_commands (
                    operation_id, actor, room_id, generation, membership_id, kind,
                    retry_key, intent, request_fingerprint, request, blocked, attempts, state, reason,
                    origin_binding, binding_epoch, incarnation, predecessor, message_key_hash,
                    operation_ref, chat_mark, mark_attempt, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          CASE WHEN ? THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now') END)
                """,
                (
                    operation_id, scope.actor, scope.room_id, generation, membership_id,
                    body["kind"], retry_key, intent, sha256(request.encode()).hexdigest(),
                    None if blocked else request,
                    blocked, int(dispatching),
                    "refused" if blocked else "unknown" if dispatching else "never_sent",
                    "membership_changed" if blocked else None,
                    origin.binding if origin else None, origin.epoch if origin else None,
                    origin.incarnation if origin else None, predecessor if message else None,
                    sha256(json.dumps(key).encode()).hexdigest() if key else None,
                    uuid4().hex if message else None, chat_mark, int(dispatching) if chat_mark else None, message,
                ),
            )
            if inserted.rowcount == 1 and body["kind"] == "acknowledge_board" and retry_key is None:
                # Only the replacement can answer a later binding check. Preserve old receipts.
                self._db.execute(
                    """UPDATE room_commands SET released = 1
                       WHERE actor = ? AND room_id = ? AND kind = 'acknowledge_board' AND intent = ?
                       AND retry_key IS NULL AND released = 0 AND blocked = 1 AND attempts > 0
                       AND rejection IS NULL AND operation_id != ?""",
                    (scope.actor, scope.room_id, intent, operation_id),
                )
            if inserted.rowcount == 1 and predecessor is not None:
                self._db.execute(
                    """
                    UPDATE room_commands SET request = NULL
                    WHERE actor = ? AND room_id = ? AND kind = ? AND operation_id = ?
                        AND rejection IS NOT NULL AND request IS NOT NULL
                    """,
                    (scope.actor, scope.room_id, body["kind"], predecessor),
                )
        if inserted.rowcount != 1:
            return None
        return StoredCommand(
            operation_id, scope.room_id, generation, membership_id, intent,
            None if blocked else json.loads(request), 0, blocked, None,
            "refused" if blocked else "unknown" if dispatching else "never_sent",
            "membership_changed" if blocked else None, chat_mark=chat_mark,
        )

    def rollback_command_dispatch(self, operation_id: str) -> bool:
        """Undo the sole dispatch attempt with one compare-and-set update."""
        with self._db:
            updated = self._db.execute(
                """
                UPDATE room_commands SET attempts = 0, automatic_attempted = 0, state = 'never_sent', reason = NULL,
                    chat_mark = CASE WHEN mark_attempt = attempts THEN chat_mark END, mark_attempt = 0
                WHERE operation_id = ? AND attempts = 1 AND receipt IS NULL
                    AND rejection IS NULL AND blocked = 0
                """,
                (operation_id,),
            )
        return updated.rowcount == 1

    def clear_command_mark(self, command: StoredCommand) -> bool:
        """Durably drop the mark before attempting to claim the fallback."""
        with self._db:
            return self._db.execute(
                """UPDATE room_commands SET chat_mark=NULL, mark_attempt=NULL
                   WHERE operation_id=? AND attempts=? AND mark_attempt=attempts
                     AND chat_mark IS NOT NULL AND blocked=0 AND receipt IS NULL AND rejection IS NULL""",
                (command.operation_id, command.attempts),
            ).rowcount == 1

    def mark_command_dispatch(
        self, command: StoredCommand, *, automatic: bool = False, recover: bool = False,
        chat_mark: str | None = None,
    ) -> bool:
        with self._db:
            updated = self._db.execute(
                """
                UPDATE room_commands SET attempts = attempts + 1, state = 'unknown',
                    chat_mark = ?, mark_attempt = CASE WHEN ? IS NOT NULL THEN attempts + 1 END,
                    reason = CASE WHEN blocked THEN reason END,
                    automatic_attempted = MAX(automatic_attempted, ?)
                WHERE operation_id = ? AND attempts = ?
                    AND (blocked = 0 OR (? AND reason = 'board_changed' AND request IS NOT NULL))
                    AND rejection IS NULL AND receipt IS NULL
                    AND (NOT ? OR automatic_attempted = 0)
                    AND (? IS NULL OR (mark_attempt = attempts AND chat_mark = ?))
                """,
                (chat_mark, chat_mark, automatic, command.operation_id, command.attempts,
                 recover and not automatic, automatic, chat_mark, chat_mark),
            )
        return updated.rowcount == 1

    def save_command_receipt(self, operation_id: str, receipt: dict) -> None:
        with self._db:
            self._db.execute(
                """
                UPDATE room_commands SET receipt = ?, request = NULL, state = 'confirmed',
                    blocked = CASE WHEN reason = 'board_changed' THEN 0 ELSE blocked END,
                    reason = CASE WHEN reason != 'board_changed' THEN reason END
                WHERE operation_id = ? AND attempts > 0
                    AND receipt IS NULL AND rejection IS NULL
                """,
                (json.dumps(receipt, allow_nan=False), operation_id),
            )

    def command_result_current(self, operation_id: str) -> bool:
        return self._db.execute(
            """
            SELECT 1 FROM room_commands
            WHERE operation_id = ? AND receipt IS NOT NULL AND blocked = 0
            """,
            (operation_id,),
        ).fetchone() is not None

    def release_command_result(self, operation_id: str) -> bool:
        """Let the same request start a new command, once its caller has the result.

        A retry key already separates requests, so a keyed command stays unchanged.
        """
        if not self.command_result_current(operation_id):
            return False
        with self._db:
            self._db.execute(
                "UPDATE room_commands SET released = 1 WHERE operation_id = ? AND retry_key IS NULL",
                (operation_id,),
            )
        return True

    def reject_command(
        self, operation_id: str, code: str, *, attempt: int = 1, keep_draft: bool = False, board_proof: bool = False, reason: str | None = None
    ) -> bool:
        """Record the Server's refusal of dispatch number ``attempt``, unless it is out of date.

        Another Client process can have sent the command again since. That attempt may
        have taken effect, so an older refusal must not end the command.
        """
        with self._db:
            updated = self._db.execute(
                """
                UPDATE room_commands SET state = 'refused', reason = ?, refusal_code = ?,
                    blocked = (retry_key IS NOT NULL AND NOT ?),
                    rejection = CASE WHEN retry_key IS NULL OR ? THEN ? END,
                    request = CASE WHEN ? THEN request END
                WHERE operation_id = ? AND attempts = ? AND receipt IS NULL AND rejection IS NULL
                    AND (blocked = 0 OR (? AND reason = 'board_changed' AND request IS NOT NULL))
                """,
                (reason or code, code, keep_draft, keep_draft, code, keep_draft,
                 operation_id, attempt, board_proof),
            )
        return updated.rowcount == 1

    def defer_command(self, command: StoredCommand) -> None:
        with self._db:
            self._db.execute("""
                UPDATE room_commands SET state = 'temporary', reason = 'unavailable'
                WHERE operation_id = ? AND attempts = 0 AND blocked = 0
                    AND receipt IS NULL AND rejection IS NULL
            """, (command.operation_id,))

    def board_changed(self, operation_id: str, *, attempt: int | None = None) -> None:
        """Decide from the persisted claim, even if another Client won since the read."""
        with self._db:
            self._db.execute("""
                UPDATE room_commands SET
                    state = CASE WHEN attempts = 0 THEN 'refused' ELSE 'unknown' END,
                    rejection = CASE WHEN attempts = 0 THEN 'board_ack_required' END,
                    refusal_code = CASE WHEN attempts = 0 THEN 'board_ack_required' END,
                    reason = CASE WHEN attempts = 0 THEN 'board_ack_required' ELSE 'board_changed' END,
                    blocked = attempts > 0, attempts = attempts + (attempts > 0)
                WHERE operation_id = ? AND receipt IS NULL AND rejection IS NULL
                    AND blocked = 0 AND request IS NOT NULL AND (? IS NULL OR attempts = ?)
            """, (operation_id, attempt, attempt))

    def _block(self, where: str, params: tuple, reason: str, redact: bool) -> None:
        # Advance an outstanding claim in the same write as the block. Even a
        # pre-upgrade writer can no longer drop the key with a late rejection.
        with self._db:
            self._db.execute(f"""
                UPDATE room_commands SET blocked = 1,
                    attempts = attempts + (attempts > 0 AND receipt IS NULL AND rejection IS NULL),
                    state = CASE WHEN receipt IS NOT NULL THEN 'confirmed'
                                 WHEN rejection IS NOT NULL OR attempts = 0 THEN 'refused'
                                 ELSE 'unknown' END,
                    reason = ?, refusal_code = NULL,
                    rejection = CASE WHEN request IS NOT NULL AND retry_key IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM room_commands AS owner
                            WHERE owner.actor = room_commands.actor AND owner.kind = room_commands.kind
                              AND owner.retry_key = room_commands.retry_key AND owner.rejection IS NULL)
                        THEN NULL ELSE rejection END,
                    request = CASE WHEN ? THEN NULL ELSE request END
                WHERE ({where}) AND (blocked = 0 OR reason = 'board_changed')
                    AND (rejection IS NULL OR request IS NOT NULL)
            """, (reason, redact, *params))

    def block_command(self, operation_id: str, *, redact: bool = False,
                      reason: str = "access_lost", attempt: int | None = None) -> None:
        self._block("operation_id = ? AND (? IS NULL OR (attempts = ? AND receipt IS NULL AND rejection IS NULL))",
                    (operation_id, attempt, attempt), reason, redact)

    def invalidate_commands(
        self, server_profile: str, account_id: str, member_id: str, *,
        room_id: str | None = None, membership_id: str | None = None,
        keep_self_leave: bool = False, reason: str = "access_lost",
        generation: str | None = None,
    ) -> None:
        scope = CommandScope(server_profile, account_id, member_id, room_id or "")
        self._block("""actor = ? AND (? IS NULL OR room_id = ?)
                    AND (? IS NULL OR membership_id = ?)
                    AND (? IS NULL OR generation = ?)
                    AND (NOT ? OR kind != 'leave_room')""",
                    (scope.actor, room_id, room_id, membership_id, membership_id,
                     generation, generation, keep_self_leave), reason, True)

    def begin(self, scope: RoomScope) -> str:
        key = _scope_key(scope)
        with self._db:
            self._db.execute(
                """
                INSERT INTO room_scopes (scope, revision) VALUES (?, ?)
                ON CONFLICT (scope) DO NOTHING
                """,
                (key, uuid4().hex),
            )
            row = self._db.execute(
                "SELECT revision FROM room_scopes WHERE scope = ?", (key,)
            ).fetchone()
        return str(row[0])

    def load(self, scope: RoomScope) -> RoomProjection | None:
        rows = self._db.execute(
            """
            SELECT s.revision, s.cursor, r.collection, r.entity_id, r.record
            FROM room_scopes AS s LEFT JOIN room_records AS r USING (scope)
            WHERE s.scope = ?
            ORDER BY r.collection, r.entity_id
            """,
            (_scope_key(scope),),
        ).fetchall()
        if not rows:
            return None
        revision, cursor, *_ = rows[0]
        records = tuple(
            RoomChange(collection, entity_id, json.loads(record))
            for _, _, collection, entity_id, record in rows
            if record is not None
        )
        return RoomProjection(revision, cursor, records)

    def is_current(self, scope: RoomScope, revision: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM room_scopes WHERE scope = ? AND revision = ?",
            (_scope_key(scope), revision),
        ).fetchone() is not None

    def replace(
        self,
        scope: RoomScope,
        revision: str,
        cursor: str,
        changes: Iterable[RoomChange],
    ) -> str | None:
        return self._write(scope, revision, cursor, changes, replace=True)

    def apply(
        self,
        scope: RoomScope,
        revision: str,
        cursor: str,
        changes: Iterable[RoomChange],
    ) -> str | None:
        return self._write(scope, revision, cursor, changes, replace=False)

    def _write(
        self,
        scope: RoomScope,
        revision: str,
        cursor: str,
        changes: Iterable[RoomChange],
        *,
        replace: bool,
    ) -> str | None:
        key = _scope_key(scope)
        next_revision = uuid4().hex
        # Prepare the whole page before opening a transaction. Iterators belong to callers.
        records = [
            (
                change.collection,
                change.entity_id,
                None
                if change.record is None
                else json.dumps(change.record, allow_nan=False),
            )
            for change in changes
        ]
        with self._db:
            updated = self._db.execute(
                """
                UPDATE room_scopes SET revision = ?, cursor = ?
                WHERE scope = ? AND revision = ?
                """,
                (next_revision, cursor, key, revision),
            )
            if updated.rowcount != 1:
                return None
            if replace:
                self._db.execute("DELETE FROM room_records WHERE scope = ?", (key,))
            for collection, entity_id, record in records:
                identity = (key, collection, entity_id)
                if record is None:
                    self._db.execute(
                        """
                        DELETE FROM room_records
                        WHERE scope = ? AND collection = ? AND entity_id = ?
                        """,
                        identity,
                    )
                else:
                    self._db.execute(
                        """
                        INSERT INTO room_records (scope, collection, entity_id, record)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT (scope, collection, entity_id) DO UPDATE
                        SET record = excluded.record
                        """,
                        (*identity, record),
                    )
        return next_revision

    def invalidate(self, scope: RoomScope) -> None:
        with self._db:
            self._db.execute(
                "DELETE FROM room_scopes WHERE scope = ?", (_scope_key(scope),)
            )

    def invalidate_other_generations(
        self, server_profile: str, generation: str | None
    ) -> None:
        with self._db:
            self._db.execute(
                """
                DELETE FROM room_scopes
                WHERE json_extract(scope, '$[0]') = ?
                    AND (? IS NULL OR json_extract(scope, '$[1]') != ?)
                """,
                (server_profile, generation, generation),
            )

    def invalidate_room(
        self,
        server_profile: str,
        account_id: str,
        member_id: str,
        room_id: str | None = None,
        *,
        keep: RoomScope | None = None,
    ) -> tuple[RoomScope, ...]:
        retained = _scope_key(keep) if keep is not None else None
        with self._db:
            rows = self._db.execute(
                """
                DELETE FROM room_scopes
                WHERE json_extract(scope, '$[0]') = ?
                    AND json_extract(scope, '$[2]') = ?
                    AND json_extract(scope, '$[3]') = ?
                    AND (? IS NULL OR json_extract(scope, '$[4]') = ?)
                    AND (? IS NULL OR scope != ?)
                RETURNING scope
                """,
                (server_profile, account_id, member_id, room_id, room_id, retained, retained),
            ).fetchall()
        return tuple(RoomScope(*json.loads(key)) for (key,) in rows)
