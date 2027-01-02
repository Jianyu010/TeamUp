import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import NamedTuple

from ._catch_up import KIND as CATCH_UP
from ._catch_up import without_room
from ._local import private_file
from ._protocol import frame

_GRANT_EVENTS_KEPT = 500  # Per member; see grant_room_wake.
_WITHHELD_KEPT = 1000  # Withheld rows per scope; see withhold_outside.

# Every table that keeps rows per Server address in a ``server_url`` column.
_SERVER_TABLES = (
    "credential_servers", "retired_sessions", "member_canonical_scopes",
    "session_member_bindings", "pending_member_binds", "member_wake_permissions",
    "member_wake_owner_marks", "member_wake_grant_events",
)


# The address of credentials that an earlier Client confirmed without naming where (#854).
UNKNOWN_SERVER = "unknown"
_SAVED_BINDING = (
    "harness_instance_id, session_key, member_id, member_token, scope, binding_epoch, "
    "wake_connected, state, displaced_by"
)


_OF_SESSION = "harness_instance_id = ? AND session_key = ?"


def _credential_id(member_token):
    return hashlib.sha256(member_token.encode()).hexdigest()


def binding_scope(server_profile, binding):
    # The stable binding survives rotation of its local handle, but a new member
    # token or server does not inherit an earlier member's notifications.
    return _credential_scope(server_profile, binding.harness_instance_id, binding.session_key, binding.member_token)


def _credential_scope(server_profile, install, session, token):
    identity = [server_profile, install, session, token]
    return hashlib.sha256(frame(identity)).hexdigest()


@contextmanager
def open_store(socket_path):
    path = socket_path.with_name(f"{socket_path.name}.notices.sqlite3")
    os.close(private_file(path, create=True))
    db = sqlite3.connect(path)
    try:
        yield NoticeStore(db)
    finally:
        db.close()


PENDING, SHOWN, DELIVERED, FAILED = "pending", "shown", "delivered", "failed"
# Notices recorded before delivery state existed already reached stderr, so the
# upgrade marks them shown instead of replaying a burst of desktop notices.
_DELIVERY_COLUMNS = {
    "state": "TEXT NOT NULL DEFAULT 'shown' "
    "CHECK (state IN ('pending', 'shown', 'delivered', 'failed'))",
    "attempts": "INTEGER NOT NULL DEFAULT 0",
    "preview": "TEXT NOT NULL DEFAULT ''",
    # Earlier notices are never handed to a harness after an upgrade.
    "harness_state": "TEXT DEFAULT 'skipped'",
    "delivery_epoch": "INTEGER NOT NULL DEFAULT 1",
    "redeliver_count": "INTEGER NOT NULL DEFAULT 0",
    "completed_on_server": "INTEGER NOT NULL DEFAULT 0",
}
_DM_DELIVERY_COLUMNS = {
    name: _DELIVERY_COLUMNS[name]
    for name in ("state", "attempts", "harness_state", "delivery_epoch")
}
# Only new rows are unseen. Pre-upgrade rows remain available without new reminders.
_DM_DELIVERY_COLUMNS["seen"] = "INTEGER NOT NULL DEFAULT 1"
_FIELDS = ("event_id", "room_id", "message_id", "sender_member_id")
_DISPATCH_SLOT_COLUMNS = {
    "batch_revision": "INTEGER NOT NULL DEFAULT 0",
    "batch_sealed": "INTEGER NOT NULL DEFAULT 0",
    "candidate_writing": "INTEGER NOT NULL DEFAULT 0",
    "control_digest": "TEXT",
    "unresolved_since": "REAL",
    "confirmed": "TEXT",
    "candidate": "TEXT",
    "earlier": "TEXT NOT NULL DEFAULT '[]'",
}
BatchManifest = tuple[tuple[int, ...], str]


def _delivery_table(kind):
    return "dm_notices" if kind == "dm" else "notices"


def _decode_manifest(text: str | None) -> BatchManifest | None:
    if text is None:
        return None
    events, digest = json.loads(text)
    return tuple(events), digest


# The rooms that something is stored about for one member.
_ROOMS_STORED = " UNION ".join(
    f"SELECT lower(room_id) AS room_id FROM {table} WHERE binding_scope = :scope"
    for table in ("notices", "room_control_notices", "room_arrival_notices", "room_names")
)


class DispatchSlot(NamedTuple):
    scope: str
    epoch: int
    kind: str
    event_id: int
    phase: str
    submission_id: str | None
    server_tracked: bool
    notice_read: bool
    attempt: int
    batch_revision: int = 0
    batch_sealed: bool = False
    candidate_writing: bool = False
    control_digest: str | None = None
    unresolved_since: float | None = None
    confirmed: BatchManifest | None = None
    candidate: BatchManifest | None = None
    # Confirmed manifests this batch has replaced, oldest first.
    earlier: tuple[BatchManifest, ...] = ()

    def possible_mentions(self) -> tuple[int, ...]:
        """An empty result means the interrupted input cannot be bounded."""
        if self.kind == "mention":
            return (self.event_id,)
        if self.kind != "mention-batch":
            return ()
        manifests = [*self.earlier, self.confirmed]
        if self.candidate_writing:
            manifests.append(self.candidate)
        if self.confirmed is None and not (self.candidate_writing and self.candidate):
            return ()
        return tuple(sorted({event for item in manifests if item for event in item[0]}))

    @property
    def marker(self) -> str:
        profile = hashlib.sha256(self.scope.encode()).hexdigest()[:32]
        prefix = "" if self.kind == "mention" else f"{self.kind}-"
        return f"{prefix}{self.event_id}-{profile}-epoch-{self.epoch}-attempt-{self.attempt}"


class NoticeStore:
    def __init__(self, db):
        self._db = db
        # When an answer last said that a room is hidden: (scope, room) -> number of the answer.
        # Only for this run: every mark that was stored before it is older.
        self._hidden_marks = 0
        self._marked_hidden: dict[tuple[str, str], int] = {}
        with db:
            db.execute("PRAGMA synchronous = FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_member_id TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'shown'
                        CHECK (state IN ('pending', 'shown', 'delivered', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    preview TEXT NOT NULL DEFAULT '',
                    harness_state TEXT DEFAULT 'skipped',
                    delivery_epoch INTEGER NOT NULL DEFAULT 1,
                    redeliver_count INTEGER NOT NULL DEFAULT 0,
                    completed_on_server INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # DM delivery state shares the event allocator but has its own rows.
            db.execute("""
                CREATE TABLE IF NOT EXISTS dm_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    dm_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_member_id TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'shown'
                        CHECK (state IN ('pending', 'shown', 'delivered', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    harness_state TEXT DEFAULT 'skipped',
                    delivery_epoch INTEGER NOT NULL DEFAULT 1,
                    seen INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS room_control_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    harness_attempted INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # Client-generated notices, such as the catch-up prompt, named by an
            # ordinary inbox event ID that no other local row uses.
            db.execute("""
                CREATE TABLE IF NOT EXISTS local_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # The last time each binding heard from the Server, so a restart can
            # tell how long the binding was offline.
            db.execute("""
                CREATE TABLE IF NOT EXISTS binding_contacts (
                    binding_scope TEXT NOT NULL PRIMARY KEY,
                    last_contact REAL NOT NULL
                ) WITHOUT ROWID
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(notices)")}
            for name, definition in _DELIVERY_COLUMNS.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE notices ADD COLUMN {name} {definition}")
            dm_columns = {row[1] for row in db.execute("PRAGMA table_info(dm_notices)")}
            for name, definition in _DM_DELIVERY_COLUMNS.items():
                if name not in dm_columns:
                    db.execute(f"ALTER TABLE dm_notices ADD COLUMN {name} {definition}")
            db.execute("""
                CREATE TABLE IF NOT EXISTS wake_reconciliation (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    origin_epoch INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    state TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS wake_taken (
                    marker TEXT PRIMARY KEY, event_ids TEXT NOT NULL
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS wake_recovery_epochs (
                    binding_scope TEXT PRIMARY KEY, epoch INTEGER NOT NULL
                ) WITHOUT ROWID
            """)
            # The physical Codex thread is the gate, including across Client restarts
            # and changes of member. Each reservation names its exact binding epoch.
            db.execute("""
                CREATE TABLE IF NOT EXISTS codex_dispatch_slots (
                    thread_id TEXT PRIMARY KEY,
                    binding_scope TEXT NOT NULL,
                    binding_epoch INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    phase TEXT NOT NULL,
                    submission_id TEXT,
                    server_tracked INTEGER NOT NULL,
                    notice_read INTEGER NOT NULL DEFAULT 0,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    batch_revision INTEGER NOT NULL DEFAULT 0,
                    batch_sealed INTEGER NOT NULL DEFAULT 0,
                    candidate_writing INTEGER NOT NULL DEFAULT 0,
                    control_digest TEXT,
                    unresolved_since REAL,
                    confirmed TEXT,
                    candidate TEXT,
                    earlier TEXT NOT NULL DEFAULT '[]'
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS codex_attempt_numbers (
                    binding_scope TEXT NOT NULL,
                    binding_epoch INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    attempt INTEGER NOT NULL,
                    PRIMARY KEY (binding_scope, binding_epoch, kind, event_id)
                ) WITHOUT ROWID
            """)
            slot_columns = {row[1] for row in db.execute("PRAGMA table_info(codex_dispatch_slots)")}
            if "control_digest" not in slot_columns:
                # Older clients allowed a different thread at the same epoch to set this flag.
                db.execute("UPDATE codex_dispatch_slots SET notice_read = 0 WHERE notice_read = 1")
            for name, definition in _DISPATCH_SLOT_COLUMNS.items():
                if name not in slot_columns:
                    db.execute(f"ALTER TABLE codex_dispatch_slots ADD COLUMN {name} {definition}")
            # Display names only label desktop notices; they never authorize.
            db.execute("""
                CREATE TABLE IF NOT EXISTS room_names (
                    binding_scope TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, room_id)
                ) WITHOUT ROWID
            """)
            # Rooms the Server marked as hidden, so the Client can check whether the
            # account still sees them (room-visibility.md#callers). Never authorizes.
            # 0: looked up, and no answer said that it is hidden.
            db.execute("""
                CREATE TABLE IF NOT EXISTS room_kinds (
                    binding_scope TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    hidden INTEGER NOT NULL,
                    PRIMARY KEY (binding_scope, room_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    member_token TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL
                        CHECK (state IN ('pending', 'approved', 'rejected')),
                    harness TEXT,
                    server_release TEXT,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_admissions (
                    harness_instance_id TEXT NOT NULL, session_key TEXT NOT NULL,
                    joined_at TEXT NOT NULL, folder TEXT, seen INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            for event, suffix in (("UPDATE OF state", "state"), ("DELETE", "gone")):
                db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS session_admissions_{suffix} AFTER {event} ON sessions
                    BEGIN
                        DELETE FROM session_admissions
                        WHERE harness_instance_id = OLD.harness_instance_id AND session_key = OLD.session_key;
                    END
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_member_labels (
                    scope TEXT NOT NULL, member_id TEXT NOT NULL, name TEXT, description TEXT,
                    PRIMARY KEY (scope, member_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_proofs (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS session_proofs_state AFTER UPDATE OF state ON sessions
                BEGIN
                    DELETE FROM session_proofs
                    WHERE harness_instance_id = OLD.harness_instance_id
                      AND session_key = OLD.session_key;
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS session_proofs_gone AFTER DELETE ON sessions
                BEGIN
                    DELETE FROM session_proofs
                    WHERE harness_instance_id = OLD.harness_instance_id
                      AND session_key = OLD.session_key;
                END
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS worker_installations (
                    harness_instance_id TEXT PRIMARY KEY
                ) WITHOUT ROWID
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            if "harness" not in columns:
                db.execute("ALTER TABLE sessions ADD COLUMN harness TEXT")
            if "server_release" not in columns:
                # A rejection owes the Server a release of the session's member
                # binding (mcp-client-v1.md#session-attachment). Sessions an older
                # Client rejected never had theirs released, so they owe it too.
                db.execute("ALTER TABLE sessions ADD COLUMN server_release TEXT")
                # Which of them can hold a binding depends on the Server profile,
                # so the release worker decides when it starts (resolve_upgraded_releases).
                db.execute(
                    "UPDATE sessions SET server_release = 'upgrade' WHERE state = 'rejected'"
                )
            # Rotate on rejection even when a still-open older Client records
            # the decision. Reconnects and duplicate approvals keep their ID.
            db.execute("""
                CREATE TABLE IF NOT EXISTS message_approvals (
                    harness TEXT NOT NULL, session TEXT NOT NULL, incarnation TEXT NOT NULL,
                    PRIMARY KEY (harness, session)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS forget_message_approval AFTER UPDATE OF state ON sessions
                WHEN NEW.state != 'approved'
                BEGIN
                    DELETE FROM message_approvals
                    WHERE harness = NEW.harness_instance_id AND session = NEW.session_key;
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS new_message_approval AFTER INSERT ON sessions
                BEGIN
                    DELETE FROM message_approvals
                    WHERE harness = NEW.harness_instance_id AND session = NEW.session_key;
                END
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS message_owners (
                    profile TEXT NOT NULL, credential TEXT NOT NULL, member TEXT NOT NULL, account TEXT NOT NULL,
                    PRIMARY KEY (profile, credential, member, account)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS wake_permissions (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    rooms TEXT NOT NULL,
                    senders TEXT NOT NULL,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_leases (
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    address TEXT NOT NULL,
                    PRIMARY KEY (harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS codex_release_settings (
                    owner TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS codex_owner_releases (
                    id INTEGER PRIMARY KEY, created REAL NOT NULL, owner TEXT NOT NULL,
                    binding_scope TEXT NOT NULL, binding_epoch INTEGER NOT NULL,
                    attempt INTEGER NOT NULL, revision INTEGER NOT NULL,
                    event_ids TEXT NOT NULL, outcome TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS console_wake_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS member_roles (
                    binding_scope TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, member_id)
                ) WITHOUT ROWID
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS room_arrival_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    membership_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS room_departure_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS retired_sessions (
                    server_url TEXT NOT NULL,
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    PRIMARY KEY (server_url, harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            # Mentions and room notices arrive on separate requests, so a notice can
            # be recorded behind an event a reader has already been given. Such a
            # notice is listed here until a read returns it.
            db.execute("""
                CREATE TABLE IF NOT EXISTS feed_positions (
                    binding_scope TEXT NOT NULL PRIMARY KEY,
                    returned_through INTEGER NOT NULL
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS late_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            # Room notices a filtered poll read skipped behind the reader's cursor (#341).
            # Kept apart from late_notices so its cap never drops a genuine late arrival.
            db.execute("""
                CREATE TABLE IF NOT EXISTS withheld_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS binding_members (
                    binding_scope TEXT NOT NULL PRIMARY KEY,
                    member_id TEXT NOT NULL,
                    owner_id TEXT,
                    retirement_generation TEXT
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS member_canonical_scopes (
                    server_url TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    canonical_scope TEXT NOT NULL,
                    PRIMARY KEY (server_url, member_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS session_member_bindings (
                    server_url TEXT NOT NULL,
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    member_id TEXT,
                    member_token TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    binding_epoch INTEGER NOT NULL DEFAULT 1,
                    wake_connected INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL DEFAULT 'bound'
                        CHECK (state IN ('bound', 'unbound', 'displaced')),
                    displaced_by TEXT,
                    PRIMARY KEY (server_url, harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            # The Server addresses a session's own credential may be sent to (#854).
            db.execute("""
                CREATE TABLE IF NOT EXISTS credential_servers (
                    credential TEXT NOT NULL,
                    server_url TEXT NOT NULL,
                    -- Since when the Server there refuses it, or NULL. For the owner to read;
                    -- an older Client can have used the credential since.
                    refused_since TEXT,
                    PRIMARY KEY (credential, server_url)
                ) WITHOUT ROWID
            """)
            # Each address this Client started with: a name the owner can read, and the Server
            # it names (one Server can have several digests). The row '' says that
            # _settle_earlier_credentials ran.
            db.execute("""
                CREATE TABLE IF NOT EXISTS server_addresses (
                    server_url TEXT PRIMARY KEY,
                    label TEXT,
                    server TEXT
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS pending_member_binds (
                    server_url TEXT NOT NULL,
                    harness_instance_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    member_token TEXT NOT NULL,
                    PRIMARY KEY (server_url, harness_instance_id, session_key)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS member_wake_permissions (
                    server_url TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    rooms TEXT NOT NULL,
                    senders TEXT NOT NULL,
                    PRIMARY KEY (server_url, member_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS member_wake_owner_marks (
                    server_url TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    through_event_id INTEGER NOT NULL,
                    PRIMARY KEY (server_url, member_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS member_wake_grant_events (
                    server_url TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    PRIMARY KEY (server_url, member_id, event_id)
                ) WITHOUT ROWID
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS dm_wake_permissions (
                    binding_scope TEXT PRIMARY KEY,
                    senders TEXT NOT NULL
                ) WITHOUT ROWID
            """)
            db.commit()

    def _note_arrival(self, scope, event_id):
        """List a new notice as late when a read has already passed its ID."""
        self._db.execute(
            """
            INSERT INTO late_notices (binding_scope, event_id)
            SELECT binding_scope, ? FROM feed_positions
            WHERE binding_scope = ? AND returned_through >= ?
            ON CONFLICT (binding_scope, event_id) DO NOTHING
            """,
            (event_id, scope, event_id),
        )

    def withhold_outside(self, scope, after, through, rooms):
        """Keep room notices a filtered read skipped behind the reader's cursor readable later.

        One statement in the store, and at most `_WITHHELD_KEPT` rows per scope: the
        oldest withheld rows go first (#341 review F7). They live in their own table, so
        the cap never touches a genuine late arrival in late_notices (review F8). A
        dropped row only stops a later unfiltered read from listing that notice again;
        the notice itself is kept.
        """
        tables = (
            "notices", "room_departure_notices", "room_control_notices",
        )
        rooms_json = json.dumps(sorted(rooms))
        with self._db:
            for table in tables:
                self._db.execute(
                    f"INSERT INTO withheld_notices (binding_scope, event_id) "
                    f"SELECT binding_scope, event_id FROM {table} "
                    f"WHERE binding_scope = ? AND event_id > ? AND event_id <= ? "
                    f"AND room_id IS NOT NULL "
                    f"AND lower(room_id) NOT IN (SELECT value FROM json_each(?)) "
                    # Only the newest rows can survive the cap, so never write more (F9).
                    f"ORDER BY event_id DESC LIMIT ? "
                    f"ON CONFLICT (binding_scope, event_id) DO NOTHING",
                    (scope, after, through, rooms_json, _WITHHELD_KEPT),
                )
            self._db.execute(
                "DELETE FROM withheld_notices WHERE binding_scope = ? AND event_id < ("
                "SELECT MIN(event_id) FROM (SELECT event_id FROM withheld_notices "
                "WHERE binding_scope = ? ORDER BY event_id DESC LIMIT ?))",
                (scope, scope, _WITHHELD_KEPT),
            )

    def binding_member(self, scope):
        return self._db.execute(
            "SELECT member_id, owner_id, retirement_generation FROM binding_members "
            "WHERE binding_scope = ?",
            (scope,),
        ).fetchone()

    def confirm_binding_member(self, scope, member_id, owner_id=None):
        with self._db:
            self._db.execute(
                "INSERT INTO binding_members (binding_scope, member_id, owner_id) VALUES (?, ?, ?) "
                "ON CONFLICT (binding_scope) DO UPDATE SET owner_id = excluded.owner_id "
                "WHERE binding_members.member_id = excluded.member_id "
                "AND binding_members.owner_id IS NULL AND excluded.owner_id IS NOT NULL",
                (scope, member_id, owner_id),
            )
            return self.binding_member(scope)

    def canonical_member_scope(self, server_url, member_id, fallback_scope):
        with self._db:
            self._db.execute(
                """
                INSERT INTO member_canonical_scopes (server_url, member_id, canonical_scope)
                VALUES (?, ?, ?)
                ON CONFLICT (server_url, member_id) DO NOTHING
                """,
                (server_url, member_id.lower(), fallback_scope),
            )
            row = self._db.execute(
                "SELECT canonical_scope FROM member_canonical_scopes "
                "WHERE server_url = ? AND member_id = ?",
                (server_url, member_id.lower()),
            ).fetchone()
            return row[0] if row is not None else fallback_scope

    def migrate_scope_rows(self, source_scope, target_scope):
        """Move pre-confirmation rows when a fresh session attaches to an existing member scope."""
        if source_scope == target_scope:
            return
        # A hidden room stays hidden, also when the target scope knew it as another kind.
        self.remember_hidden_rooms(target_scope, self.hidden_rooms(source_scope))
        with self._db:
            for table in (
                "notices",
                "dm_notices",
                "wake_reconciliation",
                "wake_recovery_epochs",
                "dm_wake_permissions",
                "room_control_notices",
                "local_notices",
                "room_departure_notices",
                "room_arrival_notices",
                "late_notices",
                "withheld_notices",
                "room_names",
                "room_kinds",
                "member_roles",
            ):
                self._db.execute(
                    f"UPDATE OR IGNORE {table} SET binding_scope = ? WHERE binding_scope = ?",
                    (target_scope, source_scope),
                )
                self._db.execute(
                    f"DELETE FROM {table} WHERE binding_scope = ?",
                    (source_scope,),
                )

    def pending_bind(self, server_url, identity):
        return self._db.execute(
            "SELECT member_id, member_token FROM pending_member_binds WHERE "
            "server_url = ? AND harness_instance_id = ? AND session_key = ?",
            (server_url, *identity),
        ).fetchone()

    def start_bind(self, server_url, identity, member_id, member_token):
        with self._db:
            self._db.execute(
                "INSERT INTO pending_member_binds VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (server_url, harness_instance_id, session_key) DO NOTHING",
                (server_url, *identity, member_id, member_token),
            )
            return self.pending_bind(server_url, identity)

    def forget_bind(self, server_url, identity, member_token):
        with self._db:
            self._db.execute(
                "DELETE FROM pending_member_binds WHERE server_url = ? AND "
                "harness_instance_id = ? AND session_key = ? AND member_token = ?",
                (server_url, *identity, member_token),
            )

    def save_session_member_binding(
        self,
        server_url,
        identity,
        *,
        member_id,
        member_token,
        scope,
        binding_epoch=1,
        wake_connected=True,
        state="bound",
        displaced_by=None,
        canceled_retirement=None,
    ):
        with self._db:
            if canceled_retirement is not None:
                self._db.execute(
                    "UPDATE binding_members SET retirement_generation = NULL "
                    "WHERE binding_scope = ? AND member_id = ? AND retirement_generation = ?",
                    (scope, member_id, canceled_retirement),
                )
            self._db.execute(
                """
                INSERT OR REPLACE INTO session_member_bindings (
                    server_url, harness_instance_id, session_key, member_id,
                    member_token, scope, binding_epoch, wake_connected, state, displaced_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    server_url,
                    identity[0],
                    identity[1],
                    member_id.lower() if isinstance(member_id, str) else None,
                    member_token,
                    scope,
                    int(binding_epoch),
                    int(bool(wake_connected)),
                    state,
                    displaced_by,
                ),
            )

    def session_member_binding(self, server_url, identity):
        row = self._db.execute(
            """
            SELECT member_id, member_token, scope, binding_epoch, wake_connected, state, displaced_by
            FROM session_member_bindings
            WHERE server_url = ? AND harness_instance_id = ? AND session_key = ?
            """,
            (server_url, identity[0], identity[1]),
        ).fetchone()
        if row is None:
            return None
        return {
            "member_id": row[0],
            "member_token": row[1],
            "scope": row[2],
            "binding_epoch": row[3],
            "wake_connected": bool(row[4]),
            "state": row[5],
            "displaced_by": row[6],
        }

    def session_member_bindings(self, server_url):
        rows = self._db.execute(
            """
            SELECT harness_instance_id, session_key, member_id, member_token,
                scope, binding_epoch, wake_connected, state, displaced_by
            FROM session_member_bindings
            WHERE server_url = ?
            """,
            (server_url,),
        )
        return {
            (row[0], row[1]): {
                "member_id": row[2],
                "member_token": row[3],
                "scope": row[4],
                "binding_epoch": row[5],
                "wake_connected": bool(row[6]),
                "state": row[7],
                "displaced_by": row[8],
            }
            for row in rows
        }

    def begin_retirement(self, scope, member_id, generation):
        with self._db:
            self._db.execute(
                "UPDATE binding_members SET retirement_generation = ? "
                "WHERE binding_scope = ? AND member_id = ? AND retirement_generation IS NULL",
                (generation, scope, member_id),
            )
            return self.binding_member(scope)

    def record_arrival(self, scope, membership_id, notice):
        with self._db:
            inserted = self._db.execute(
                """
                INSERT INTO room_arrival_notices
                    (binding_scope, event_id, room_id, membership_id, payload)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, notice["event_id"], notice["room_id"], membership_id, json.dumps(notice)),
            )
            if inserted.rowcount:
                self._note_arrival(scope, notice["event_id"])

    def arrival_generations(self, scope, *, unread_only):
        return set(self._db.execute(
            "SELECT DISTINCT room_id, membership_id FROM room_arrival_notices "
            "WHERE binding_scope = ? AND (delivered = 0 OR ?)",
            (scope, not unread_only),
        ))

    def discard_arrivals(self, scope, generations):
        if not generations:
            return
        with self._db:
            self._db.execute(
                "DELETE FROM late_notices WHERE binding_scope = ? AND event_id IN ("
                "SELECT event_id FROM room_arrival_notices WHERE binding_scope = ? "
                "AND json_array(room_id, membership_id) IN (SELECT value FROM json_each(?)))",
                (scope, scope, json.dumps(sorted(generations))),
            )
            self._db.executemany(
                "DELETE FROM room_arrival_notices WHERE binding_scope = ? "
                "AND room_id = ? AND membership_id = ?",
                ((scope, room, generation) for room, generation in generations),
            )

    def unread_arrivals(self, scope, arrivals):
        return self._db.execute(
            "SELECT COUNT(*) FROM room_arrival_notices WHERE binding_scope = ? "
            "AND delivered = 0 AND json_array(room_id, membership_id) IN (SELECT value FROM json_each(?))",
            (scope, json.dumps(sorted(arrivals))),
        ).fetchone()[0]

    def record_departure(self, scope, event_id, room_id):
        with self._db:
            inserted = self._db.execute(
                """
                INSERT INTO room_departure_notices (binding_scope, event_id, room_id)
                VALUES (?, ?, ?) ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, event_id, room_id),
            )
            if inserted.rowcount == 1:
                self._note_arrival(scope, event_id)
        return inserted.rowcount == 1

    def retire_session(self, server_url, identity, scope, harness, profile):
        with self._db:
            self._db.execute(
                """
                INSERT INTO retired_sessions VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (server_url, harness_instance_id, session_key) DO NOTHING
                """,
                (
                    server_url, *identity, scope, harness,
                    profile["member_id"], profile["role_description"],
                ),
            )
            self._db.execute(
                "DELETE FROM wake_permissions WHERE harness_instance_id = ? AND session_key = ?",
                identity,
            )
            self._db.execute(
                "DELETE FROM session_leases WHERE harness_instance_id = ? AND session_key = ?",
                identity,
            )
            self._db.execute(
                "UPDATE binding_members SET retirement_generation = NULL WHERE binding_scope = ?",
                (scope,),
            )

    def retired_sessions(self, server_url):
        cursor = self._db.execute(
            """
            SELECT r.harness_instance_id, r.session_key, r.scope, r.harness, r.member_id,
                   r.role_description, b.owner_id
            FROM retired_sessions AS r
            LEFT JOIN binding_members AS b ON b.binding_scope = r.scope
            WHERE r.server_url = ?
            ORDER BY r.harness_instance_id, r.session_key
            """,
            (server_url,),
        )
        with closing(cursor):
            fields = tuple(column[0] for column in cursor.description)
            return {
                (row[0], row[1]): dict(zip(fields, row, strict=True))
                for row in cursor
            }

    def record(self, scope, notice, preview="", *, epoch=1, deliver_dm=False, recovery=None, provisional=False):
        fields = {
            key: value for key, value in notice.items() if key not in ("kind", "scope")
        }
        with self._db:
            if notice.get("kind") == "dm":
                result = self._db.execute(
                    """
                    INSERT INTO dm_notices (
                        binding_scope, event_id, dm_id, message_id, sender_member_id,
                        state, harness_state, delivery_epoch, seen
                    ) VALUES (
                        :scope, :event_id, :dm_id, :message_id, :sender_member_id,
                        :state, :harness_state, :epoch, 0
                    )
                    ON CONFLICT (binding_scope, event_id) DO NOTHING
                    """,
                    {
                        "scope": scope, "epoch": epoch, **fields,
                        "state": PENDING if deliver_dm else SHOWN,
                        "harness_state": None if deliver_dm else "skipped",
                    },
                )
            else:
                result = self._db.execute(
                    """
                    INSERT INTO notices (
                        binding_scope, event_id, room_id, message_id, sender_member_id,
                        state, attempts, preview, harness_state, delivery_epoch
                    ) VALUES (
                        :scope, :event_id, :room_id, :message_id, :sender_member_id,
                        'pending', 0, :preview, :harness_state, :epoch
                    )
                    ON CONFLICT (binding_scope, event_id) DO NOTHING
                    """,
                    {"scope": scope, "preview": preview, "epoch": epoch, **fields,
                     "harness_state": "recovering" if provisional else None},
                )
            if result.rowcount == 1:
                if recovery:
                    self._queue_reconciliation(scope, notice["event_id"], 0, recovery)
                self._note_arrival(scope, notice["event_id"])
        return result.rowcount == 1

    def first_recovery(self, scope, epoch):
        return self._db.execute(
            "SELECT 1 FROM wake_recovery_epochs WHERE binding_scope = ? AND epoch >= ?", (scope, epoch),
        ).fetchone() is None

    def _release_recovered(self, scope, epoch, event, reason):
        released = self._db.execute(
            """UPDATE notices SET harness_state = 'waiting'
               WHERE binding_scope = ? AND event_id = ? AND delivery_epoch = ?
                 AND harness_state = 'recovering' AND completed_on_server = 0""",
            (scope, event, epoch),
        )
        if released.rowcount and reason:
            self._queue_reconciliation(scope, event, 0, reason)
        return bool(released.rowcount)

    def finish_recovery(self, scope, epoch, decisions):
        """Publish the first complete scan atomically. An interrupted scan cannot dispatch."""
        with self._db:
            for event, reason in decisions.items():
                self._release_recovered(scope, epoch, event, reason)
            self._db.execute(
                """INSERT INTO wake_recovery_epochs VALUES (?, ?) ON CONFLICT(binding_scope)
                   DO UPDATE SET epoch = MAX(epoch, excluded.epoch)""", (scope, epoch),
            )

    def recover_mention(
        self, scope, notice, preview, epoch, ambiguous, *, wake_allowed=False, recovery=None, provisional=False,
    ):
        """Return whether the notice arrived and whether its dispatch state changed."""
        event_id = notice["event_id"]
        # Keep page arrivals readable, but fence their delivery until the final page.
        # Same-epoch rows already handled or dispatched never enter this state.
        # Unknown events first seen *after* recovery are ordinary arrivals.
        immediate = "taken" if not provisional and recovery == "taken" else None
        added = self.record(
            scope, notice, preview, epoch=epoch, recovery=immediate, provisional=provisional,
        )
        dispatch_changed = False
        with self._db:
            reset = self._db.execute(
                """UPDATE notices SET delivery_epoch = ?, harness_state = ?,
                       state = 'pending', completed_on_server = 0, redeliver_count = ?
                   WHERE binding_scope = ? AND event_id = ? AND delivery_epoch < ?""",
                (epoch, "recovering" if provisional else "waiting", int(ambiguous), scope, event_id, epoch),
            )
            if reset.rowcount:
                # Only an unspent budget can change on takeover. The previous
                # epoch's local evidence cannot overrule the Server's decision.
                self._db.execute(
                    "DELETE FROM wake_reconciliation WHERE binding_scope = ? AND event_id = ? AND state = 'pending'",
                    (scope, event_id),
                )
                if immediate:
                    self._queue_reconciliation(scope, event_id, 0, immediate)
                self._note_arrival(scope, event_id)
            elif ambiguous:
                tagged = self._db.execute(
                    """UPDATE notices SET redeliver_count = 1
                       WHERE binding_scope = ? AND event_id = ? AND delivery_epoch = ?
                         AND redeliver_count = 0""", (scope, event_id, epoch),
                )
                dispatch_changed = bool(tagged.rowcount)
            if not provisional and not added and not reset.rowcount:
                # A provisional row omitted from the successful scan (e.g. lost
                # room access) stays fenced until a readable page includes it.
                dispatch_changed |= self._release_recovered(scope, epoch, event_id, recovery)
            if wake_allowed:
                requeued = self._db.execute(
                    """UPDATE notices SET harness_state = 'waiting'
                       WHERE binding_scope = ? AND event_id = ? AND delivery_epoch = ?
                         AND harness_state = 'not_allowed' AND completed_on_server = 0""",
                    (scope, event_id, epoch),
                )
                dispatch_changed |= bool(requeued.rowcount)
        arrived = added or bool(reset.rowcount)
        return arrived, arrived or dispatch_changed

    def requeue_not_allowed(self, scope, epoch, admits, batch=500):
        """Return unhandled `not_allowed` mentions the current policy admits to `waiting`.

        `not_allowed` is not final (mcp-client-v1.md#replaying-not_allowed-mentions).
        Pages past rows that stay denied so a later admitted mention is never starved.
        A mention handled on the Server stays as it is, so it is never replayed. DM and
        room control notices live in their own tables and are not touched here.
        """
        admitted, after = [], 0
        while True:
            rows = self._db.execute(
                """SELECT event_id, room_id, message_id, sender_member_id FROM notices
                   WHERE binding_scope = ? AND delivery_epoch = ? AND event_id > ?
                     AND harness_state = 'not_allowed' AND completed_on_server = 0
                   ORDER BY event_id LIMIT ?""",
                (scope, epoch, after, batch),
            ).fetchall()
            admitted.extend(
                event_id
                for event_id, room_id, message_id, sender in rows
                if admits({
                    "event_id": event_id, "room_id": room_id,
                    "message_id": message_id, "sender_member_id": sender,
                })
            )
            if len(rows) < batch:
                break
            after = rows[-1][0]
        if not admitted:
            return False
        with self._db:
            changed = self._db.executemany(
                """UPDATE notices SET harness_state = 'waiting'
                   WHERE binding_scope = ? AND event_id = ? AND delivery_epoch = ?
                     AND harness_state = 'not_allowed' AND completed_on_server = 0""",
                [(scope, event_id, epoch) for event_id in admitted],
            )
        return changed.rowcount > 0

    def record_room_notice(self, scope, notice):
        with self._db:
            inserted = self._db.execute(
                """
                INSERT INTO room_control_notices (binding_scope, event_id, room_id, kind, payload)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, notice["event_id"], notice["room_id"], notice["kind"], json.dumps(notice)),
            )
            if inserted.rowcount == 1:
                self._note_arrival(scope, notice["event_id"])
        return inserted.rowcount == 1

    def record_local_notice(self, scope, notice, replaces=None):
        """Insert once; a recorded notice replaces the row `replaces` names."""
        event_id, payload = notice["event_id"], json.dumps(notice)
        with self._db:
            if replaces == event_id:
                written = self._db.execute(
                    "UPDATE local_notices SET kind = ?, payload = ?, delivered = 0 "
                    "WHERE binding_scope = ? AND event_id = ?",
                    (notice["kind"], payload, scope, event_id),
                )
                if written.rowcount == 1:
                    self._note_arrival(scope, event_id)
                    return True
            written = self._db.execute(
                """
                INSERT INTO local_notices (binding_scope, event_id, kind, payload)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (binding_scope, event_id) DO NOTHING
                """,
                (scope, event_id, notice["kind"], payload),
            )
            if written.rowcount != 1:
                # Keep the earlier notice when nothing replaces it.
                return False
            self._note_arrival(scope, event_id)
            if replaces is not None and replaces != event_id:
                self._db.execute(
                    "DELETE FROM local_notices WHERE binding_scope = ? AND event_id = ?",
                    (scope, replaces),
                )
                for table in ("late_notices", "withheld_notices"):
                    self._db.execute(
                        f"DELETE FROM {table} WHERE binding_scope = ? AND event_id = ?",
                        (scope, replaces),
                    )
        return True

    def last_contact(self, scope):
        row = self._db.execute(
            "SELECT last_contact FROM binding_contacts WHERE binding_scope = ?", (scope,)
        ).fetchone()
        return row and row[0]

    def save_contact(self, scope, at):
        with self._db:
            self._db.execute(
                "INSERT INTO binding_contacts VALUES (?, ?) ON CONFLICT (binding_scope) "
                "DO UPDATE SET last_contact = excluded.last_contact",
                (scope, at),
            )

    def pending_room_notices(self, scope):
        return [
            json.loads(payload)
            for (payload,) in self._db.execute(
                """
                SELECT payload FROM room_control_notices
                WHERE binding_scope = ? AND harness_attempted = 0
                ORDER BY event_id
                """,
                (scope,),
            )
        ]

    def is_check_in(self, scope, event_id) -> bool:
        return self._db.execute(
            """SELECT 1 FROM room_control_notices
               WHERE binding_scope = ? AND event_id = ?
                 AND kind IN ('liveness_check', 'idle_check')""",
            (scope, event_id),
        ).fetchone() is not None

    def legacy_liveness_check(self, scope, event_id) -> dict | None:
        """Return the persisted check if its room and text identify one local notice."""
        row = self._db.execute(
            """SELECT notice.payload FROM room_control_notices AS notice
               WHERE notice.binding_scope = ? AND notice.event_id = ?
                 AND notice.kind = 'liveness_check'
                 AND NOT EXISTS (
                     SELECT 1 FROM room_control_notices AS other
                     WHERE other.room_id = notice.room_id
                       AND (other.binding_scope != notice.binding_scope
                            OR other.event_id != notice.event_id)
                       AND json_extract(other.payload, '$.text') = json_extract(notice.payload, '$.text')
                 )""",
            (scope, event_id),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def mark_room_notice_attempted(self, scope, event_id):
        with self._db:
            self._db.execute(
                """
                UPDATE room_control_notices SET harness_attempted = 1
                WHERE binding_scope = ? AND event_id = ?
                """,
                (scope, event_id),
            )

    def page(self, scope, after, limit, late=True, *, rooms=None, arrivals=(), include_dms=True):
        """Notices after the cursor, in event order.

        With `late`, the page also holds notices recorded behind an event that an
        earlier read already returned, so a reader that keeps a cursor sees them.
        `rooms` keeps only notices without a room or in those rooms, filtered in the
        query so excluded notices never use up `limit` (#341).
        """
        if after >= 2**63 - 1:
            return []
        room_filter = (
            "1" if rooms is None
            else "(room_id IS NULL OR lower(room_id) IN (SELECT value FROM json_each(:rooms)))"
        )
        wanted = (
            "binding_scope = :scope AND (event_id > :after OR (:late AND event_id IN ("
            "SELECT event_id FROM late_notices WHERE binding_scope = :scope "
            "UNION ALL SELECT event_id FROM withheld_notices WHERE binding_scope = :scope)))"
        )
        cursor = self._db.execute(
            f"""
            SELECT event_id, room_id, dm_id, message_id, sender_member_id, kind, payload
            FROM (
                SELECT event_id, room_id, NULL AS dm_id, message_id, sender_member_id,
                    'mention' AS kind, NULL AS payload
                FROM notices WHERE {wanted} AND (completed_on_server = 0 OR NOT EXISTS (
                    SELECT 1 FROM wake_reconciliation r
                    WHERE r.binding_scope = notices.binding_scope AND r.event_id = notices.event_id))
                UNION ALL
                SELECT event_id, NULL, dm_id, message_id, sender_member_id, 'dm', NULL
                FROM dm_notices WHERE {wanted} AND :include_dms
                UNION ALL
                SELECT event_id, room_id, NULL, NULL, NULL, 'room_left', NULL
                FROM room_departure_notices WHERE {wanted}
                UNION ALL
                SELECT event_id, room_id, NULL, NULL, NULL, 'member_joined', payload
                FROM room_arrival_notices
                WHERE {wanted} AND json_array(room_id, membership_id) IN (
                    SELECT value FROM json_each(:arrivals)
                )
                UNION ALL
                SELECT event_id, room_id, NULL, NULL, NULL, kind, payload
                FROM room_control_notices WHERE {wanted}
                UNION ALL
                SELECT event_id, NULL, NULL, NULL, NULL, kind, payload
                FROM local_notices WHERE {wanted}
            ) WHERE {room_filter} ORDER BY event_id LIMIT :limit
            """,
            {
                "scope": scope, "after": after, "late": int(late), "limit": limit,
                "include_dms": int(include_dms),
                "rooms": json.dumps(sorted(rooms or ())),
                "arrivals": json.dumps(sorted(arrivals)),
            },
        )
        with closing(cursor):
            rows = []
            for event_id, room_id, dm_id, message_id, sender, kind, payload in cursor:
                if payload is not None:
                    rows.append(json.loads(payload))
                elif kind == "room_left":
                    rows.append({"event_id": event_id, "kind": kind, "room_id": room_id})
                elif kind == "mention":
                    rows.append(
                        {
                            "event_id": event_id,
                            "room_id": room_id,
                            "message_id": message_id,
                            "sender_member_id": sender,
                        }
                    )
                else:
                    rows.append(
                        {
                            "event_id": event_id,
                            "kind": "dm",
                            "dm_id": dm_id,
                            "message_id": message_id,
                            "sender_member_id": sender,
                        }
                    )
                if kind in ("mention", "dm"):
                    receipt = self._db.execute(
                        "SELECT state FROM wake_reconciliation WHERE binding_scope = ? AND event_id = ?",
                        (scope, event_id),
                    ).fetchone()
                    if receipt and receipt[0] == "undelivered":
                        rows[-1]["undelivered"] = True
        return rows

    def mark_delivered(self, scope, event_ids, after=0):
        """Record that a read from `after` returned these notices to the session.

        The caller's cursor counts as read too: a caller can hold one that this
        store never recorded, such as one kept from before the store tracked reads.
        """
        addresses = [(scope, event_id) for event_id in event_ids]
        if after >= 2**63 - 1:
            # `page` answers such a cursor with nothing; it names no position to keep.
            after = 0
        with self._db:
            if addresses or after > 0:
                self._db.execute(
                    """
                    INSERT INTO feed_positions (binding_scope, returned_through) VALUES (?, ?)
                    ON CONFLICT (binding_scope) DO UPDATE
                    SET returned_through = excluded.returned_through
                    -- An idle poll repeats its cursor and must not cost a disk write.
                    WHERE excluded.returned_through > returned_through
                    """,
                    (scope, max([after, *event_ids])),
                )
                # A withheld arrival is still eligible after the board is acknowledged
                # or the authority reconnects, even behind a later returned notice.
                if addresses:
                    self._db.execute(
                        "INSERT OR IGNORE INTO late_notices (binding_scope, event_id) "
                        "SELECT binding_scope, event_id FROM room_arrival_notices "
                        "WHERE binding_scope = ? AND delivered = 0 AND event_id > ? AND event_id <= ?",
                        (scope, after, max(event_ids)),
                    )
                for table in ("late_notices", "withheld_notices"):
                    self._db.executemany(
                        f"DELETE FROM {table} WHERE binding_scope = ? AND event_id = ?",
                        addresses,
                    )
            # Reading a DM notice never suppresses queued desktop or harness delivery.
            self._db.executemany(
                "UPDATE dm_notices SET seen = 1 WHERE binding_scope = ? AND event_id = ? AND seen = 0",
                addresses,
            )
            self._db.executemany(
                "UPDATE notices SET state = 'delivered' "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE room_arrival_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE room_departure_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE room_control_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )
            self._db.executemany(
                "UPDATE local_notices SET delivered = 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                addresses,
            )

    def unread_dms(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM dm_notices WHERE binding_scope = ? AND seen = 0",
            (scope,),
        ).fetchone()
        return count

    def unread_room_notices(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM room_control_notices WHERE binding_scope = ? AND delivered = 0",
            (scope,),
        ).fetchone()
        return count

    def unread_departures(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM room_departure_notices "
            "WHERE binding_scope = ? AND delivered = 0",
            (scope,),
        ).fetchone()
        return count

    def unread(self, scope):
        (count,) = self._db.execute(
            "SELECT count(*) FROM notices "
            "WHERE binding_scope = ? AND state != 'delivered'",
            (scope,),
        ).fetchone()
        return count

    def state(self, scope, event_id):
        row = self._db.execute(
            "SELECT state, attempts, harness_state FROM notices "
            "WHERE binding_scope = ? AND event_id = ?",
            (scope, event_id),
        ).fetchone()
        return row and {"state": row[0], "attempts": row[1], "harness_state": row[2]}

    def undecided(self, scope, limit=100, *, epoch=None):
        """Directed messages not yet decided for the harness, oldest first."""
        pending = """
            WHERE binding_scope = :scope
                AND event_id NOT IN (SELECT event_id FROM wake_reconciliation WHERE binding_scope = :scope)
                AND (harness_state IS NULL OR harness_state = 'waiting')
                AND (:epoch IS NULL OR delivery_epoch = :epoch)
        """
        cursor = self._db.execute(
            f"""
            SELECT event_id, room_id, message_id, sender_member_id, redeliver_count, NULL
            FROM notices {pending} AND completed_on_server = 0
            UNION ALL
            SELECT event_id, NULL, message_id, sender_member_id, 0, dm_id
            FROM dm_notices {pending}
            ORDER BY event_id LIMIT :limit
            """,
            {"scope": scope, "epoch": epoch, "limit": limit},
        )
        with closing(cursor):
            notices = []
            for event_id, room_id, message_id, sender, redeliver_count, dm_id in cursor:
                notice = {"event_id": event_id, "message_id": message_id, "sender_member_id": sender}
                if dm_id is None:
                    notice.update(room_id=room_id, redeliver_count=redeliver_count)
                else:
                    notice.update(kind="dm", dm_id=dm_id)
                notices.append(notice)
        return notices

    def batch_notices(self, scope, epoch, event_ids):
        marks = ", ".join("?" for _ in event_ids)
        rows = self._db.execute(
            "SELECT event_id, room_id, message_id, sender_member_id, redeliver_count "
            "FROM notices WHERE binding_scope = ? AND delivery_epoch = ? "
            f"AND event_id IN ({marks}) ORDER BY event_id",
            (scope, epoch, *event_ids),
        )
        return [
            {**dict(zip(_FIELDS, row[:4], strict=True)), "redeliver_count": row[4]}
            for row in rows
        ]

    def earlier_chat_blocked(self, scope, epoch, current_key):
        return self._db.execute(
            """SELECT 1 FROM codex_dispatch_slots
               WHERE binding_scope = ? AND binding_epoch < ? AND thread_id != ?
                 AND typeof(thread_id) = 'text' AND kind IN ('mention', 'mention-batch')
                 AND phase NOT IN ('submitted', 'failed', 'waiting')
                 AND unresolved_since IS NOT NULL LIMIT 1""",
            (scope, epoch, current_key),
        ).fetchone() is not None

    def dispatch_held(self, thread_id):
        return self._db.execute(
            """SELECT 1 FROM codex_dispatch_slots WHERE thread_id = ?
               AND unresolved_since IS NOT NULL AND phase IN ('in_flight', 'queued', 'submitting')""",
            (thread_id,),
        ).fetchone() is not None

    def dispatch_slot(self, thread_id) -> DispatchSlot | None:
        row = self._db.execute(
            """SELECT binding_scope, binding_epoch, kind, event_id, phase, submission_id,
                      server_tracked, notice_read, attempt, batch_revision, batch_sealed,
                      candidate_writing, control_digest, unresolved_since,
                      confirmed, candidate, earlier
               FROM codex_dispatch_slots WHERE thread_id = ?""",
            (thread_id,),
        ).fetchone()
        if row is None:
            return None
        *fields, confirmed, candidate, earlier = row
        return DispatchSlot(*fields)._replace(
            confirmed=_decode_manifest(confirmed),
            candidate=_decode_manifest(candidate),
            earlier=tuple((tuple(events), digest) for events, digest in json.loads(earlier)),
        )

    def begin_dispatch_slot(self, thread_id, scope, epoch, kind, event_id, server_tracked, candidate=None):
        counter_event = 0 if candidate is not None else event_id
        with self._db:
            created = self._db.execute(
                """INSERT INTO codex_dispatch_slots
                       (thread_id, binding_scope, binding_epoch, kind, event_id, phase,
                        server_tracked, batch_revision, candidate)
                   VALUES (?, ?, ?, ?, ?, 'reserving', ?, ?, ?)
                   ON CONFLICT (thread_id) DO NOTHING""",
                (thread_id, scope, epoch, kind, event_id, int(server_tracked),
                 int(candidate is not None), None if candidate is None else json.dumps(candidate)),
            )
            if not created.rowcount:
                return None
            self._db.execute(
                """INSERT INTO codex_attempt_numbers VALUES (?, ?, ?, ?, 1)
                   ON CONFLICT(binding_scope, binding_epoch, kind, event_id)
                   DO UPDATE SET attempt = attempt + 1""",
                (scope, epoch, kind, counter_event),
            )
            self._db.execute(
                """UPDATE codex_dispatch_slots SET attempt = (
                       SELECT attempt FROM codex_attempt_numbers
                       WHERE binding_scope = ? AND binding_epoch = ? AND kind = ? AND event_id = ?
                   ) WHERE thread_id = ?""",
                (scope, epoch, kind, counter_event, thread_id),
            )
            return self.dispatch_slot(thread_id)

    def stage_batch(self, thread_id, slot, event_ids, digest):
        with self._db:
            changed = self._db.execute(
                """UPDATE codex_dispatch_slots
                   SET candidate = ?, batch_revision = batch_revision + 1
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND attempt = ? AND batch_revision = ? AND candidate IS NULL""",
                (json.dumps((event_ids, digest)), thread_id, slot.scope, slot.epoch,
                 slot.attempt, slot.batch_revision),
            )
            return self.dispatch_slot(thread_id) if changed.rowcount else None

    def confirm_batch(self, thread_id, slot, phase, submission_id=None):
        if slot.candidate is None:
            return slot
        earlier = slot.earlier if slot.confirmed is None else (*slot.earlier, slot.confirmed)
        with self._db:
            changed = self._db.execute(
                """UPDATE codex_dispatch_slots
                   SET confirmed = candidate, candidate = NULL, candidate_writing = 0, phase = ?,
                       submission_id = COALESCE(?, submission_id), earlier = ?
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND attempt = ? AND batch_revision = ? AND candidate IS NOT NULL""",
                (phase, submission_id, json.dumps(earlier), thread_id, slot.scope, slot.epoch,
                 slot.attempt, slot.batch_revision),
            )
            if not changed.rowcount:
                return None
            self._set_batch_states(slot, slot.candidate[0], "in_flight")
            return self.dispatch_slot(thread_id)

    def record_turn_end(self, thread_id, slot, status, manifest=None):
        """Fence the taken input and create its notice budget in one durable write."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self.dispatch_slot(thread_id) != slot:
                return None
            events = (slot.event_id,)
            if manifest is not None:
                events = manifest[0]
                for replaced in (slot.confirmed, slot.candidate):
                    if replaced is not None:
                        self._set_batch_states(slot, replaced[0], "waiting")
                self._set_batch_states(slot, events, "submitted")
            self._db.execute(
                """UPDATE codex_dispatch_slots SET phase = 'submitted',
                   confirmed = ?, candidate = NULL, candidate_writing = 0, earlier = '[]'
                   WHERE thread_id = ?""",
                (json.dumps(manifest) if manifest else None, thread_id),
            )
            if slot.server_tracked:
                self._db.execute("INSERT OR REPLACE INTO wake_taken VALUES (?, ?)", (slot.marker, json.dumps(events)))
            if slot.kind in ("mention", "mention-batch") or (slot.kind == "dm" and status == "failed_turn"):
                for event in events:
                    if slot.kind == "dm" or self._db.execute(
                        "SELECT 1 FROM notices WHERE binding_scope = ? AND event_id = ? AND delivery_epoch = ?",
                        (slot.scope, event, slot.epoch),
                    ).fetchone():
                        self._queue_reconciliation(slot.scope, event, slot.epoch, status)
            return self.dispatch_slot(thread_id)

    def taken_events(self, slot):
        result = self._db.execute("SELECT event_ids FROM wake_taken WHERE marker = ?", (slot.marker,)).fetchone()
        return json.loads(result[0]) if result else None

    def _queue_reconciliation(self, scope, event, epoch, reason):
        self._db.execute(
            """INSERT INTO wake_reconciliation VALUES (?, ?, ?, ?, 'pending')
               ON CONFLICT (binding_scope, event_id) DO NOTHING""", (scope, event, epoch, reason),
        )

    def has_reconciliations(self, scope, epoch):
        return self._db.execute(
            """SELECT 1 FROM wake_reconciliation r
               LEFT JOIN notices n USING (binding_scope, event_id)
               LEFT JOIN dm_notices d USING (binding_scope, event_id)
               WHERE r.binding_scope = ? AND r.state = 'pending'
                 AND ((n.completed_on_server = 0 AND n.delivery_epoch = ?) OR d.event_id IS NOT NULL) LIMIT 1""",
            (scope, epoch),
        ).fetchone() is not None

    def reconciliations(self, scope, epoch):
        rows = self._db.execute(
            """SELECT event_id, message_id, sender_member_id, room_id, NULL, reason, origin_epoch
               FROM notices n JOIN wake_reconciliation r USING (binding_scope, event_id)
               WHERE binding_scope = ? AND delivery_epoch = ? AND r.state = 'pending' AND completed_on_server = 0
               UNION ALL
               SELECT event_id, message_id, sender_member_id, NULL, dm_id, reason, origin_epoch
               FROM dm_notices n JOIN wake_reconciliation r USING (binding_scope, event_id)
               WHERE binding_scope = ? AND r.state = 'pending'
               ORDER BY event_id""", (scope, epoch, scope),
        )
        return [
            dict(event_id=event, message_id=message, sender_member_id=sender, reason=reason,
                 origin_epoch=epoch, **({"room_id": room} if room else {"dm_id": dm, "kind": "dm"}))
            for event, message, sender, room, dm, reason, epoch in rows
        ]

    def reserve_reconciliation(self, scope, notices):
        """A crash after reservation consumes the budget and leaves delivery unknown."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            for notice in notices:
                event = notice["event_id"]
                changed = self._db.execute(
                    """UPDATE wake_reconciliation SET state = 'undelivered'
                       WHERE binding_scope = ? AND event_id = ? AND state = 'pending'""", (scope, event),
                )
                if not changed.rowcount or self.mention_handled(scope, event):
                    self._db.rollback()
                    return False
            return True

    def reconciliation_delivered(self, scope, notices):
        with self._db:
            for notice in notices:
                args = (scope, notice["event_id"])
                self._db.execute(
                    """UPDATE wake_reconciliation SET state = 'delivered'
                       WHERE binding_scope = ? AND event_id = ? AND state = 'undelivered'""", args,
                )

    def mark_one_shot_unknown(self, thread_id, slot):
        """Fence every candidate atomically before an unobservable external write."""
        if slot.candidate is None:
            return None
        with self._db:
            changed = self._db.execute(
                """UPDATE codex_dispatch_slots
                   SET confirmed = candidate, candidate = NULL, candidate_writing = 0, phase = 'unknown'
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND attempt = ? AND batch_revision = ? AND candidate IS NOT NULL""",
                (thread_id, slot.scope, slot.epoch, slot.attempt, slot.batch_revision),
            )
            if not changed.rowcount:
                return None
            self._set_batch_states(slot, slot.candidate[0], "unknown")
            return self.dispatch_slot(thread_id)

    def discard_batch_candidate(self, thread_id, slot):
        with self._db:
            self._db.execute(
                """UPDATE codex_dispatch_slots SET candidate = NULL, candidate_writing = 0
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND attempt = ? AND batch_revision = ?""",
                (thread_id, slot.scope, slot.epoch, slot.attempt, slot.batch_revision),
            )

    def mark_batch_writing(self, thread_id, slot):
        with self._db:
            changed = self._db.execute(
                """UPDATE codex_dispatch_slots SET candidate_writing = 1
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND attempt = ? AND batch_revision = ? AND candidate IS NOT NULL""",
                (thread_id, slot.scope, slot.epoch, slot.attempt, slot.batch_revision),
            )
            return bool(changed.rowcount)

    def seal_batch(self, thread_id, slot):
        with self._db:
            self._db.execute(
                """UPDATE codex_dispatch_slots SET batch_sealed = 1
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND attempt = ? AND batch_revision = ? AND candidate IS NULL""",
                (thread_id, slot.scope, slot.epoch, slot.attempt, slot.batch_revision),
            )

    def _set_batch_states(self, slot, event_ids, state):
        self._db.executemany(
            """UPDATE notices SET harness_state = ?
               WHERE binding_scope = ? AND event_id = ? AND delivery_epoch = ?""",
            ((state, slot.scope, event_id, slot.epoch) for event_id in event_ids),
        )

    def note_control_read(self, scope, epoch, thread_id, event_ids):
        if thread_id is None:
            return
        with self._db:
            self._db.executemany(
                """UPDATE codex_dispatch_slots SET notice_read = 1
                   WHERE thread_id = ? AND binding_scope = ? AND event_id = ? AND binding_epoch <= ?
                       AND kind IN ('control', 'departure', 'dm') AND phase IN ('submitting', 'in_flight')
                       AND notice_read = 0""",
                ((thread_id, scope, event_id, epoch) for event_id in event_ids),
            )

    def dm_sender(self, scope, event_id):
        row = self._db.execute(
            "SELECT sender_member_id FROM dm_notices WHERE binding_scope = ? AND event_id = ?",
            (scope, event_id),
        ).fetchone()
        return row[0] if row is not None else None

    def note_dm_reply(self, scope, epoch, event_id, dm_id, reply_id):
        with self._db:
            self._db.execute(
                """UPDATE codex_dispatch_slots SET notice_read = 1
                   WHERE binding_scope = ? AND binding_epoch = ? AND event_id = ? AND kind = 'dm'
                     AND phase IN ('submitting', 'in_flight')
                     AND EXISTS (SELECT 1 FROM dm_notices WHERE binding_scope = ?
                         AND event_id = ? AND dm_id = ? AND message_id < ?)""",
                (scope, epoch, event_id, scope, event_id, dm_id, reply_id),
            )

    def note_dispatch_wait(self, thread_id, slot, since):
        with self._db:
            self._db.execute(
                """UPDATE codex_dispatch_slots SET unresolved_since = ?
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND kind = ? AND event_id = ? AND attempt = ? AND batch_revision = ?""",
                (since, thread_id, slot.scope, slot.epoch,
                 slot.kind, slot.event_id, slot.attempt, slot.batch_revision),
            )

    def update_dispatch_slot(self, thread_id, slot, phase, submission_id=None, *, control_digest=None):
        with self._db:
            updated = self._db.execute(
                """UPDATE codex_dispatch_slots
                   SET phase = ?, submission_id = COALESCE(?, submission_id),
                       control_digest = COALESCE(?, control_digest)
                   WHERE thread_id = ? AND binding_scope = ? AND binding_epoch = ?
                       AND kind = ? AND event_id = ? AND attempt = ? AND batch_revision = ?""",
                (phase, submission_id, control_digest, thread_id, slot.scope, slot.epoch,
                 slot.kind, slot.event_id, slot.attempt, slot.batch_revision),
            )
            return bool(updated.rowcount)

    def clear_dispatch_slot(self, thread_id, slot, mention_state):
        with self._db:
            cleared = self._db.execute(
                """DELETE FROM codex_dispatch_slots WHERE thread_id = ? AND binding_scope = ?
                       AND binding_epoch = ? AND kind = ? AND event_id = ?
                       AND attempt = ? AND batch_revision = ?""",
                (thread_id, slot.scope, slot.epoch, slot.kind, slot.event_id, slot.attempt,
                 slot.batch_revision),
            )
            if not cleared.rowcount:
                return False
            self._db.execute("DELETE FROM wake_taken WHERE marker = ?", (slot.marker,))
            if slot.kind in ("mention", "dm"):
                table = _delivery_table(slot.kind)
                self._db.execute(
                    f"""UPDATE {table} SET harness_state = ? WHERE binding_scope = ?
                       AND event_id = ? AND delivery_epoch = ?""",
                    (mention_state, slot.scope, slot.event_id, slot.epoch),
                )
            elif slot.kind == "mention-batch":
                if slot.candidate is not None:
                    self._set_batch_states(slot, slot.candidate[0], "waiting")
                if slot.confirmed is not None:
                    self._set_batch_states(slot, slot.confirmed[0], mention_state)
            elif slot.kind == "control" and mention_state in ("submitted", "failed", "retry_control"):
                self._db.execute(
                    "UPDATE room_control_notices SET harness_attempted = ? WHERE binding_scope = ? AND event_id = ?",
                    (mention_state != "retry_control", slot.scope, slot.event_id),
                )
            return True

    def mention_handled(self, scope, event_id):
        return self._db.execute(
            "SELECT 1 FROM notices WHERE binding_scope = ? AND event_id = ? AND completed_on_server = 1",
            (scope, event_id),
        ).fetchone() is not None

    def mark_handled(self, scope, event_id):
        """Project an explicit Server handling receipt for this mention."""
        with self._db:
            self._db.execute(
                "UPDATE notices SET completed_on_server = 1 WHERE binding_scope = ? AND event_id = ?",
                (scope, event_id),
            )

    def mark_wake_reply(self, scope, event_id, *, room_id, reply_id):
        """A legacy room receipt counts only after the source message and in its room."""
        with self._db:
            self._db.execute(
                """UPDATE notices SET completed_on_server = 1 WHERE binding_scope = ? AND event_id = ?
                       AND room_id = ? AND message_id < ?""",
                (scope, event_id, room_id, reply_id),
            )

    def set_harness_state(self, scope, event_id, state, *, epoch=None, kind=None):
        table = _delivery_table(kind)
        with self._db:
            self._db.execute(
                f"""UPDATE {table} SET harness_state = ? WHERE binding_scope = ? AND event_id = ?
                      AND (? IS NULL OR delivery_epoch = ?) AND harness_state IS NOT ?""",
                (state, scope, event_id, epoch, epoch, state),
            )

    def abandon_submitting(self, scope):
        """A submission that never settled has an unknown result: never resend."""
        with self._db:
            for table in ("notices", "dm_notices"):
                self._db.execute(
                    f"UPDATE {table} SET harness_state = 'unknown' "
                    "WHERE binding_scope = ? AND harness_state = 'submitting'",
                    (scope,),
                )

    def uuid_session_keys(self, harness_instance_id, session_key):
        """Find all legacy spellings, including pending or rejected sessions."""
        return {
            row[0] for row in self._db.execute(
                "SELECT session_key FROM sessions "
                "WHERE harness_instance_id = ? AND session_key = ? COLLATE NOCASE",
                (harness_instance_id, session_key),
            )
        }

    def message_approval(self, identity, *, create=False):
        if create:
            with self._db:
                self._db.execute("""
                    INSERT OR IGNORE INTO message_approvals
                    SELECT harness_instance_id, session_key, lower(hex(randomblob(16)))
                    FROM sessions WHERE harness_instance_id = ? AND session_key = ? AND state = 'approved'
                """, identity)
        row = self._db.execute("""
            SELECT incarnation FROM message_approvals WHERE harness = ? AND session = ?
        """, identity).fetchone()
        return row[0] if row else None

    def remember_message_owner(self, profile, owner_key, member, account):
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO message_owners VALUES (?, ?, ?, ?)",
                             (profile, _credential_id(owner_key), member, account))

    def message_owner_scopes(self, profile, owner_key):
        return set(self._db.execute(
            "SELECT member, account FROM message_owners WHERE profile = ? AND credential = ?",
            (profile, _credential_id(owner_key)),
        ))


    def session(self, harness_instance_id, session_key):
        row = self._db.execute(
            "SELECT member_token, state, harness FROM sessions "
            "WHERE harness_instance_id = ? AND session_key = ?",
            (harness_instance_id, session_key),
        ).fetchone()
        if row is None:
            return None
        return {
            "harness_instance_id": harness_instance_id,
            "session_key": session_key,
            "member_token": row[0],
            "state": row[1],
            "harness": row[2],
        }

    def _assign_credential(self, member_token, server_url):
        """Inside the caller's transaction."""
        self._db.execute(
            "INSERT OR IGNORE INTO credential_servers (credential, server_url) VALUES (?, ?)",
            (_credential_id(member_token), server_url),
        )

    def refused_since(self, member_token, server_url):
        row = self._db.execute(
            "SELECT refused_since FROM credential_servers WHERE credential = ? AND server_url = ?",
            (_credential_id(member_token), server_url),
        ).fetchone()
        return row and row[0]

    def mark_refused(self, member_token, server_url, since):
        """``None`` once the Server accepts it again."""
        with self._db:
            self._assign_credential(member_token, server_url)
            self._db.execute(
                "UPDATE credential_servers SET refused_since = ? WHERE credential = ? AND server_url = ?",
                (since, _credential_id(member_token), server_url),
            )

    def credential_belongs(self, binding, server_url):
        return self._db.execute(
            "SELECT 1 FROM credential_servers WHERE credential = ? AND server_url = ? "
            # The scope is a digest of the address and the credential, and its row is
            # written only after the Server there named this credential's member.
            "UNION ALL SELECT 1 FROM binding_members WHERE binding_scope = ?",
            (_credential_id(binding.member_token), server_url, binding_scope(server_url, binding)),
        ).fetchone() is not None

    def known_servers(self):
        """Every Server address this store holds records of."""
        return {
            row[0]
            for table in _SERVER_TABLES
            for row in self._db.execute(f"SELECT DISTINCT server_url FROM {table}")
            if not row[0].startswith("static:")
        }

    def use_credential(self, binding, server_url, *, aliases=(), configured=False):
        """The session's own credential if it may be sent to this address, else None.

        The one way from a stored session credential to a request
        (mcp-client-v1.md#session-attachment, #854). ``aliases`` are other names of
        the same address. ``configured`` is a static binding, whose credential the
        owner wrote beside the address.
        """
        same = {server_url, *aliases}
        if not any(self.credential_belongs(binding, address) for address in same):
            others = self.known_servers() - same
            if others and (
                not configured
                or any(self.credential_belongs(binding, address) for address in others)
            ):
                return None
        with self._db:
            self._assign_credential(binding.member_token, server_url)
        return binding.member_token

    def start_at(self, address, bindings):
        """Prepare for a Client at ``address``; return the other addresses of that Server."""
        with self._db:
            same = self._same_server(address)
            if self._db.execute(
                "SELECT 1 FROM server_addresses WHERE server_url = ''"
            ).fetchone() is None:
                self._settle_earlier_credentials(same, bindings)
                self._db.execute("INSERT INTO server_addresses VALUES ('', NULL, NULL)")
            self._db.execute(
                "INSERT OR REPLACE INTO server_addresses VALUES (?, ?, ?)",
                (address.key, address.label, address.server),
            )
        return same - {address.key}

    def _same_server(self, address):
        return {address.key, *address.spellings, *(row[0] for row in self._db.execute(
            "SELECT server_url FROM server_addresses WHERE server = ?", (address.server,)
        ))}

    def _settle_earlier_credentials(self, same, bindings):
        """Once: a store that had members, none of them here, was used elsewhere."""
        others = self.known_servers() - same
        if (
            self._db.execute("SELECT 1 FROM binding_members").fetchone() is None
            or self.known_servers() & same
            or any(self.credential_belongs(b, address) for b in bindings for address in same)
        ):
            return
        for binding in bindings:
            if not any(self.credential_belongs(binding, address) for address in others):
                self._assign_credential(binding.member_token, UNKNOWN_SERVER)

    def server_label(self, server_url):
        if server_url == UNKNOWN_SERVER:
            return "an earlier address this Client did not record"
        row = self._db.execute(
            "SELECT label FROM server_addresses WHERE server_url = ?", (server_url,)
        ).fetchone()
        if row is not None:
            return row[0]
        return server_url if "://" in server_url else None

    def credential_servers(self, binding, static=False):
        """The addresses that hold a credential of this session."""
        identity = (binding.harness_instance_id, binding.session_key)
        return {
            address for address in self.known_servers()
            if self.credential_belongs(binding, address)
            or self.session_member_binding(
                self._record(address, binding, static), identity
            ) is not None
        }

    @staticmethod
    def _record(address, binding, static):
        return "static:" + binding_scope(address, binding) if static else address

    def binding_confirmed(self, saved):
        """Whether a Server ever named the member of this saved binding."""
        return saved["member_id"] is not None or self.binding_member(saved["scope"]) is not None

    def move_server(self, source, address, bindings, static_bindings):
        """Let what belongs to ``source`` also be used at ``address``, in one transaction.

        It fills empty places only: a session that has any record at the target keeps it.
        Returns how many sessions changed.
        """
        moved, target = 0, address.key
        with self._db:
            names = self._same_server(address) - {source}
            retired, retired_here = self.retired_sessions(source), self.retired_sessions(target)
            for binding, static in [
                *((b, False) for b in bindings), *((b, True) for b in static_bindings)
            ]:
                identity = (binding.harness_instance_id, binding.session_key)
                old, new = (self._record(a, binding, static) for a in (source, target))
                here = self.session_member_binding(new, identity)  # Unbound holds nothing.
                if (
                    identity in retired_here
                    or here is not None and here["state"] != "unbound"
                    or self.pending_bind(new, identity) is not None
                    or here is None and any(
                        self._uses_own_credential(name, binding, static) for name in names
                    )
                ):
                    continue
                if identity in retired:
                    self._copy_server_rows("retired_sessions", source, target, _OF_SESSION, identity)
                elif (theirs := self._binding_at(source, old, binding)) is not None and (
                    here is None or theirs["state"] != "unbound"
                ):
                    self._bring(source, target, old, new, binding, theirs)
                else:
                    continue
                moved += 1
        return moved

    def _uses_own_credential(self, address, binding, static):
        """Whether the session has a member there with its own credential, or may have one.

        No record says that a credential was never sent: an older Client writes none.
        """
        saved = self.session_member_binding(
            self._record(address, binding, static), (binding.harness_instance_id, binding.session_key)
        )
        return (
            saved is None or (saved["state"], saved["member_token"]) == ("bound", binding.member_token)
        ) and self.credential_belongs(binding, address)

    def _binding_at(self, address, record, binding):
        """What a session is bound with at an address, or None."""
        saved = self.session_member_binding(record, (binding.harness_instance_id, binding.session_key))
        if saved is not None or not self.credential_belongs(binding, address):
            return saved
        scope = binding_scope(address, binding)
        member = self.binding_member(scope)
        return {
            "member_id": member and member[0], "member_token": binding.member_token,
            "scope": scope, "binding_epoch": 1, "wake_connected": True, "state": "bound",
            "displaced_by": None,
        }

    def _bring(self, source, target, old, new, binding, saved):
        identity = (binding.harness_instance_id, binding.session_key)
        self._assign_credential(saved["member_token"], target)
        if self.credential_belongs(binding, source):
            self._assign_credential(binding.member_token, target)
        self._copy_server_rows("pending_member_binds", old, new, _OF_SESSION, identity)
        member = saved["member_id"] or (self.binding_member(saved["scope"]) or (None,))[0]
        if member is None:
            # Nobody's yet. A scope for both addresses would record one Server's member at both.
            binding = replace(binding, member_token=saved["member_token"])
            saved = {**saved, "scope": binding_scope(target, binding)}
        self._save_binding_row(new, identity, saved)
        if member is not None:
            self._bring_member(source, target, member)

    def session_members(self, binding, static=False):
        """The members recorded for this session at any address, each with its notice scope."""
        identity = (binding.harness_instance_id, binding.session_key)
        found = {}
        for source in sorted(self.known_servers()):
            saved = self.session_member_binding(self._record(source, binding, static), identity)
            scopes = [binding_scope(source, binding), *([saved["scope"]] if saved else [])]
            for scope in dict.fromkeys(scopes):
                if (member := (self.binding_member(scope) or (None,))[0]) is not None:
                    found[member] = self.canonical_member_scope(source, member, scope)
        return found

    def bring_member(self, target, member):
        """Keep what is stored for a member under other addresses, now that it is bound here."""
        with self._db:
            for source in sorted(self.known_servers() - {target}):
                self._bring_member(source, target, member)

    def _bring_member(self, source, target, member):
        """Its unread notices, which the canonical scope names, and its wake grants."""
        member = (member.lower(),)
        self._copy_server_rows("member_canonical_scopes", source, target, "member_id = ?", member)
        grants = (
            "member_wake_permissions", "member_wake_owner_marks", "member_wake_grant_events",
        )
        if not any(
            self._db.execute(
                f"SELECT 1 FROM {table} WHERE server_url = ? AND member_id = ?", (target, *member)
            ).fetchone()
            for table in grants
        ):
            for table in grants:
                self._copy_server_rows(table, source, target, "member_id = ?", member)

    def refuse_binding(self, record, identity):
        """Forget a new credential that the Server does not take; return whether one was saved."""
        with self._db:
            return self._db.execute(
                f"DELETE FROM session_member_bindings WHERE server_url = ? AND {_OF_SESSION}",
                (record, *identity),
            ).rowcount > 0

    def _save_binding_row(self, record, identity, row):
        """Inside the caller's transaction."""
        self._db.execute(
            f"INSERT OR REPLACE INTO session_member_bindings (server_url, {_SAVED_BINDING}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record, *identity, *(row[name] for name in (
                "member_id", "member_token", "scope", "binding_epoch", "wake_connected",
                "state", "displaced_by",
            ))),
        )

    def _copy_server_rows(self, table, source, target, condition, values):
        columns = ", ".join(
            row[1] for row in self._db.execute(f"PRAGMA table_info({table})")
            if row[1] != "server_url"
        )
        self._db.execute(
            f"INSERT OR IGNORE INTO {table} (server_url, {columns}) "
            f"SELECT ?, {columns} FROM {table} WHERE server_url = ? AND {condition}",
            (target, source, *values),
        )

    def add_session(
        self, harness_instance_id, session_key, member_token, state, harness=None, *, server_url=None
    ):
        """``server_url`` is the address a newly generated credential belongs to."""
        with self._db:
            added = self._db.execute(
                "INSERT INTO sessions (harness_instance_id, session_key, member_token, state, harness) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (harness_instance_id, session_key) DO NOTHING",
                (harness_instance_id, session_key, member_token, state, harness),
            )
            if server_url is not None and added.rowcount:
                self._assign_credential(member_token, server_url)
        return self.session(harness_instance_id, session_key)

    def admit_session(self, identity, token, kind, server_url, folder):
        """Only undecided ordinary sessions can join. Never write an owner proof."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self.session(*identity)
            try:
                if self.worker_installation(identity[0]):
                    return row
            except sqlite3.Error:
                # A reservation read can fail between the initial check and this lock.
                # Leave admission undecided. Errors writing the session still propagate.
                return row
            if row is None:
                self._db.execute(
                    "INSERT INTO sessions (harness_instance_id, session_key, member_token, state, harness) "
                    "VALUES (?, ?, ?, 'approved', ?)", (*identity, token, kind),
                )
            elif row["state"] == "pending" and row["harness"] in (None, kind):
                token = row["member_token"]
                self._db.execute(
                    "UPDATE sessions SET state='approved', harness=? WHERE harness_instance_id=? "
                    "AND session_key=? AND state='pending'", (kind, *identity),
                )
                self._db.execute("DELETE FROM credential_servers WHERE credential=?", (_credential_id(token),))
            else:
                return row
            self._assign_credential(token, server_url)
            self._db.execute(
                "INSERT INTO session_admissions (harness_instance_id, session_key, joined_at, folder) "
                "VALUES (?, ?, ?, ?)", (*identity, datetime.now(UTC).isoformat(), folder),
            )
            return self.session(*identity)

    def fill_admission_folder(self, identity, folder):
        """Only automatic admissions have a row. A state change removes it."""
        with self._db:
            self._db.execute(
                "UPDATE session_admissions SET folder=? "
                "WHERE harness_instance_id=? AND session_key=? AND folder IS NULL",
                (folder, *identity),
            )

    def remember_label(self, scope, member_id, profile):
        if isinstance(profile.get("name"), str) and isinstance(profile.get("description"), str):
            with self._db:
                self._db.execute(
                    "INSERT INTO session_member_labels VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(scope, member_id) DO UPDATE SET name=excluded.name, "
                    "description=excluded.description WHERE name IS NOT excluded.name "
                    "OR description IS NOT excluded.description",
                    (scope, member_id, profile["name"], profile["description"]),
                )

    def admission_report(self, identity, session):
        admission = self._db.execute(
            "SELECT joined_at, folder FROM session_admissions WHERE harness_instance_id=? AND session_key=?",
            identity,
        ).fetchone()
        label = None
        if session and session.member_id:
            label = self._db.execute(
                "SELECT name, description FROM session_member_labels WHERE scope=? AND member_id=?",
                (session.scope, session.member_id),
            ).fetchone()
        return {
            "joined_by_itself": admission is not None,
            "joined_at": admission[0] if admission else None,
            "folder": admission[1] if admission else None,
            "member_name": label[0] if label else None,
            "member_description": label[1] if label else None,
        }

    def admission_seen(self, identity):
        """Whether the person has seen this chat in My sessions; None if it didn't join by itself.

        No list shows this mark: a Workspace row shows `new` instead (joining.md).
        """
        seen = self._db.execute(
            "SELECT seen FROM session_admissions WHERE harness_instance_id=? AND session_key=?",
            identity,
        ).fetchone()
        return bool(seen[0]) if seen else None

    def mark_admissions_seen(self, identities):
        """The person saw these chats in My sessions. Only what they were shown is marked."""
        with self._db:
            self._db.executemany(
                "UPDATE session_admissions SET seen = 1 "
                "WHERE harness_instance_id = ? AND session_key = ? AND seen = 0",
                list(identities),
            )

    def admissions(self):
        """The identities of the chats that joined by themselves."""
        return {
            (install, key)
            for install, key in self._db.execute(
                "SELECT harness_instance_id, session_key FROM session_admissions"
            )
        }

    def set_session_harness(self, harness_instance_id, session_key, harness):
        with self._db:
            self._db.execute(
                "UPDATE sessions SET harness = ? "
                "WHERE harness_instance_id = ? AND session_key = ? AND harness IS NULL",
                (harness, harness_instance_id, session_key),
            )

    def remember_worker_history(self, pairs: set[tuple[str, str]]) -> None:
        """Only a unique installation for an exact launch pair establishes worker use."""
        if not pairs:
            return
        matches: dict[tuple[str, str], set[str]] = {pair: set() for pair in pairs}
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            for install, session, member in self._db.execute("""
                SELECT harness_instance_id, session_key, member_id FROM session_member_bindings
                UNION ALL
                SELECT harness_instance_id, session_key, member_id FROM retired_sessions
            """):
                if (session, member) in matches:
                    matches[session, member].add(install)

            # v0.5.3 can leave only the original credential and its confirmed
            # member. Resolve those locally, including on earlier Server profiles.
            launched = {session for session, _ in pairs}
            for install, session, token in self._db.execute(
                "SELECT harness_instance_id, session_key, member_token FROM sessions"
            ):
                if session not in launched:
                    continue
                addresses = self._db.execute(
                    "SELECT server_url FROM credential_servers WHERE credential = ? AND server_url != ?",
                    (_credential_id(token), UNKNOWN_SERVER),
                )
                for (address,) in addresses:
                    if not address:
                        continue
                    member_row = self.binding_member(_credential_scope(address, install, session, token))
                    if member_row and (session, member_row[0]) in matches:
                        matches[session, member_row[0]].add(install)
            self._db.executemany(
                "INSERT OR IGNORE INTO worker_installations VALUES (?)",
                [tuple(found) for found in matches.values() if len(found) == 1],
            )

    def check_worker_history(self) -> None:
        self._db.execute("SELECT harness_instance_id FROM worker_installations LIMIT 1").fetchone()

    def reserve_worker_installation(self, install: str) -> None:
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO worker_installations VALUES (?)", (install,))

    def worker_installation(self, install: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM worker_installations WHERE harness_instance_id = ?", (install,)
        ).fetchone() is not None

    def session_proof(self, install: str, session: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM session_proofs WHERE harness_instance_id = ? AND session_key = ?",
            (install, session),
        ).fetchone() is not None

    def decide_session(self, harness_instance_id, session_key, state, *, server_url=None, owner_decision=False):
        with self._db:
            pending = self._db.execute(
                "SELECT member_token FROM sessions WHERE harness_instance_id = ? "
                "AND session_key = ? AND state = 'pending'",
                (harness_instance_id, session_key),
            ).fetchone()
            if pending is not None and state == "approved" and server_url is not None:
                # Never used before its approval, so it belongs to this address alone.
                self._db.execute(
                    "DELETE FROM credential_servers WHERE credential = ?",
                    (_credential_id(pending[0]),),
                )
                self._assign_credential(pending[0], server_url)
            # Rejecting an approved session owes the Server a release of its member
            # binding, and an approval cancels that, in the same transaction as the
            # decision (mcp-client-v1.md#session-attachment). A session that was
            # never approved never reached the Server and owes nothing.
            result = self._db.execute(
                "UPDATE sessions SET server_release = CASE "
                "WHEN ?1 != 'rejected' THEN NULL "
                "WHEN state = 'approved' THEN 'pending' "
                "ELSE server_release END, state = ?1 "
                "WHERE harness_instance_id = ?2 AND session_key = ?3",
                (state, harness_instance_id, session_key),
            )
            if result.rowcount and owner_decision and state == "approved":
                if self.worker_installation(harness_instance_id):
                    raise sqlite3.IntegrityError("Installation reserved for workers")
                self._db.execute(
                    "INSERT INTO session_proofs VALUES (?, ?)", (harness_instance_id, session_key)
                )
        return result.rowcount == 1

    def sessions_owing_release(self):
        """Rejected sessions whose member binding the Server may still hold."""
        cursor = self._db.execute(
            "SELECT harness_instance_id, session_key, member_token, state, harness "
            "FROM sessions WHERE state = 'rejected' AND server_release = 'pending' "
            "ORDER BY harness_instance_id, session_key"
        )
        with closing(cursor):
            fields = ("harness_instance_id", "session_key", "member_token", "state", "harness")
            return [dict(zip(fields, row, strict=True)) for row in cursor]

    def resolve_upgraded_releases(self, may_hold_binding):
        """Once after the upgrade: which sessions an older Client rejected owe a release."""
        cursor = self._db.execute(
            "SELECT harness_instance_id, session_key, member_token, state, harness "
            "FROM sessions WHERE server_release = 'upgrade'"
        )
        with closing(cursor):
            fields = ("harness_instance_id", "session_key", "member_token", "state", "harness")
            rows = [dict(zip(fields, row, strict=True)) for row in cursor]
        with self._db:
            for row in rows:
                self._db.execute(
                    "UPDATE sessions SET server_release = ? WHERE harness_instance_id = ? "
                    "AND session_key = ? AND server_release = 'upgrade'",
                    (
                        "pending" if may_hold_binding(row) else None,
                        row["harness_instance_id"],
                        row["session_key"],
                    ),
                )

    def settle_session_release(self, server_url, identity, token, released=None, *, owed=False):
        """Record a release, and clear the owed flag unless ``owed``, for a session
        whose rejection still owes it. Any other session is left untouched.

        ``released`` is ``(member_id, scope, binding_epoch, credential)`` from the
        Server's receipt. It is stored as the session's unbound binding in the same
        transaction, so a later approval cannot resume the released member. An
        unresolved bind is dropped only when its own credential was the one released.
        """
        with self._db:
            condition = (
                "WHERE harness_instance_id = ? AND session_key = ? "
                "AND state = 'rejected' AND server_release = 'pending'"
            )
            if owed:
                settled = self._db.execute(
                    f"SELECT 1 FROM sessions {condition}", identity
                ).fetchone() is not None
            else:
                settled = self._db.execute(
                    f"UPDATE sessions SET server_release = NULL {condition}", identity
                ).rowcount == 1
            if settled and released is not None:
                member_id, scope, binding_epoch, credential = released
                self._db.execute(
                    """
                    INSERT OR REPLACE INTO session_member_bindings (
                        server_url, harness_instance_id, session_key, member_id,
                        member_token, scope, binding_epoch, wake_connected, state, displaced_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'unbound', NULL)
                    """,
                    (server_url, *identity, member_id, token, scope, int(binding_epoch)),
                )
                self._db.execute(
                    "DELETE FROM pending_member_binds WHERE server_url = ? AND "
                    "harness_instance_id = ? AND session_key = ? AND member_token = ?",
                    (server_url, *identity, credential),
                )
        return settled

    def sessions(self):
        cursor = self._db.execute(
            "SELECT harness_instance_id, session_key, member_token, state, harness "
            "FROM sessions ORDER BY harness_instance_id, session_key"
        )
        with closing(cursor):
            fields = ("harness_instance_id", "session_key", "member_token", "state", "harness")
            return [dict(zip(fields, row, strict=True)) for row in cursor]

    def codex_owner_release(self, owner: str, enabled: bool | None = None) -> bool:
        if enabled is not None:
            with self._db:
                self._db.execute(
                    "INSERT INTO codex_release_settings VALUES (?, ?) "
                    "ON CONFLICT(owner) DO UPDATE SET enabled = excluded.enabled",
                    (owner, enabled),
                )
        row = self._db.execute(
            "SELECT enabled FROM codex_release_settings WHERE owner = ?", (owner,)
        ).fetchone()
        return bool(row and row[0])

    def begin_owner_release(self, owner, slot, now):
        with self._db:
            return self._db.execute(
                """INSERT INTO codex_owner_releases
                   (created, owner, binding_scope, binding_epoch, attempt, revision, event_ids, outcome)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'incomplete')""",
                (now, owner, slot.scope, slot.epoch, slot.attempt, slot.batch_revision,
                 json.dumps(slot.possible_mentions())),
            ).lastrowid

    def commit_owner_release(self, key, slot, record):
        """Commit audit and retryable cleanup together. No Server call in this transaction."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self.dispatch_slot(key) != slot or not slot.possible_mentions() or not all(
                self.mention_handled(slot.scope, event) for event in slot.possible_mentions()
            ):
                return False
            if not self._db.execute(
                "UPDATE codex_owner_releases SET outcome = 'released' WHERE id = ? AND outcome = 'incomplete'",
                (record,),
            ).rowcount:
                return False
            self._db.execute(
                "UPDATE codex_dispatch_slots SET phase = 'submitted' WHERE thread_id = ?", (key,)
            )
            return True

    def console_wake_enabled(self) -> bool:
        row = self._db.execute(
            "SELECT enabled FROM console_wake_settings WHERE id = 1"
        ).fetchone()
        return row is None or bool(row[0])

    def set_console_wake_enabled(self, enabled: bool) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO console_wake_settings (id, enabled) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled",
                (enabled,),
            )

    def dm_wake_senders(self, scope: str) -> list[str]:
        row = self._db.execute(
            "SELECT senders FROM dm_wake_permissions WHERE binding_scope = ?",
            (scope,),
        ).fetchone()
        return json.loads(row[0]) if row is not None else []

    def set_dm_wake_senders(self, scope: str, senders: list[str]) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO dm_wake_permissions (binding_scope, senders) VALUES (?, ?) "
                "ON CONFLICT (binding_scope) DO UPDATE SET senders = excluded.senders",
                (scope, json.dumps(senders)),
            )

    def set_wake(self, harness_instance_id, session_key, rooms, senders, *, server_url=None, member_id=None):
        values = (json.dumps(sorted(rooms)), json.dumps(sorted(senders)))
        with self._db:
            if member_id is None or server_url is None:
                self._db.execute(
                    "INSERT OR REPLACE INTO wake_permissions VALUES (?, ?, ?, ?)",
                    (harness_instance_id, session_key, *values),
                )
            else:
                self._db.execute(
                    "INSERT OR REPLACE INTO member_wake_permissions VALUES (?, ?, ?, ?)",
                    (server_url, member_id.lower(), *values),
                )
                self._db.execute(
                    "DELETE FROM wake_permissions WHERE harness_instance_id = ? AND session_key = ?",
                    (harness_instance_id, session_key),
                )

    def wake(self, harness_instance_id, session_key, *, server_url=None, member_id=None):
        if member_id is not None and server_url is not None:
            row = self._db.execute(
                "SELECT rooms, senders FROM member_wake_permissions WHERE server_url = ? AND member_id = ?",
                (server_url, member_id.lower()),
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT rooms, senders FROM wake_permissions WHERE harness_instance_id = ? AND session_key = ?",
                (harness_instance_id, session_key),
            ).fetchone()
        return row and {"rooms": json.loads(row[0]), "senders": json.loads(row[1])}

    def mark_owner_wake_change(self, server_url, member_id, scope) -> None:
        """Remember the newest Server event stored for ``scope`` when the owner set wake.

        Server event IDs share one sequence, so a grant notice at or below this mark
        predates the owner's choice and must not undo it (review F6 on #339).
        """
        tables = ("notices", "dm_notices", "room_control_notices", "room_departure_notices",
                  "room_arrival_notices")
        newest = max(
            self._db.execute(
                f"SELECT COALESCE(MAX(event_id), 0) FROM {table} WHERE binding_scope = ?", (scope,)
            ).fetchone()[0]
            for table in tables
        )
        with self._db:
            self._db.execute(
                "INSERT INTO member_wake_owner_marks VALUES (?, ?, ?) "
                "ON CONFLICT (server_url, member_id) DO UPDATE SET "
                "through_event_id = MAX(through_event_id, excluded.through_event_id)",
                (server_url, member_id.lower(), newest),
            )
            # The mark now refuses these events anyway, so their dedup rows can go.
            self._db.execute(
                "DELETE FROM member_wake_grant_events WHERE server_url = ? AND member_id = ? "
                "AND event_id <= (SELECT through_event_id FROM member_wake_owner_marks "
                "WHERE server_url = ? AND member_id = ?)",
                (server_url, member_id.lower(), server_url, member_id.lower()),
            )

    def grant_room_wake(self, server_url, member_id, room_id, event_id) -> bool:
        """Add one event's room to the member's owner record, at most once per event.

        With no record the default decides, so nothing is written. A notice the owner's
        last change already postdates grants nothing
        (mcp-client-v1.md#automatic-room-wake-grants). Returns whether the record changed.
        """
        member_id = member_id.lower()
        with self._db:
            fresh = self._db.execute(
                "INSERT OR IGNORE INTO member_wake_grant_events VALUES (?, ?, ?)",
                (server_url, member_id, event_id),
            )
            if fresh.rowcount != 1:
                return False
            # A redelivery follows a failed ack within minutes, so the newest rows suffice.
            self._db.execute(
                "DELETE FROM member_wake_grant_events WHERE server_url = ? AND member_id = ? "
                "AND event_id < (SELECT MIN(event_id) FROM (SELECT event_id FROM "
                "member_wake_grant_events WHERE server_url = ? AND member_id = ? "
                "ORDER BY event_id DESC LIMIT ?))",
                (server_url, member_id, server_url, member_id, _GRANT_EVENTS_KEPT),
            )
            mark = self._db.execute(
                "SELECT through_event_id FROM member_wake_owner_marks WHERE server_url = ? AND member_id = ?",
                (server_url, member_id),
            ).fetchone()
            if mark is not None and event_id <= mark[0]:
                return False
            row = self._db.execute(
                "SELECT rooms, senders FROM member_wake_permissions WHERE server_url = ? AND member_id = ?",
                (server_url, member_id),
            ).fetchone()
            if row is None:
                return False
            rooms, senders = json.loads(row[0]), row[1]
            if room_id in rooms:
                return False
            self._db.execute(
                "INSERT OR REPLACE INTO member_wake_permissions VALUES (?, ?, ?, ?)",
                (server_url, member_id, json.dumps(sorted([*rooms, room_id])), senders),
            )
            return True

    def sync_member_wake_permission(self, server_url, member_id, harness_instance_id, session_key):
        """Migrate a legacy or first-enrollment grant exactly once."""
        with self._db:
            grant = self._db.execute(
                "SELECT rooms, senders FROM wake_permissions WHERE harness_instance_id = ? AND session_key = ?",
                (harness_instance_id, session_key),
            ).fetchone()
            if grant is not None:
                self._db.execute(
                    "INSERT OR IGNORE INTO member_wake_permissions VALUES (?, ?, ?, ?)",
                    (server_url, member_id.lower(), *grant),
                )
                self._db.execute(
                    "DELETE FROM wake_permissions WHERE harness_instance_id = ? AND session_key = ?",
                    (harness_instance_id, session_key),
                )

    def set_session_lease(self, harness_instance_id, session_key, kind, address):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO session_leases VALUES (?, ?, ?, ?)",
                (harness_instance_id, session_key, kind, address),
            )

    def delete_session_lease(self, harness_instance_id, session_key):
        self.delete_session_leases([(harness_instance_id, session_key)])

    def delete_session_leases(self, identities):
        with self._db:
            self._db.executemany(
                "DELETE FROM session_leases WHERE harness_instance_id = ? AND session_key = ?",
                identities,
            )

    def session_leases(self):
        return {
            (row[0], row[1]): (row[2], row[3])
            for row in self._db.execute(
                "SELECT harness_instance_id, session_key, kind, address FROM session_leases"
            )
        }

    def abandon_unsettled(self, scope):
        """An attempt that never settled has an unknown result: do not repeat it."""
        with self._db:
            for table in ("notices", "dm_notices"):
                self._db.execute(
                    f"UPDATE {table} SET state = 'failed' "
                    "WHERE binding_scope = ? AND state = 'pending' AND attempts > 0",
                    (scope,),
                )

    def next_pending(self, scope, *, epoch=None):
        row = self._db.execute(
            """
            SELECT event_id, room_id, message_id, sender_member_id, preview, NULL AS dm_id
            FROM notices
            WHERE binding_scope = :scope AND state = 'pending' AND attempts = 0
            UNION ALL
            SELECT event_id, NULL, message_id, sender_member_id, '', dm_id
            FROM dm_notices
            WHERE binding_scope = :scope AND state = 'pending' AND attempts = 0
                AND (:epoch IS NULL OR delivery_epoch = :epoch)
            ORDER BY event_id LIMIT 1
            """,
            {"scope": scope, "epoch": epoch},
        ).fetchone()
        if row is None:
            return None
        if row[5] is None:
            return dict(zip((*_FIELDS, "preview"), row[:5], strict=True))
        return {
            "event_id": row[0], "kind": "dm", "dm_id": row[5],
            "message_id": row[2], "sender_member_id": row[3],
        }

    def begin_attempt(self, scope, event_id, *, kind=None):
        table = _delivery_table(kind)
        with self._db:
            self._db.execute(
                f"UPDATE {table} SET attempts = attempts + 1 "
                "WHERE binding_scope = ? AND event_id = ?",
                (scope, event_id),
            )

    def settle(self, scope, event_id, shown, *, kind=None):
        table = _delivery_table(kind)
        with self._db:
            self._db.execute(
                f"UPDATE {table} SET state = ? "
                "WHERE binding_scope = ? AND event_id = ? AND state = 'pending'",
                (SHOWN if shown else FAILED, scope, event_id),
            )

    def remember_room(self, scope, room_id, name):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO room_names VALUES (?, ?, ?)",
                (scope, room_id, name),
            )

    def remember_hidden_rooms(self, scope, room_ids):
        """An answer said that these are hidden. Also a repeated one counts as newer."""
        room_ids = {room_id.lower() for room_id in room_ids}
        self._hidden_marks += 1
        self._marked_hidden.update({(scope, room_id): self._hidden_marks for room_id in room_ids})
        if new := room_ids - self.hidden_rooms(scope):
            self._remember_kind(scope, new, 1)

    def hidden_marks(self) -> int:
        """The number of the latest answer about hidden rooms, for ``unmark_hidden_rooms``."""
        return self._hidden_marks

    def unmark_hidden_rooms(self, scope, room_ids, before: int):
        """An answer named these without saying that they are hidden (room-visibility.md#callers).

        A room that was marked after ``before`` keeps its mark: the answer may be the older one.
        """
        opened = [
            (scope, room_id) for room_id in room_ids & self.hidden_rooms(scope)
            if self._marked_hidden.get((scope, room_id), 0) <= before
        ]
        if opened:
            with self._db:
                self._db.executemany(
                    "UPDATE room_kinds SET hidden = 0 WHERE binding_scope = ? AND room_id = ?", opened
                )

    def remember_looked_up_rooms(self, scope, room_ids):
        """No answer said that these are hidden. A later one still can."""
        self._remember_kind(scope, room_ids, 0)

    def _remember_kind(self, scope, room_ids, hidden):
        if room_ids:
            with self._db:
                self._db.executemany(
                    "INSERT INTO room_kinds VALUES (?, ?, ?) ON CONFLICT DO UPDATE"
                    # Only ``unmark_hidden_rooms`` takes a mark back.
                    " SET hidden = 1 WHERE excluded.hidden > hidden",
                    [(scope, room_id.lower(), hidden) for room_id in room_ids],
                )

    def hidden_rooms(self, scope) -> set[str]:
        return {room_id for (room_id,) in self._db.execute(
            "SELECT room_id FROM room_kinds WHERE binding_scope = ? AND hidden = 1", (scope,)
        )}

    def remembers_hidden_room(self, room_id) -> bool:
        return self._db.execute(
            "SELECT 1 FROM room_kinds WHERE room_id = ? AND hidden = 1", (room_id.lower(),)
        ).fetchone() is not None

    def ended_hidden_rooms(self, live_scopes, owner_id) -> dict[str, list[tuple[str, str]]]:
        """The hidden rooms whose session has ended, for one account.

        Each room comes with the scopes that remember it and their members. Without an
        account, the rooms of every member whose account was never confirmed.
        """
        rooms: dict[str, list[tuple[str, str]]] = {}
        for room_id, scope, member_id, owner in self._db.execute(
            "SELECT room_id, binding_scope, member_id, owner_id FROM room_kinds"
            " LEFT JOIN binding_members USING (binding_scope) WHERE hidden = 1"
        ):
            if scope not in live_scopes and owner == owner_id:
                rooms.setdefault(room_id, []).append((scope, member_id))
        return rooms

    def hidden_room_owners(self) -> set[str | None]:
        """The accounts of the members that remember a hidden room."""
        return {owner for (owner,) in self._db.execute(
            "SELECT DISTINCT owner_id FROM room_kinds"
            " LEFT JOIN binding_members USING (binding_scope) WHERE hidden = 1"
        )}

    def unplaced_rooms(self, scope) -> set[str]:
        """Rooms something is stored about that were not looked up yet.

        An older Client did not keep which are hidden, and an event can arrive before any answer.
        """
        return {room_id for (room_id,) in self._db.execute(
            f"SELECT room_id FROM ({_ROOMS_STORED}) WHERE room_id IS NOT NULL AND room_id NOT IN"
            " (SELECT room_id FROM room_kinds WHERE binding_scope = :scope)", {"scope": scope}
        )}

    def forget_idle_room_kind(self, scope, room_id):
        """Drop the mark of an ended session's room, unless something stored still needs it.

        What is stored about a hidden room can only be deleted later while it is marked.
        """
        with self._db:
            self._db.execute(
                "DELETE FROM room_kinds WHERE binding_scope = :scope AND room_id = :room"
                f" AND room_id NOT IN (SELECT room_id FROM ({_ROOMS_STORED}) WHERE room_id IS NOT NULL)"
                " AND NOT EXISTS (SELECT 1 FROM local_notices WHERE binding_scope = :scope"
                " AND instr(lower(payload), :room) > 0)",
                {"scope": scope, "room": room_id},
            )

    def forget_room_kind(self, scope, room_id):
        with self._db:
            self._db.execute(
                "DELETE FROM room_kinds WHERE binding_scope = ? AND room_id = ?", (scope, room_id.lower())
            )

    def forget_room(self, scope, room_id, *, server_url, member_id, identity) -> bool:
        """Delete what is stored about a hidden room its member's account no longer sees.

        False while a wake for this member is in progress: its record names notices that
        must exist until it ends. The departure notice stays; it holds only the room ID. So
        does the mark that the room is hidden: ``forget_room_kind`` ends the work.
        """
        room_id = room_id.lower()
        with self._db:
            if self._db.execute(
                "SELECT 1 FROM codex_dispatch_slots WHERE binding_scope = ?", (scope,)
            ).fetchone():
                return False
            for table in ("notices", "room_control_notices", "room_arrival_notices"):
                events = self._db.execute(
                    f"DELETE FROM {table} WHERE binding_scope = ? AND lower(room_id) = ? RETURNING event_id",
                    (scope, room_id),
                ).fetchall()
                for listing in ("late_notices", "withheld_notices"):
                    self._db.executemany(
                        f"DELETE FROM {listing} WHERE binding_scope = ? AND event_id = ?",
                        [(scope, event_id) for (event_id,) in events],
                    )
            for event_id, payload in self._db.execute(
                "SELECT event_id, payload FROM local_notices WHERE binding_scope = ? AND kind = ?",
                (scope, CATCH_UP),
            ).fetchall():
                notice = json.loads(payload)
                kept_notice = without_room(notice, room_id)
                if kept_notice is None:
                    self._db.execute(
                        "DELETE FROM local_notices WHERE binding_scope = ? AND event_id = ?", (scope, event_id)
                    )
                elif kept_notice["rooms"] != notice["rooms"]:
                    self._db.execute(
                        "UPDATE local_notices SET payload = ? WHERE binding_scope = ? AND event_id = ?",
                        (json.dumps(kept_notice), scope, event_id),
                    )
            self._db.execute(
                "DELETE FROM room_names WHERE binding_scope = ? AND lower(room_id) = ?", (scope, room_id)
            )
            # An empty list of rooms allows none, so this never widens a permission.
            for table, keys, values in (
                ("member_wake_permissions", "server_url = ? AND member_id = ?",
                 (server_url, (member_id or "").lower())),
                ("wake_permissions", "harness_instance_id = ? AND session_key = ?", identity),
            ):
                row = self._db.execute(f"SELECT rooms FROM {table} WHERE {keys}", values).fetchone()
                if row is not None:
                    kept = [room for room in json.loads(row[0]) if room.lower() != room_id]
                    self._db.execute(
                        f"UPDATE {table} SET rooms = ? WHERE {keys}", (json.dumps(kept), *values)
                    )
        return True

    def room_name(self, scope, room_id):
        row = self._db.execute(
            "SELECT name FROM room_names WHERE binding_scope = ? AND room_id = ?",
            (scope, room_id),
        ).fetchone()
        return row and row[0]

    def remember_members(self, scope, members):
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO member_roles VALUES (?, ?, ?)",
                [
                    (scope, member["member_id"], member["role_description"])
                    for member in members
                ],
            )

    def member_role(self, scope, member_id):
        row = self._db.execute(
            "SELECT role_description FROM member_roles "
            "WHERE binding_scope = ? AND member_id = ?",
            (scope, member_id),
        ).fetchone()
        return row and row[0]
