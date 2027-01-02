"""Transactional owner of TeamUp collaboration state."""

import json
import logging
import os
import re
import sqlite3
import sys
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import (
    AbstractContextManager,
    closing,
    contextmanager,
    nullcontext,
    suppress,
)
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from hmac import compare_digest
from hmac import digest as hmac_digest
from itertools import batched, pairwise
from pathlib import Path
from secrets import token_bytes
from threading import BoundedSemaphore, Condition, Lock
from time import monotonic, sleep, time
from typing import NoReturn, Protocol
from uuid import UUID

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError

from . import liveness as _liveness
from ._command_journal import CommandJournal, JournalEntry, JournalError
from ._ledger_head import (
    HeadCheck,
    LedgerHead,
    RecordedLedger,
    WitnessError,
    applied_all_that_is_missing,
    read_witness,
    witness_heads,
    witness_path,
    write_witness,
)
from ._room_changes import (
    begin_room_change_group,
    cursor_key,
    decode_cursor,
    encode_cursor,
    end_room_change_group,
    initialize_room_changes,
    random_id,
    room_change_head,
    room_change_page,
    rotate_generation,
)
from ._room_changes import (
    membership_revision as _membership_revision,
)
from ._room_changes import (
    server_generation as _server_generation,
)
from ._wal_header import wal_header_problem
from .liveness import Liveness, LivenessError, LivenessHost, LivenessPolicy
from .ops_metrics import ObservationSource, SourceSnapshot
from .reconciliation_ledger import (
    LedgerEntry,
    ReconciliationLedger,
    ReconciliationLedgerError,
    UnterminatedLine,
    describe_head,
    finish_unterminated_line,
    load_and_verify_ledger,
    remove_unterminated_line,
    require_whole,
    survey_ledger,
)

_LOGGER = logging.getLogger(__name__)
_SQLITE_MAX_ID = (1 << 63) - 1
_EXPIRE_BATCH = 500
_SYNC_WINDOW = 100
ROOM_COMMAND_KINDS = (
    "create_room",
    "join_room",
    "leave_room",
    "remove_member",
    "publish_board",
    "acknowledge_board",
    "send_message",
    "create_task",
    "join_task",
    "record_task_progress",
    "finish_task",
    "handoff_leadership",
    "confirm_room_leadership",
    "invite",
    "accept_invitation",
    "revoke_invitation",
)
_BOARD_COMMANDS = {
    "send_message", "create_task", "join_task", "record_task_progress", "finish_task"
}
_LEADER_COMMANDS = {"remove_member", "publish_board"}
_INVITER_COMMANDS = {"invite", "revoke_invitation"}
_JOIN_COMMANDS = {"join_room", "accept_invitation"}
_COMMAND_RECEIPT_FIELDS = {
    **{
        kind: {
            "room_id", "membership_id", "member_id", "version", "message_id",
            "task_id", "departure_event_id",
        }
        for kind in (
            "create_room", "join_room", "leave_room", "remove_member",
            "publish_board", "acknowledge_board", "send_message", "create_task",
            "join_task", "record_task_progress", "finish_task",
        )
    },
    "accept_invitation": {"room_id", "membership_id"},
    "handoff_leadership": {
        "room_id", "leader_member_id", "leadership_epoch", "pending", "left"
    },
    "confirm_room_leadership": {"room_id"},
    "invite": {
        "room_id", "invitation_id", "message_id", "dm_id", "expires_at", "status"
    },
    "revoke_invitation": {
        "room_id", "invitation_id", "invitee_member_id", "issuer_member_id",
        "status", "created_at", "expires_at",
    },
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PRIVATE_GRACE_MICROS = 24 * 3600 * 1_000_000
_PRIVATE_PRODUCTION_RETENTION_MICROS = 24 * 3600 * 1_000_000
_RETENTION_APPROVAL_TTL_MICROS = 15 * 60 * 1_000_000
_DEFAULT_ORDINARY_BACKUP_SUMMARY = (
    "Production copy stays live while active and for 24 hours after closure. "
    "Any disaster-recovery backup follows this deployment's ordinary backup schedule; "
    "if backups are disabled, no extra copy is created."
)
_DEFAULT_ARCHIVE_POLICY_SUMMARY = (
    "On closure, export the room's settings, Board, messages, tasks, and closing roster attribution "
    "(excluding credentials, raw invitation tokens, unrelated conversations, and account records) "
    "to the deployment-owned archive destination. Authorized archive operators can retrieve or delete it."
)
_DM_DUE_MESSAGES = """
    SELECT message_id, dm_id FROM messages
    WHERE dm_id IS NOT NULL AND created_at IS NOT NULL
        AND teamup_expiry_micros(created_at) <= ?
"""
_ROOM_DUE_MESSAGES = """
    SELECT message_id, room_id FROM messages
    WHERE room_id IS NOT NULL AND created_at IS NOT NULL
        AND teamup_expiry_micros(created_at) <= ?
        AND EXISTS (
            SELECT 1 FROM rooms AS r WHERE r.room_id = messages.room_id AND r.archived_at IS NULL
        )
"""
_DEFAULT_RULES = "Share only information authorized for this room."
_DEFAULT_PROTOCOL = (
    "Coordinate work in the room and direct mentions to the intended teammate."
)
_CREDENTIAL = re.compile(r"[A-Za-z0-9_-]{43}")
_ASSIGNMENT_MESSAGE_KEY = re.compile(
    r"task-assignment-([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})"
    r"(?:-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})?"
)
_WAKE_REPLY_KEY = re.compile(r"wake-([1-9][0-9]*)")
_BINDING_COOLDOWN_MICROS = 60_000_000
_USERNAME = re.compile(r"[a-z][a-z0-9_-]{2,63}")
_SESSION_SECONDS = 8 * 3600
_SESSION_RENEWAL_WINDOW_SECONDS = 3600
_DM_EXPIRY_BATCH = 500
_LOGIN_WINDOW_SECONDS = 60
_LOGIN_CHECKS_PER_WINDOW = 60
_LOGIN_FAILURES_PER_USERNAME = 5
_SESSION_PURPOSES = ("enrollment", "console")
_MAINTENANCE_SCOPES = ("maintenance_read", "logs_read")
# How each grant that a ledger entry can name ends (#821).
_GRANT_ENDS = {
    "console_read": "DELETE FROM operator_grants WHERE owner_id = :owner AND scope = 'console_read'",
    "transcript_read":
        "DELETE FROM operator_grants WHERE owner_id = :owner AND scope = 'transcript_read' AND room_id = :room",
    "account_admin": "DELETE FROM account_admin_grants WHERE owner_id = :owner",
    "server_deploy": "DELETE FROM server_deploy_grants WHERE owner_id = :owner",
    "maintenance_read":
        "DELETE FROM operator_maintenance_grants WHERE owner_id = :owner AND scope = 'maintenance_read'",
    "logs_read": "DELETE FROM operator_maintenance_grants WHERE owner_id = :owner AND scope = 'logs_read'",
}
# Ledger kinds that are written only with the Server option --record-access-decisions (#821).
_ACCESS_DECISION_KINDS = frozenset({"account_access_ended", "member_access_ended", "room_made_private"})
_LOG_COMPONENTS = ("host", "gateway", "collaboration")
_LOG_WINDOW_MICROS = 3_600_000_000
_LOG_RESULT_LIMIT = 500
# Checkpoints don't block writers, and 0.2 s is ordinary on Windows (#661).
_SLOW_CHECKPOINT_MS = 1000
_SLOW_WRITE_TURN_SECONDS = 10.0  # Fixed by docs/modules/server-health.md.
# A maintenance backlog postpones checkpoints by at most this long.
_CHECKPOINT_BACKLOG_SECONDS = 60
_OBSERVATION_FIELDS = (
    "db_size_bytes",
    "schema_version",
    "sqlite_busy_errors_total",
    "transactions_total",
    "transaction_duration_seconds_total",
    "members_stored",
    "team_rooms_stored",
    "messages_stored",
    "pending_inbox_events",
    "oldest_pending_age_seconds",
    "login_failures_total",
    "rate_limited_total",
    "authorization_denials_total",
)
_PASSWORD_HASHER = PasswordHasher(
    time_cost=2, memory_cost=19 * 1024, parallelism=1, type=Type.ID
)
_MEMBER = "member_id, owner_id, role_description"
_MEMBER_BINDING_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS member_bindings (
        member_id TEXT PRIMARY KEY REFERENCES members(member_id),
        bound INTEGER NOT NULL DEFAULT 1 CHECK (bound IN (0, 1)),
        binding_pinned INTEGER CHECK (binding_pinned IN (0, 1)),
        binding_epoch INTEGER NOT NULL DEFAULT 1 CHECK (binding_epoch >= 1),
        wake_connected INTEGER NOT NULL DEFAULT 1 CHECK (wake_connected IN (0, 1)),
        cooldown_until_us INTEGER,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS displaced_member_tokens (
        token_digest BLOB PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        binding_epoch INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('released', 'displaced')),
        previous_harness TEXT NOT NULL,
        previous_session_key TEXT NOT NULL,
        displaced_by_harness TEXT,
        displaced_by_session_key TEXT,
        at TEXT NOT NULL,
        cooldown_until_us INTEGER
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS displaced_member_tokens_member
    ON displaced_member_tokens (member_id)
    """,
)
_PRESERVE_FORMER_BATCH_AMBIGUITY = """
    wake_proof = CASE WHEN wake_attempt_epoch > 0 AND wake_attempt_epoch < ? AND wake_proof = '[]'
        THEN NULL ELSE wake_proof END,
    former_batch_ambiguous = CASE
        WHEN wake_attempt_epoch > 0 AND wake_attempt_epoch < ? AND wake_attempt_number IS NULL THEN 1
        ELSE former_batch_ambiguous
    END
"""
_MEMBER_PROFILE = """
    m.member_id, m.role_description, m.description, a.username AS owner_username
"""
_PROFILE_TABLES = "members AS m LEFT JOIN accounts AS a ON a.owner_id = m.owner_id"
_MESSAGE = """
    m.message_id, m.room_id, m.sender_member_id, m.client_message_id, m.text, m.mention_member_id, m.created_at,
    (SELECT system FROM room_system_lines WHERE message_id = m.message_id) AS system_line
"""
# The first target remains in messages for compatibility with existing rows.
# An indexed, bounded lookup projects the remaining targets in request order.
_SYSTEM_LINE = "(SELECT system FROM room_system_lines WHERE message_id = m.message_id) AS system_line"
_ADDITIONAL_MENTIONS = """
    (SELECT json_group_array(member_id) FROM (
        SELECT member_id FROM room_message_additional_mentions
        WHERE message_id = m.message_id ORDER BY position
    )) AS additional_mentions
"""
_DM_MESSAGE = """
    m.message_id, m.dm_id, m.sender_member_id, m.client_message_id, m.text, m.created_at
"""
_SNIPPET = 200
_SNIPPET_LEAD = 80
_INBOX = """
    FROM inbox_events AS e
    JOIN messages AS m ON m.message_id = e.message_id
    JOIN rooms AS r ON r.room_id = m.room_id
    JOIN room_members AS rm ON rm.room_id = r.room_id AND rm.member_id = e.member_id
    WHERE e.member_id = ? AND e.event_id > ? AND e.acknowledged = 0
        AND rm.acked_board_version = r.version AND r.archived_at IS NULL
"""
_TASK = """
    t.task_id, t.task_number, t.room_id, t.creator_member_id, t.title,
    t.description, t.status, t.version, t.created_at, t.updated_at,
    t.started_at, t.last_progress_at, t.finished_at, a.closing_criteria, a.eta,
    (SELECT o.outcome FROM task_outcomes AS o WHERE o.task_id = t.task_id) AS outcome,
    (SELECT o.reason FROM task_outcomes AS o WHERE o.task_id = t.task_id) AS outcome_reason,
    CASE WHEN t.status = 'finished' THEN (
        SELECT e.actor_member_id FROM task_events AS e
        WHERE e.task_id = t.task_id AND e.kind = 'finished'
        ORDER BY e.event_id LIMIT 1
    ) END AS finished_by_member_id
"""
# How a finished task ended (room-tasks.md#task-outcomes). A finished task with no
# row has no recorded outcome; nothing ever writes one after the finish.
_TASK_OUTCOMES = ("completed", "stale", "superseded")
_TASK_CLOSE_OUTCOMES = ("stale", "superseded")
_TASK_OUTCOME_REASON_LIMIT = 500
_TASK_INACTIVE_FOR_LIMIT = 31_536_000
# The instant a task was last active (its latest progress, else its first join, else
# its creation) as fixed-width text. Stored timestamps omit a zero fraction, so pad
# it before comparing; otherwise "…00Z" would sort after "…00.5Z".
_TASK_ACTIVITY = "COALESCE(t.last_progress_at, t.started_at, t.created_at)"
_TASK_ACTIVITY_INSTANT = f"""
    CASE WHEN length({_TASK_ACTIVITY}) = 20
        THEN substr({_TASK_ACTIVITY}, 1, 19) || '.000000Z'
        ELSE {_TASK_ACTIVITY} END
"""
_VISIBLE_TASK = """
    (
        t.creator_member_id = ?
        OR NOT EXISTS (
            SELECT 1 FROM task_addressees AS a WHERE a.task_id = t.task_id
        )
        OR EXISTS (
            SELECT 1 FROM task_addressees AS a
            WHERE a.task_id = t.task_id AND a.member_id = ?
        )
    )
"""
_ROOM_IDLE_MICROS = 24 * 60 * 60 * 1_000_000
# Time without the Server (room-archive.md#time-without-the-server): how old the record gets
# before it is renewed, and how much of the time between two records counts at most.
_RUNNING_RECORD_MICROS = 15 * 1_000_000
_RUNNING_COUNTED_MICROS = 60 * 1_000_000
_ROOM_ARCHIVE_BATCH = 100
# Purge of expired private rooms (room-archive.md#purge-in-bounded-batches-824).
_PURGE_BATCH_ROWS = 1_000
_PURGE_FINAL_MEMBERS = 250
_PURGE_PASS_BATCHES = 100
_PURGE_PASS_SECONDS = 2.0
_PURGE_PAUSE_SECONDS = (0.01, 0.5)
# SQLite looks up these child columns for every deleted message or task.
_DELETE_INDEXES = (
    ("inbox_events_by_message", "inbox_events", "message_id"),
    ("room_activity_by_message", "room_activity", "message_id"),
    ("task_retries_by_task", "task_retries", "task_id"),
)
_DELETE_INDEX_RETRY_SECONDS = 600.0
_DELETE_INDEX_BUSY_RETRY_SECONDS = 60.0
# The dependents of a message and of a task, by the column that names their owner.
_MESSAGE_DEPENDENTS = tuple(
    (table, "message_id")
    for table in ("inbox_events", "room_message_additional_mentions", "room_system_lines")
)
_TASK_DEPENDENTS = (
    ("task_origins", "successor_task_id"),
    ("task_origins", "source_task_id"),
    *(
        (table, "task_id")
        for table in (
            "task_assignments", "task_outcomes", "task_reminders", "task_retries",
            "task_events", "task_participants", "task_addressees",
        )
    ),
)
# Emptied in batches once the messages and tasks are gone.
_PURGE_ROOM_TABLES = (
    "liveness_alert_marks", "liveness_alerts", "liveness_memberships",
    "room_shares", "room_share_fences", "room_share_owner_fences",
    "room_invitations", "room_invitation_requests", "room_pool_proposals",
    "room_trusted_pool",
    "room_departures", "retired_room_access", "operator_grants", "room_log",
    "room_membership_revisions",  # One row for everybody who ever joined.
    "room_visible_to_decisions", "access_decisions",
)
# Removed together with the tombstone: what decides who belongs to the room.
# The members go first: their triggers write to the sync tables.
_PURGE_FINAL_TABLES = (
    "room_members", "room_leadership", "room_visible_to", "room_visible_to_fences",
)
# The triggers fill these again for each of the last members and for the update of the room,
# so the last transaction empties them after both (#834).
_PURGE_SYNC_TABLES = ("room_changes", "room_change_heads", "room_membership_revisions")
# Primary keys of the purged tables that have no rowid.
_PURGE_KEYS = {
    "room_changes": "room_id, position, collection, entity_id",
    "room_change_heads": "room_id",
    "room_membership_revisions": "room_id, member_id",
    "room_visible_to_decisions": "digest",
    "access_decisions": "subject_id, access, room_id",
    "retired_room_access": "member_id, room_id",
    "liveness_memberships": "room_id, member_id",
    "liveness_alert_marks": "room_id, recipient_member_id",
}
_HEARTBEAT_MICROS = 45_000_000
_HANDOFF_WINDOW_MICROS = 120_000_000
_LEADERSHIP_BATCH = 100
# TeamUp assigns a deputy automatically when a room has more than this many active members.
_AUTO_DEPUTY_ABOVE = 5
# A new acting leader is recorded, and an unavailable emergency deputy replaced, after this long.
_ROLE_LOG_DEBOUNCE_MICROS = 60_000_000
_LEADER_DEAF_GRACE_SECONDS = 30 * 60
_LEADERSHIP_TERMS = re.compile(
    r"\b(?:lead|leader|coordinator|manager|supervisor|director|captain|chief)\b|负责人|组长|队长|主管|协调员",
    re.IGNORECASE,
)
_TRACER_TASK_BATCH = 100
_REMINDER_PAGE_SCAN = 1000
# The reserved TeamUp sender of system chat lines. Its member row exists only to
# satisfy message foreign keys: it is retired, has no account and an unusable
# credential digest, and never joins a room.
TEAMUP_MEMBER_ID = "00000000-0000-4000-8000-000000000000"
_TEAMUP_OWNER_ID = "teamup:system"
_ROOM_LOG_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS room_log (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        at TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_member_id TEXT REFERENCES members(member_id),
        subject_member_id TEXT REFERENCES members(member_id),
        detail TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS room_log_room ON room_log (room_id, log_id)",
    """
    CREATE TABLE IF NOT EXISTS room_system_lines (
        message_id INTEGER PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,
        system TEXT NOT NULL
    )
    """,
)
_ROOM_LOG_KEEP = 10_000
_ROOM_LOG_PRUNE_BATCH = 1_000
_AUTHORIZATION_BATCH = 500  # below every SQLite build's bound-variable limit
_ROOM_LOG_PRUNE_INTERVAL = timedelta(minutes=10)
_LEADERSHIP_LINE_REASONS = {
    "handoff_choose": "handoff from {previous}",
    "handoff_auto": "handoff from {previous}",
    "defer_timeout": "chosen by TeamUp after {previous}'s handoff deadline passed",
    "left": "{previous} left",
    "removed": "{previous} was removed",
    "retired": "{previous} was retired",
    "account_disabled": "{previous}'s account was disabled",
    "vacancy_filled": "the room had no leader",
    "leader_unreachable": "{previous} could not be woken for {grace} min",
    "trusted_recovery": "recovered by trusted account",
    "pool_changed": "trusted pool changed",
}
_POOL_PROPOSAL_TTL_MICROS = 5 * 60 * 1_000_000
_INVITATION_TTL_MICROS = 24 * 3600 * 1_000_000

_DM_EVENT_MESSAGE = (
    "message_id",
    "dm_id",
    "sender_member_id",
    "client_message_id",
    "text",
    "created_at",
)
_ROOM_EVENT_MESSAGE = (
    "message_id",
    "room_id",
    "sender_member_id",
    "client_message_id",
    "text",
    "mention_member_id",
    "created_at",
)

_DMS_TABLE = """
    CREATE TABLE dms (
        dm_id TEXT PRIMARY KEY,
        member_low TEXT NOT NULL REFERENCES members(member_id),
        member_high TEXT NOT NULL REFERENCES members(member_id),
        expired_through_message_id INTEGER,
        UNIQUE (member_low, member_high),
        CHECK (member_low < member_high)
    )
"""

_DM_V4_DMS_TABLE = """
    CREATE TABLE dms (
        dm_id TEXT PRIMARY KEY,
        member_low TEXT NOT NULL REFERENCES members(member_id),
        member_high TEXT NOT NULL REFERENCES members(member_id),
        UNIQUE (member_low, member_high),
        CHECK (member_low < member_high)
    )
"""

_MESSAGES_TABLE = """
    CREATE TABLE messages (
        message_id INTEGER PRIMARY KEY,
        room_id TEXT REFERENCES rooms(room_id),
        dm_id TEXT REFERENCES dms(dm_id),
        sender_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL,
        mention_member_id TEXT REFERENCES members(member_id),
        created_at TEXT,
        CHECK ((room_id IS NULL) <> (dm_id IS NULL))
    )
"""

_MESSAGE_INDEXES = (
    "CREATE INDEX room_history ON messages (room_id, message_id)",
    "CREATE INDEX dm_history ON messages (dm_id, message_id)",
    """
    CREATE UNIQUE INDEX room_message_retry ON messages (sender_member_id, client_message_id)
        WHERE room_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX dm_message_retry ON messages (dm_id, sender_member_id, client_message_id)
        WHERE dm_id IS NOT NULL
    """,
)

_INBOX_EVENTS_TABLE = """
    CREATE TABLE inbox_events (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER NOT NULL REFERENCES messages(message_id),
        kind TEXT NOT NULL CHECK (kind IN ('message', 'mention', 'dm')),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
        UNIQUE (member_id, message_id)
    )
"""

_PENDING_INBOX_INDEX = "CREATE INDEX pending_inbox ON inbox_events (member_id, event_id) WHERE acknowledged = 0"

_SCHEMA = (
    """
    CREATE TABLE members (
        member_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        harness_instance_id TEXT NOT NULL,
        session_key TEXT NOT NULL,
        role_description TEXT NOT NULL,
        token_digest BLOB NOT NULL UNIQUE,
        UNIQUE (owner_id, harness_instance_id, session_key)
    )
    """,
    """
    CREATE TABLE rooms (
        room_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        rules TEXT NOT NULL,
        protocol TEXT NOT NULL,
        history_policy TEXT NOT NULL DEFAULT 'since_joining'
            CHECK (history_policy IN ('retained', 'since_joining')),
        expired_through_message_id INTEGER
    )
    """,
    """
    CREATE TABLE room_members (
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_after INTEGER NOT NULL,
        read_board_version INTEGER,
        acked_board_version INTEGER,
        PRIMARY KEY (room_id, member_id)
    )
    """,
    _DMS_TABLE,
    _MESSAGES_TABLE,
    *_MESSAGE_INDEXES,
    _INBOX_EVENTS_TABLE,
    _PENDING_INBOX_INDEX,
    """
    CREATE TABLE id_counters (
        counter TEXT PRIMARY KEY CHECK (counter IN ('message_id', 'event_id')),
        last_id INTEGER NOT NULL CHECK (last_id >= 0)
    )
    """,
    "INSERT INTO id_counters (counter, last_id) VALUES ('message_id', 0), ('event_id', 0)",
)

_LIFECYCLE_SCHEMA = (
    "ALTER TABLE room_members ADD COLUMN membership_id TEXT NOT NULL DEFAULT ''",
    "UPDATE room_members SET membership_id = lower(hex(randomblob(16)))",
    """
    CREATE TABLE retired_room_access (
        member_id TEXT NOT NULL REFERENCES members(member_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        after_message_id INTEGER NOT NULL,
        through_message_id INTEGER NOT NULL,
        PRIMARY KEY (member_id, room_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE room_departures (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
    )
    """,
    """
    CREATE INDEX pending_departures ON room_departures (member_id, event_id)
    WHERE acknowledged = 0
    """,
)

_ACCOUNT_SCHEMA = (
    """
    CREATE TABLE accounts (
        owner_id TEXT NOT NULL PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_digest TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))
    )
    """,
    """
    CREATE TABLE account_sessions (
        token_digest BLOB NOT NULL PRIMARY KEY,
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        expires_at INTEGER NOT NULL,
        purpose TEXT NOT NULL DEFAULT 'enrollment'
            CHECK (purpose IN ('enrollment', 'console'))
    )
    """,
    "CREATE INDEX account_sessions_owner ON account_sessions (owner_id)",
)

_GRANT_SCHEMA = (
    """
    CREATE TABLE operator_grants (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        scope TEXT NOT NULL CHECK (scope IN ('console_read', 'transcript_read')),
        room_id TEXT REFERENCES rooms(room_id),
        CHECK (
            (scope = 'console_read' AND room_id IS NULL)
            OR (scope = 'transcript_read' AND room_id IS NOT NULL)
        )
    )
    """,
    """
    CREATE UNIQUE INDEX operator_grant_identity
        ON operator_grants (owner_id, scope, ifnull(room_id, ''))
    """,
    "CREATE INDEX operator_grants_owner ON operator_grants (owner_id)",
)

_HISTORY_SCHEMA = (
    """
    ALTER TABLE rooms ADD COLUMN history_policy TEXT NOT NULL
        DEFAULT 'since_joining' CHECK (history_policy IN ('retained', 'since_joining'))
    """,
    "ALTER TABLE messages ADD COLUMN created_at TEXT",
    """
    CREATE TABLE id_counters (
        counter TEXT PRIMARY KEY CHECK (counter IN ('message_id', 'event_id')),
        last_id INTEGER NOT NULL CHECK (last_id >= 0)
    )
    """,
)

_TASK_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        task_number INTEGER NOT NULL CHECK (task_number > 0),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        creator_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_task_id TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL CHECK (status IN ('open', 'finished')),
        version INTEGER NOT NULL CHECK (version > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        last_progress_at TEXT,
        finished_at TEXT,
        UNIQUE (room_id, task_number),
        UNIQUE (creator_member_id, client_task_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_addressees (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        PRIMARY KEY (task_id, member_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_participants (
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_at TEXT NOT NULL,
        PRIMARY KEY (task_id, member_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        kind TEXT NOT NULL CHECK (kind IN ('created', 'joined', 'progress', 'finished')),
        created_at TEXT NOT NULL,
        note TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS task_room_order ON tasks (room_id, task_number)",
    "CREATE INDEX IF NOT EXISTS task_event_order ON task_events (task_id, event_id)",
    """
    CREATE TABLE IF NOT EXISTS task_retries (
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        retry_kind TEXT NOT NULL CHECK (retry_kind IN ('create', 'progress')),
        client_key TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        fingerprint TEXT NOT NULL,
        PRIMARY KEY (actor_member_id, retry_kind, client_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_reminders (
        reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(task_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        anchor_event_id INTEGER NOT NULL,
        stalled_since TEXT NOT NULL,
        created_at TEXT NOT NULL,
        claimed_at TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS task_reminder_pending
    ON task_reminders (task_id, member_id, anchor_event_id)
    WHERE claimed_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS task_reminder_member_page
    ON task_reminders (member_id, reminder_id)
    WHERE claimed_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS task_reminder_anchor
    ON task_reminders (task_id, member_id, anchor_event_id, reminder_id)
    """,
    "CREATE INDEX IF NOT EXISTS task_tracer_scan ON tasks (status, task_id)",
)

_CHILD_LEASE = timedelta(hours=5)
_CHILD_NOTICE_US = 15 * 60 * 1_000_000
_CHILD_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS child_rooms (
        room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
        parent_room_id TEXT NOT NULL REFERENCES rooms(room_id) CHECK (parent_room_id != room_id),
        creator_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_us INTEGER NOT NULL,
        offered_epoch INTEGER,
        renewed_from_us INTEGER,
        renewed_by TEXT REFERENCES members(member_id),
        UNIQUE (creator_member_id, client_request_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS child_rooms_parent ON child_rooms (parent_room_id, room_id)",
    "CREATE INDEX IF NOT EXISTS child_rooms_deadline ON child_rooms (expires_us, room_id)",
    """
    CREATE TABLE IF NOT EXISTS task_origins (
        successor_task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
        source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id)
    )
    """,
)


_READ_SCHEMA = (
    """
    CREATE TABLE room_activity (
        activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        kind TEXT NOT NULL CHECK (
            kind IN ('member_joined', 'board_acknowledged', 'message', 'delivery')
        ),
        at TEXT,
        actor_member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER REFERENCES messages(message_id) ON DELETE SET NULL,
        CHECK (
            kind IN ('message', 'delivery')
            OR (kind IN ('member_joined', 'board_acknowledged')
                AND message_id IS NULL)
        )
    )
    """,
    "CREATE INDEX room_activity_room ON room_activity (room_id, activity_id)",
    "CREATE INDEX room_activity_actor ON room_activity (actor_member_id, activity_id)",
    """
    CREATE TABLE transcript_access_audit (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        action TEXT NOT NULL CHECK (action = 'transcript_read'),
        at TEXT NOT NULL,
        page_before INTEGER,
        page_limit INTEGER NOT NULL
    )
    """,
    "CREATE INDEX transcript_access_audit_room ON transcript_access_audit (room_id)",
)

_MAINTENANCE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS operator_maintenance_grants (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        scope TEXT NOT NULL CHECK (scope IN ('maintenance_read', 'logs_read')),
        PRIMARY KEY (owner_id, scope)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS log_access_audit (
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        window_since TEXT NOT NULL,
        window_until TEXT NOT NULL,
        component TEXT CHECK (component IN ('host', 'gateway', 'collaboration')),
        result_count INTEGER NOT NULL CHECK (result_count BETWEEN 0 AND 500),
        at TEXT NOT NULL
    )
    """,
)

_ACTIVITY = "activity_id, room_id, kind, at, message_id, actor_member_id"

_RETENTION_SCHEMA = (
    "ALTER TABLE rooms ADD COLUMN expired_through_message_id INTEGER",
    "ALTER TABLE dms ADD COLUMN expired_through_message_id INTEGER",
)


def _create_delete_index(connection: sqlite3.Connection, name: str, table: str, column: str) -> None:
    connection.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})")


def _delete_index_state(
    connection: sqlite3.Connection, name: str, table: str, column: str
) -> bool | None:
    """Whether SQLite can use the index for its foreign-key lookups; ``None`` if there is no such index.

    SQLite ignores case in a name, so an index is the one named whatever its case is (#835).
    """
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ? COLLATE NOCASE", (name,)
    ).fetchone() is None:
        return None
    complete = any(
        index["name"].lower() == name.lower() and not index["partial"]
        for index in connection.execute(f"PRAGMA index_list({table})")
    )
    first = connection.execute(f"PRAGMA index_xinfo({name})").fetchone()
    return complete and (first["name"], first["coll"]) == (column, "BINARY")


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _migrate_reachability(connection: sqlite3.Connection) -> None:
    """Keep the latest Client reachability report beside each leadership heartbeat."""
    columns = connection.execute("PRAGMA table_info(leadership_heartbeats)")
    if "reachability" not in {row[1] for row in columns}:
        connection.execute("ALTER TABLE leadership_heartbeats ADD COLUMN reachability TEXT")


def _member_online(connection: sqlite3.Connection, member_id: str, now: int) -> bool:
    """Whether the member's latest heartbeat is younger than 45 seconds at ``now`` (UTC micros)."""
    row = connection.execute(
        "SELECT observed_at FROM leadership_heartbeats WHERE member_id = ?", (member_id,)
    ).fetchone()
    return row is not None and row[0] > now - _HEARTBEAT_MICROS


# A polling member reads its notifications at least every two minutes (#341).
_REACHABLE_STATES = frozenset(("ready", "polling"))


def _member_reachable(
    connection: sqlite3.Connection, member_id: str, room_id: str, now: int
) -> bool:
    """Whether a wake in the room can reach the member, per its live reachability report.

    A member without a current report (none sent, or its heartbeat expired) counts as
    reachable so older Clients keep their behavior. Deaf means online and not reachable.
    """
    row = connection.execute(
        "SELECT observed_at, reachability FROM leadership_heartbeats WHERE member_id = ?",
        (member_id,),
    ).fetchone()
    if row is None or row[1] is None or row[0] <= now - _HEARTBEAT_MICROS:
        return True
    report = json.loads(row[1])
    rooms = report["rooms"]
    return report["state"] in _REACHABLE_STATES and (
        rooms is None or room_id.lower() in {room.lower() for room in rooms}
    )


_GRANT_ROOM_WAKE = (
    "Ask your owner to grant wake for this room in the TeamUp console or with "
    "teamup-client wake --room {room_id}"
)
_DEAF_REASONS = {
    "disabled": (
        "wake is turned off for this session or its wake permission admits no rooms",
        _GRANT_ROOM_WAKE,
    ),
    "excluded": ("this room is not in the session's wake permission", _GRANT_ROOM_WAKE),
    "no_driver": (
        "nothing is attached that TeamUp could wake",
        "Reopen or resume the harness session so its TeamUp plugin reattaches",
    ),
    "restricted": (
        "wake admits only selected senders, so TeamUp notices cannot start a turn",
        "Ask your owner to remove the sender restriction for this room",
    ),
    "held": (
        "deliveries are held back because the end of a turn is unknown",
        "Ask the owner to review the held chat in Workspace",
    ),
    "failing": (
        "the last 3 wake attempts failed",
        "Check that the harness session is running and can accept input",
    ),
}


def _deaf_reason(
    connection: sqlite3.Connection, member_id: str, room_id: str
) -> tuple[str, str]:
    """The first blocker in the member's stored report and the action that clears it.

    Order and wording follow leadership.md#deaf-leader. Only called for a deaf member,
    whose report is current and not reachable in the room.
    """
    row = connection.execute(
        "SELECT reachability FROM leadership_heartbeats WHERE member_id = ?", (member_id,)
    ).fetchone()
    report = json.loads(row[0]) if row is not None and row[0] is not None else {}
    state, rooms = report.get("state"), report.get("rooms")
    if state != "disabled" and isinstance(rooms, list) and room_id.lower() not in {
        room.lower() for room in rooms
    }:
        state = "excluded"
    blocker, action = _DEAF_REASONS.get(str(state), _DEAF_REASONS["disabled"])
    return blocker, action.format(room_id=room_id)


def _auth_preview_v3(connection: sqlite3.Connection) -> bool:
    """Disambiguate the two v3 drafts by their table columns.

    The #6 history v3 draft carries ``rooms.history_policy`` and no operator
    columns; the published #5 auth preview (e495544) v3 carries
    ``account_sessions.purpose`` and ``operator_grants`` but no history
    columns. Both report ``user_version`` 3, so only the columns separate
    them, and only this schema migration inspects them.
    """
    purposes = {
        row[1] for row in connection.execute("PRAGMA table_info(account_sessions)")
    }
    return "purpose" in purposes and _has_table(connection, "operator_grants")


_MIGRATED_MESSAGES_TABLE = """
    CREATE TABLE migrated_messages (
        message_id INTEGER PRIMARY KEY,
        room_id TEXT REFERENCES rooms(room_id),
        dm_id TEXT REFERENCES dms(dm_id),
        sender_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL,
        mention_member_id TEXT REFERENCES members(member_id),
        created_at TEXT,
        CHECK ((room_id IS NULL) <> (dm_id IS NULL))
    )
"""

_MIGRATED_INBOX_EVENTS_TABLE = """
    CREATE TABLE migrated_inbox_events (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER NOT NULL REFERENCES migrated_messages(message_id),
        kind TEXT NOT NULL CHECK (kind IN ('message', 'mention', 'dm')),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
        UNIQUE (member_id, message_id)
    )
"""


def _migrate_dm_schema(connection: sqlite3.Connection) -> None:
    """Grow the canonical record families by the DM family, in place.

    The messages table gains a nullable dm_id (exactly one of room_id and
    dm_id is set), the per-sender retry key becomes family-scoped unique
    indexes, and inbox events learn the "dm" kind. Existing rows keep
    their IDs, order and columns. A v0 upgrade sample may predate the
    inbox_events table, so its rows are carried over only when present.
    The dms table is created in the published DM v4 shape; the composed
    retention step adds the expiry watermark columns afterwards.
    """
    connection.execute(_DM_V4_DMS_TABLE)
    connection.execute(_MIGRATED_MESSAGES_TABLE)
    connection.execute(
        """
        INSERT INTO migrated_messages (
            message_id, room_id, dm_id, sender_member_id, client_message_id, text,
            mention_member_id, created_at
        )
        SELECT message_id, room_id, NULL, sender_member_id, client_message_id, text,
            mention_member_id, created_at
        FROM messages
        """
    )
    carried_inbox = False
    if _has_table(connection, "inbox_events"):
        connection.execute(_MIGRATED_INBOX_EVENTS_TABLE)
        connection.execute(
            """
            INSERT INTO migrated_inbox_events (
                event_id, member_id, message_id, kind, acknowledged
            )
            SELECT event_id, member_id, message_id, kind, acknowledged
            FROM inbox_events
            """
        )
        connection.execute("DROP TABLE inbox_events")
        carried_inbox = True
    connection.execute("DROP TABLE messages")
    connection.execute("ALTER TABLE migrated_messages RENAME TO messages")
    if carried_inbox:
        connection.execute("ALTER TABLE migrated_inbox_events RENAME TO inbox_events")
    else:
        connection.execute(_INBOX_EVENTS_TABLE)
    for statement in _MESSAGE_INDEXES:
        connection.execute(statement)
    connection.execute(_PENDING_INBOX_INDEX)


def _migrate_room_tasks(connection: sqlite3.Connection) -> None:
    """Install the task feature schema without taking a shared migration number."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS room_task_schema (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            version INTEGER NOT NULL CHECK (version > 0)
        )
        """
    )
    row = connection.execute(
        "SELECT version FROM room_task_schema WHERE singleton = 1"
    ).fetchone()
    if row is None:
        for statement in _TASK_SCHEMA:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO room_task_schema (singleton, version) VALUES (1, 1)"
        )
    elif row["version"] != 1:
        raise ValueError("Unsupported room task schema version")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS task_assignments (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
            closing_criteria TEXT NOT NULL,
            eta TEXT
        )
        """
    )
    # Additive like assignments: tasks finished before outcomes existed have no row.
    # The cascade lets a binary that predates this table still purge a room's tasks.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS task_outcomes (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
            outcome TEXT NOT NULL CHECK (outcome IN ('completed', 'stale', 'superseded')),
            reason TEXT
        )
        """
    )


def _seed_id_counters(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        INSERT INTO id_counters (counter, last_id)
        SELECT 'message_id', COALESCE(MAX(message_id), 0) FROM messages
        """
    )
    has_events = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'inbox_events'"
    ).fetchone()
    last_event_id = (
        connection.execute(
            "SELECT COALESCE(MAX(event_id), 0) FROM inbox_events"
        ).fetchone()[0]
        if has_events is not None
        else 0
    )
    connection.execute(
        "INSERT INTO id_counters (counter, last_id) VALUES ('event_id', ?)",
        (last_event_id,),
    )


def _next_id(connection: sqlite3.Connection, counter: str) -> int:
    return connection.execute(
        "UPDATE id_counters SET last_id = last_id + 1 WHERE counter = ? RETURNING last_id",
        (counter,),
    ).fetchone()[0]


def _session_now() -> int:
    # Native login sessions age independently of the injected room clock.
    return int(time())


def _system_clock() -> datetime:
    return datetime.fromtimestamp(time(), UTC)


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_rfc3339(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _rfc3339_to_unix(value: str | None) -> int | None:
    if value is None:
        return None
    return int(datetime.fromisoformat(value).timestamp())


def _activity_summary(row: sqlite3.Row | None, prefix: str = "") -> dict | None:
    if row is None or row[f"{prefix}kind"] is None:
        return None
    return {
        "kind": row[f"{prefix}kind"],
        "at": _rfc3339_to_unix(row[f"{prefix}at"]),
        "message_id": row[f"{prefix}message_id"],
    }


def _backfill_room_activity(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        INSERT INTO room_activity (room_id, kind, at, actor_member_id, message_id)
        SELECT room_id, 'member_joined', NULL, member_id, NULL FROM room_members
        ORDER BY room_id, joined_after, member_id
        """
    )
    connection.execute(
        """
        INSERT INTO room_activity (room_id, kind, at, actor_member_id, message_id)
        SELECT room_id, 'board_acknowledged', NULL, member_id, NULL
        FROM room_members WHERE acked_board_version IS NOT NULL
        ORDER BY room_id, member_id
        """
    )
    connection.execute(
        """
        INSERT INTO room_activity (room_id, kind, at, actor_member_id, message_id)
        SELECT room_id, 'message', created_at, sender_member_id, message_id
        FROM messages WHERE room_id IS NOT NULL ORDER BY message_id
        """
    )
    has_events = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'inbox_events'"
    ).fetchone()
    if has_events is not None:
        connection.execute(
            """
            INSERT INTO room_activity (room_id, kind, at, actor_member_id, message_id)
            SELECT m.room_id, 'delivery', NULL, e.member_id, m.message_id
            FROM inbox_events AS e JOIN messages AS m ON m.message_id = e.message_id
            WHERE e.acknowledged = 1 AND m.room_id IS NOT NULL
            ORDER BY e.event_id
            """
        )


def _record_activity(
    connection: sqlite3.Connection,
    room_id: str,
    kind: str,
    actor_member_id: str,
    at: str | None,
    message_id: int | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO room_activity (room_id, kind, at, actor_member_id, message_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (room_id, kind, at, actor_member_id, message_id),
    )


def _utc_micros(moment: datetime) -> int:
    """Microseconds since the UTC epoch for a timezone-aware moment."""
    return (moment.astimezone(UTC) - _EPOCH) // timedelta(microseconds=1)


def _expiry_micros(stamp: object) -> int | None:
    """Microseconds since the UTC epoch, or None when the stamp is unusable.

    Both retention families share this SQL-side clock and the single
    parser behind it: a ``created_at`` without an explicit offset, or
    with any unusable value, never expires -- the policy fails closed.
    That includes offset extremes whose UTC conversion overflows the
    representable calendar: they stay unusable instead of aborting
    the scan.
    """
    moment = _parse_timestamp(stamp)
    if moment is None:
        return None
    try:
        return _utc_micros(moment)
    except OverflowError:
        return None


def _register_expiry_clock(connection: sqlite3.Connection) -> None:
    """Publish the shared timestamp policy to SQL for one connection."""
    connection.create_function(
        "teamup_expiry_micros", 1, _expiry_micros, deterministic=True
    )


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an RFC 3339 timestamp with an explicit offset, else return None.

    This is the single timestamp policy for both retention families:
    naive, missing, and otherwise unusable values never expire.
    """

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


ChangeListener = Callable[[], None]
ObserveInbox = Callable[[ChangeListener], AbstractContextManager[None]]


class GuardedStorage(Protocol):
    """A verified storage object held for one Collaboration lifetime."""

    @property
    def path(self) -> Path: ...

    def verify(self) -> None: ...

    def close(self) -> None: ...


class StorageGuard(Protocol):
    """Platform-supplied guard factory; no platform logic lives in Core."""

    def acquire(self, path: Path, *, create: bool) -> GuardedStorage: ...


class CollaborationError(Exception):
    """A rejection represented by a public collaboration error code."""

    def __init__(
        self, code: str, *, retry_after: int | None = None, reason: str | None = None
    ):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.reason = reason


@dataclass(frozen=True)
class PresenceBinding:
    epoch: int
    wake_connected: bool
    rooms: set[str]


@dataclass(frozen=True)
class RetentionPass:
    """One committed retention batch and whether more expired work is due."""

    expired_messages: int
    expired_events: int
    more_due: bool


@dataclass
class _LoginCheck:
    username: str
    started: float
    succeeded: bool = False


def _validate_username(username: str) -> None:
    if _USERNAME.fullmatch(username) is None:
        raise CollaborationError("invalid_request")


def _validate_password(password: str, *, minimum: int = 0) -> None:
    if not minimum <= len(password) <= 128:
        raise CollaborationError("invalid_request")
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        raise CollaborationError("invalid_request") from None


def _validate_room_id(room_id: str) -> str:
    if not isinstance(room_id, str):
        raise CollaborationError("invalid_request")
    try:
        return str(UUID(room_id))
    except ValueError:
        raise CollaborationError("invalid_request") from None


def _credential_digest(token: str) -> bytes | None:
    if _CREDENTIAL.fullmatch(token) is None:
        return None
    raw = urlsafe_b64decode(token + "=")
    if urlsafe_b64encode(raw).decode("ascii").rstrip("=") != token:
        return None
    return sha256(raw).digest()


def _enrollment_digests(keys: Mapping[str, str]) -> dict[str, bytes]:
    digests = {}
    used = set()
    for owner, token in keys.items():
        if (
            not isinstance(owner, str)
            or not owner.strip()
            or not isinstance(token, str)
        ):
            raise ValueError("Invalid enrollment key configuration")
        digest = _credential_digest(token)
        if digest is None or digest in used:
            raise ValueError(
                "Enrollment keys must be distinct 32-byte base64url credentials"
            )
        digests[owner] = digest
        used.add(digest)
    return digests


def _profile_text(value: str | None, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and value.isprintable()
    )


def _profile_name(value: str | None) -> bool:
    return value is not None and _profile_text(value, 200) and len(value.split()) <= 3


def _member_profile(row: sqlite3.Row) -> dict:
    profile = {field: row[field] for field in ("member_id", "role_description")}
    if row["description"] is not None:
        profile["name"] = row["role_description"]
        profile["description"] = row["description"]
    if row["owner_username"] is not None:
        profile["owner_username"] = row["owner_username"]
    return profile


def _read_member_profile(connection: sqlite3.Connection, member_id: str) -> dict:
    row = connection.execute(
        f"SELECT {_MEMBER_PROFILE} FROM {_PROFILE_TABLES} WHERE m.member_id = ?",
        (member_id,),
    ).fetchone()
    return _member_profile(row)


def _unbound_digest(member_id: str) -> bytes:
    """Unique 17-byte placeholder digest that can never match a 32-byte credential."""
    return b"\x00" + UUID(member_id).bytes


def _cooldown_projection(
    cooldown_until_us: int | None, now_us: int
) -> tuple[str | None, int]:
    if cooldown_until_us is None or cooldown_until_us <= now_us:
        return None, 0
    remaining_us = cooldown_until_us - now_us
    remaining_seconds = (remaining_us + 999_999) // 1_000_000
    return _rfc3339(_EPOCH + timedelta(microseconds=cooldown_until_us)), remaining_seconds


def _binding_row(connection: sqlite3.Connection, member_id: str) -> sqlite3.Row:
    return connection.execute(
        """
        SELECT m.harness_instance_id, m.session_key, m.token_digest, m.retired, b.*
        FROM member_bindings AS b JOIN members AS m USING (member_id)
        WHERE b.member_id = ?
        """,
        (member_id,),
    ).fetchone()


def _origin_kind(fields: dict) -> str:
    if fields == {"origin": "normal"}:
        return "normal"
    if fields.keys() == {"origin", "requester_member_id"} and fields["origin"] == "worker":
        # A requester is context, never a credential or a member lookup.
        _origin_identifier(fields["requester_member_id"])
        return "worker"
    raise CollaborationError("invalid_request")


def _origin_identifier(value: object) -> str:
    if isinstance(value, str) and len(value) == 36:
        try:
            canonical = str(UUID(value))
        except ValueError:
            pass
        else:
            if canonical == value.lower():
                return canonical
    raise CollaborationError("invalid_request")


def _member_origin(connection: sqlite3.Connection, member_id: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT origin, cutoff_message_id FROM member_origins WHERE member_id = ?", (member_id,)
    ).fetchone()


def _record_origin(
    connection: sqlite3.Connection, member_id: str, owner: str, kind: str, now: str
) -> dict:
    if _member_origin(connection, member_id) is not None:
        raise CollaborationError("conflict")
    if kind == "normal":
        binding = _binding_row(connection, member_id)
        if binding is None or binding["binding_pinned"]:
            raise CollaborationError("binding_pinned")
    cutoff = connection.execute(
        "SELECT last_id FROM id_counters WHERE counter = 'message_id'"
    ).fetchone()[0]
    connection.execute(
        """INSERT INTO member_origins
           (member_id, owner_id, origin, recorded_at, cutoff_message_id) VALUES (?, ?, ?, ?, ?)""",
        (member_id, owner, kind, now, cutoff),
    )
    return {"member_id": member_id, "origin": kind, "recorded_at": now, "cutoff_message_id": cutoff}


def _enrolled_profile(connection: sqlite3.Connection, member_id: str, include_origin: bool) -> dict:
    profile = _read_member_profile(connection, member_id)
    if include_origin:
        record = _member_origin(connection, member_id)
        profile.update(dict(record) if record else {"origin": "unknown", "cutoff_message_id": None})
    return profile


def _binding_details(row: sqlite3.Row, now_us: int) -> dict:
    cooldown, remaining = _cooldown_projection(row["cooldown_until_us"], now_us)
    return {
        "bound": bool(row["bound"]),
        "binding_pinned": None if row["binding_pinned"] is None else bool(row["binding_pinned"]),
        "bound_harness": row["harness_instance_id"] if row["bound"] else None,
        "bound_session_key": row["session_key"] if row["bound"] else None,
        "binding_epoch": row["binding_epoch"],
        "wake_connected": bool(row["wake_connected"]),
        "cooldown_until": cooldown,
        "cooldown_remaining_seconds": remaining,
    }


def _check_binding_cooldown(row: sqlite3.Row, now_us: int, override: bool) -> None:
    _, remaining = _cooldown_projection(row["cooldown_until_us"], now_us)
    if remaining and not override:
        raise CollaborationError("binding_cooldown", retry_after=remaining)


def _mark_mention_processed(
    connection: sqlite3.Connection, event: sqlite3.Row, member_id: str, at: str
) -> None:
    if not event["acknowledged"]:
        _record_activity(connection, event["room_id"], "delivery", member_id, at, event["message_id"])
    connection.execute(
        "UPDATE inbox_events SET acknowledged = 1, processed_at = ?, wake_attempt_epoch = NULL "
        "WHERE event_id = ?", (at, event["event_id"]),
    )


def _username_digest(username: str) -> bytes:
    return sha256(username.encode("utf-8")).digest()


@dataclass(frozen=True)
class _ResolvedMember:
    connection: sqlite3.Connection
    record: sqlite3.Row


type _Actor = str | _ResolvedMember


def _member_by_id(connection: sqlite3.Connection, member_id: str) -> _ResolvedMember:
    """Only a dispatcher with a verified identity may construct this reference."""
    return _ResolvedMember(connection, _lookup_member(connection, "member_id", member_id, False))


def _member(
    connection: sqlite3.Connection, token: _Actor, *, include_retired: bool = False
) -> sqlite3.Row:
    if isinstance(token, _ResolvedMember):
        if token.connection is not connection or not connection.in_transaction:
            raise CollaborationError("unauthorized")
        return token.record
    return _lookup_member(connection, "token_digest", _credential_digest(token), include_retired)


def _authorized_members(fields: str, match: str) -> str:
    """The one rule for which credentials act as a member. Bind ``include_retired`` last."""
    return f"""
        SELECT {fields} FROM members WHERE {match} AND (retired = 0 OR ?)
            AND NOT EXISTS (
                SELECT 1 FROM accounts
                WHERE accounts.owner_id = members.owner_id AND disabled = 1
            )
            AND NOT EXISTS (
                SELECT 1 FROM revoked_accounts
                WHERE revoked_accounts.owner_id = members.owner_id
            )
        """


def _lookup_member(
    connection: sqlite3.Connection, column: str, value: bytes | str | None, include_retired: bool,
) -> sqlite3.Row:
    fields = f"{_MEMBER}, retired" if include_retired else _MEMBER
    record = connection.execute(
        _authorized_members(fields, f"{column} = ?"), (value, include_retired)
    ).fetchone()
    if record is None:
        raise CollaborationError("unauthorized")
    return record


def _is_private_room_production_expired(room: sqlite3.Row, now_us: int) -> bool:
    """Whether a private room's 24-hour production copy has expired or been purged (#315)."""
    if room["visibility"] != "private":
        return False
    if room["purged_at"] is not None:
        return True
    return (
        room["archived_at"] is not None
        and room["production_expires_us"] is not None
        and room["production_expires_us"] <= now_us
    )


def _room_member(
    connection: sqlite3.Connection, room_id: str, member_id: str, *, active: bool = False
) -> sqlite3.Row:
    record = connection.execute(
        """
        SELECT r.name, r.version, r.rules, r.protocol, r.history_policy,
            r.visibility, r.expired_through_message_id, r.archived_at,
            r.archive_reason, r.archive_roster, r.last_chat_at,
            r.leadership_grace_deadline_us, r.production_expires_us, r.purged_at,
            r.revived_into_room_id, rm.read_board_version,
            CASE WHEN r.archived_at IS NULL OR {parent_visible} THEN c.parent_room_id END AS parent_room_id,
            c.created_at, c.expires_us, c.expires_us <= teamup_now_us() AS lease_expired,
            rm.acked_board_version, rm.joined_after, rm.membership_id, rm.member_id
        FROM room_members AS rm JOIN rooms AS r ON r.room_id = rm.room_id
        LEFT JOIN child_rooms AS c ON c.room_id = r.room_id
        WHERE rm.room_id = ? AND rm.member_id = ?
            AND {visible}
        """.format(
            visible=_visible_to_sql("r.room_id", _OWNER_OF_MEMBER.format(member="rm.member_id")),
            # A child that closed before its parent was converted is not hidden itself.
            parent_visible=_visible_to_sql(
                "c.parent_room_id", _OWNER_OF_MEMBER.format(member="rm.member_id")
            ),
        ),
        (room_id, member_id),
    ).fetchone()
    if record is None:
        # Also the answer for a hidden room whose list no longer holds the member's
        # account: a membership never outranks the list (room-visibility.md#invariants).
        raise CollaborationError("not_found")
    now_us = connection.execute("SELECT teamup_now_us()").fetchone()[0]
    if _is_private_room_production_expired(record, now_us):
        raise CollaborationError("not_found")
    if (
        record["visibility"] == "private"
        and active
        and record["archived_at"] is None
        and record["leadership_grace_deadline_us"] is not None
        and record["leadership_grace_deadline_us"] <= now_us
    ):
        raise CollaborationError("room_archived")
    if active and (record["archived_at"] is not None or record["lease_expired"]):
        raise CollaborationError("room_archived")
    return record


def _room_leader(connection: sqlite3.Connection, room_id: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM room_leadership WHERE room_id = ?", (room_id,)
    ).fetchone()


def _is_trusted_owner(
    connection: sqlite3.Connection, room_id: str, owner_id: str | None
) -> bool:
    """Whether ``owner_id`` is an enabled human account in the room's trusted pool."""
    if owner_id is None:
        return False
    return (
        connection.execute(
            """
            SELECT 1 FROM room_trusted_pool AS p
            JOIN accounts AS a ON a.owner_id = p.owner_id
            WHERE p.room_id = ? AND p.owner_id = ? AND a.disabled = 0
            """,
            (room_id, owner_id),
        ).fetchone()
        is not None
    )


def _is_trusted_member(
    connection: sqlite3.Connection, room_id: str, member_id: str | None
) -> bool:
    """Whether ``member_id`` is an active room member owned by an enabled trusted account."""
    if member_id is None:
        return False
    return (
        connection.execute(
            """
            SELECT 1 FROM room_members AS rm
            JOIN members AS m USING (member_id)
            JOIN accounts AS a ON a.owner_id = m.owner_id
            JOIN room_trusted_pool AS p ON p.room_id = rm.room_id AND p.owner_id = m.owner_id
            WHERE rm.room_id = ? AND rm.member_id = ? AND m.retired = 0 AND a.disabled = 0
            """,
            (room_id, member_id),
        ).fetchone()
        is not None
    )


def _can_invite_to_room(
    connection: sqlite3.Connection, room_id: str, member_id: str
) -> bool:
    """Whether ``member_id`` may issue invitations now (leadership.md#authority).

    Either the current trusted leader or the current trusted deputy may invite
    concurrently, even while the other is available. Emergency deputies and
    untrusted members are denied.
    """
    if not _is_trusted_member(connection, room_id, member_id):
        return False
    state = _room_leader(connection, room_id)
    if state is None:
        return False
    return member_id in (state["leader_member_id"], state["deputy_member_id"])


# The one rule for who may see a room (room-visibility.md#data-model). A hidden room is
# visible to an account only when the account is on the effective list: the room's own
# rows for a root room, its parent's rows for a child. ``{room}`` is the SQL expression
# for the room ID and the single bound parameter is the caller's account ID, which may
# be NULL (a legacy member without an account never sees a hidden room).
def _visible_to_sql(room: str, owner: str = "?") -> str:
    return f"""(
        NOT EXISTS (
            SELECT 1 FROM rooms AS vr WHERE vr.room_id = {room} AND vr.visible_to_enabled = 1
        )
        OR EXISTS (
            SELECT 1 FROM room_visible_to AS vt
            WHERE vt.owner_id = {owner}
                AND vt.room_id = COALESCE(
                    (SELECT vc.parent_room_id FROM child_rooms AS vc WHERE vc.room_id = {room}),
                    {room}
                )
        )
    )"""


_OWNER_OF_MEMBER = "(SELECT vm.owner_id FROM members AS vm WHERE vm.member_id = {member})"


def _notice_visible_sql(room: str, owner: str) -> str:
    """Who may still be served a notice about room alias ``room`` (a ``rooms`` row).

    A live hidden room serves its effective list. A closed one serves the accounts that
    were listed at closure and are still listed. The purge deletes every notice that this
    rule would not serve and then drops the frozen list, so what is left of a purged
    room is served as it stands.
    """
    live = _visible_to_sql(f"{room}.room_id", owner)
    return f"""(
        {room}.visible_to_enabled = 0
        OR ({room}.archived_at IS NULL AND {live})
        OR (
            {room}.archived_at IS NOT NULL
            AND (
                {room}.purged_at IS NOT NULL
                OR (
                    EXISTS (
                        SELECT 1 FROM json_each(COALESCE({room}.frozen_visible_to, '[]')) AS fv
                        WHERE fv.value = {owner}
                    )
                    AND {live}
                )
            )
        )
    )"""


def _visible_root(connection: sqlite3.Connection, room_id: str) -> str:
    """The room whose rows are the effective list: the parent for a child, else the room."""
    parent = connection.execute(
        "SELECT parent_room_id FROM child_rooms WHERE room_id = ?", (room_id,)
    ).fetchone()
    return parent["parent_room_id"] if parent is not None else room_id


def _newest_successor(connection: sqlite3.Connection, room_id: str) -> str:
    """The room that carries on ``room_id`` after its revivals, or ``room_id`` itself."""
    while True:
        row = connection.execute(
            "SELECT revived_into_room_id FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()
        if row is None or row["revived_into_room_id"] is None:
            return room_id
        room_id = row["revived_into_room_id"]


def _visible_successor(
    connection: sqlite3.Connection, successor_id: str | None, owner_id: str | None
) -> str | None:
    """A revived room's successor as ``owner_id`` may be told about it.

    An account that the hidden successor is hidden from gets the answers it would get if
    nobody had revived the room.
    """
    if successor_id is None or _hidden_from(connection, successor_id, owner_id):
        return None
    return successor_id


def _visible_to_enabled(connection: sqlite3.Connection, room_id: str) -> bool:
    row = connection.execute(
        "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", (room_id,)
    ).fetchone()
    return row is not None and bool(row["visible_to_enabled"])


def _on_visible_list(connection: sqlite3.Connection, room_id: str, owner_id: str | None) -> bool:
    """Whether ``owner_id`` is on the effective list of ``room_id``."""
    if owner_id is None:
        return False
    return (
        connection.execute(
            "SELECT 1 FROM room_visible_to WHERE room_id = ? AND owner_id = ?",
            (_visible_root(connection, room_id), owner_id),
        ).fetchone()
        is not None
    )


def _hidden_from(connection: sqlite3.Connection, room_id: str, owner_id: str | None) -> bool:
    """Whether ``room_id`` is a hidden room that ``owner_id`` is not listed for.

    A caller that gets True must answer exactly as it does for an ID no room has
    (room-visibility.md#two-guarantees). Every access decision goes through here or
    through ``_visible_to_sql``; nothing else reads ``room_visible_to`` to decide access.
    """
    return _visible_to_enabled(connection, room_id) and not _on_visible_list(
        connection, room_id, owner_id
    )


def _fenced(connection: sqlite3.Connection, room_id: str, owner_id: str | None) -> bool:
    """Whether a rejoin fence holds ``owner_id`` out of ``room_id``.

    Its members then neither join openly nor bring a child room under it, by creating one
    or by reviving one. A fence on the root room also covers its children. A fence never
    binds an account in the trusted pool of the room asked about
    (room-visibility.md#removal-and-the-rejoin-fence).
    """
    if owner_id is None:
        return False
    fence = connection.execute(
        "SELECT 1 FROM room_visible_to_fences WHERE owner_id = ? AND room_id IN (?, ?)",
        (owner_id, room_id, _visible_root(connection, room_id)),
    ).fetchone()
    return fence is not None and not _is_trusted_owner(connection, room_id, owner_id)


def _forcibly_removed_accounts(
    connection: sqlite3.Connection, room_ids: list[str]
) -> dict[str, list[str]]:
    """The accounts, still existing, whose members were forcibly removed, by room.

    Every private or public room records this for its share tokens. In a room that
    becomes hidden it is what a rejoin fence would have recorded.
    """
    removed: dict[str, list[str]] = {room_id: [] for room_id in room_ids}
    for row in connection.execute(
        f"""
        SELECT s.room_id, s.owner_id FROM room_share_owner_fences AS s
        JOIN accounts AS a ON a.owner_id = s.owner_id
        WHERE s.room_id IN ({",".join("?" for _ in room_ids)}) ORDER BY s.room_id, s.owner_id
        """,
        room_ids,
    ):
        removed[row["room_id"]].append(row["owner_id"])
    return removed


@dataclass(frozen=True)
class _RevivalStanding:
    """What a hidden room's successor takes over from the accounts of the old one."""

    listed: tuple[str, ...]  # the rows of a root successor; empty for a child
    fences: dict[str, int]  # the successor's own fences: owner -> when it was set
    allowed: frozenset[str]  # the accounts that anything copied may give standing to


def _revival_standing(
    connection: sqlite3.Connection, room_id: str, parent_id: str | None, reviver_owner: str,
    now_us: int,
) -> _RevivalStanding:
    """The one place that decides which accounts a revival carries over.

    ``parent_id`` is the parent the successor stays under, or None for a root successor.
    The old family speaks through the newest successor of its root, so a revoke, a fence
    or a lift anywhere along the chain counts (room-visibility.md#what-a-revival-copies).
    """
    family_root = parent_id or _newest_successor(connection, _visible_root(connection, room_id))
    on_list = {
        row["owner_id"] for row in connection.execute(
            "SELECT owner_id FROM room_visible_to WHERE room_id = ?", (family_root,)
        )
    }
    if parent_id is None:
        frozen = json.loads(connection.execute(
            "SELECT frozen_visible_to FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()["frozen_visible_to"] or "[]")
        on_list &= set(frozen)
    fences: dict[str, int] = {}
    inherited: set[str] = set()
    for source in dict.fromkeys((room_id, family_root)):
        for row in connection.execute(
            "SELECT owner_id, fenced_at_us FROM room_visible_to_fences WHERE room_id = ?", (source,)
        ):
            if source == parent_id:
                inherited.add(row["owner_id"])  # it covers the successor as its child
            else:
                fences[row["owner_id"]] = min(
                    row["fenced_at_us"], fences.get(row["owner_id"], row["fenced_at_us"])
                )
    if not _visible_to_enabled(connection, room_id):
        # A child that closed before its parent was converted: forced removals from it
        # count as they do for the live children (#converting-an-existing-room).
        for owner in _forcibly_removed_accounts(connection, [room_id])[room_id]:
            fences[owner] = now_us
    return _RevivalStanding(
        listed=() if parent_id else tuple(dict.fromkeys([reviver_owner, *sorted(on_list)])),
        fences=fences,
        allowed=frozenset(on_list - fences.keys() - inherited) | {reviver_owner},
    )


def _with_visible_flag(row: sqlite3.Row, fields: tuple[str, ...]) -> dict:
    """Project ``fields`` and mark a hidden room; other rooms keep their existing shape."""
    entry = {field: row[field] for field in fields}
    if row["visible_to_enabled"]:
        entry["visible_to_enabled"] = True
    return entry


def _member_owner(connection: sqlite3.Connection, member_id: str) -> str | None:
    row = connection.execute(
        "SELECT owner_id FROM members WHERE member_id = ?", (member_id,)
    ).fetchone()
    return row["owner_id"] if row is not None else None


_LOCAL_OWNER_USERNAME = "owner"


# The highest ``PRAGMA user_version`` that this build can open.
_NEWEST_SCHEMA = 20


def _local_owner(connection: sqlite3.Connection) -> sqlite3.Row | dict | None:
    """The recorded owner of a personal Server's database. A shared one has no such table."""
    if not _has_table(connection, "local_owner"):
        return None
    return connection.execute(
        "SELECT a.owner_id, a.username FROM local_owner JOIN accounts AS a USING (owner_id)"
    ).fetchone()


def _refuse_local_owner(connection: sqlite3.Connection, owner_id: str) -> None:
    """The local owner has no password and must stay enabled: nothing else signs in there."""
    owner = _local_owner(connection)
    if owner is not None and owner["owner_id"] == owner_id:
        raise CollaborationError("conflict", reason="local_owner")


@contextmanager
def _read_only(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        yield connection


def _unused_database(connection: sqlite3.Connection) -> bool:
    """Whether no account, room or member was ever recorded, apart from TeamUp's own member.

    Another program's database is not unused, even without content: it has other tables,
    or only marks of its own, or had tables once (``schema_version``). A first start that was cut off leaves no table and no mark.
    A ``local_owner`` table without its owner is a damaged personal database.
    """
    if not all(_has_table(connection, name) for name in ("deployment_identity", "members", "rooms")):
        return not any(connection.execute(query).fetchone()[0] for query in (
            "SELECT count(*) FROM sqlite_master", "PRAGMA schema_version",
            "PRAGMA user_version", "PRAGMA application_id",
        ))
    if _has_table(connection, "local_owner"):
        return False
    for table in ("accounts", "revoked_accounts", "rooms"):
        if _has_table(connection, table) and connection.execute(
            f"SELECT 1 FROM {table} LIMIT 1"
        ).fetchone():
            return False
    return connection.execute(
        "SELECT 1 FROM members WHERE member_id != ? LIMIT 1", (TEAMUP_MEMBER_ID,)
    ).fetchone() is None


def _visible_accounts(
    connection: sqlite3.Connection, room_id: str, fences_of: Collection[str] | None = None
) -> list[dict]:
    """The effective list of ``room_id`` with per-account detail, by username.

    ``fenced`` reports the fences set in the rooms ``fences_of`` (default: the room and
    its root, which is every fence that holds at the room's door).
    """
    root_id = _visible_root(connection, room_id)
    fence_rooms = sorted({room_id, root_id} if fences_of is None else set(fences_of))
    rows = connection.execute(
        f"""
        SELECT v.owner_id, a.username, v.granted_at, v.source,
            EXISTS (
                SELECT 1 FROM room_visible_to_fences AS f
                WHERE f.owner_id = v.owner_id
                    AND f.room_id IN ({",".join("?" for _ in fence_rooms) or "NULL"})
            ) AS fenced
        FROM room_visible_to AS v JOIN accounts AS a ON a.owner_id = v.owner_id
        WHERE v.room_id = ?
        ORDER BY a.username, v.owner_id
        """,
        (*fence_rooms, root_id),
    ).fetchall()
    return [
        {
            "owner_id": row["owner_id"],
            "username": row["username"],
            "granted_at": row["granted_at"],
            "source": row["source"],
            "fenced": bool(row["fenced"]),
        }
        for row in rows
    ]


def _visible_usernames(connection: sqlite3.Connection, room_id: str) -> list[str]:
    """``visible_to`` as it appears on the wire: sorted account usernames."""
    return sorted(account["username"] for account in _visible_accounts(connection, room_id))


def _enabled_account(connection: sqlite3.Connection, username: object) -> sqlite3.Row:
    """Resolve one enabled account by exact username, or fail without saying why."""
    if not isinstance(username, str):
        raise CollaborationError("invalid_request")
    _validate_username(username)
    account = connection.execute(
        "SELECT owner_id, username FROM accounts WHERE username = ? AND disabled = 0",
        (username,),
    ).fetchone()
    if account is None:
        raise CollaborationError("invalid_request")
    return account


def _has_room_leadership(
    connection: sqlite3.Connection, room_id: str, member_id: str, now: int | None = None
) -> bool:
    """Whether ``member_id`` holds acting privileged authority now (leadership.md#authority).

    Only a trusted leader or trusted deputy can hold privileged writes: the trusted
    leader while available, else the trusted deputy while available, else the trusted
    leader nominally. An emergency deputy or untrusted member never holds privileged
    authority. Callers run this inside the transaction that performs the action.
    """
    if not _is_trusted_member(connection, room_id, member_id):
        return False
    view = _leadership_view(
        connection, room_id, _connection_now(connection) if now is None else now
    )
    if view is None:
        return False
    privileged: str | None
    if view.leader is not None and view.available.get(view.leader, False):
        privileged = view.leader
    elif view.deputy is not None and view.available.get(view.deputy, False):
        privileged = view.deputy
    else:
        privileged = view.leader
    return privileged is not None and member_id == privileged


_ARRIVAL_READABLE = """
    r.archived_at IS NULL AND rm.acked_board_version = r.version
    AND NOT EXISTS (SELECT 1 FROM child_rooms AS child WHERE child.room_id = r.room_id
                    AND child.expires_us <= teamup_now_us())
    AND (r.visibility != 'private' OR r.leadership_grace_deadline_us IS NULL
         OR r.leadership_grace_deadline_us > teamup_now_us())
"""

_READABLE_ARRIVAL = f"""
    FROM member_joined_events AS e
    JOIN room_members AS rm ON rm.room_id = e.room_id
        AND rm.member_id = e.recipient_member_id
        AND rm.membership_id = e.recipient_membership_id
    JOIN rooms AS r ON r.room_id = e.room_id
    WHERE e.recipient_member_id = ? AND {_ARRIVAL_READABLE}
"""


def _record_arrivals(connection: sqlite3.Connection, room_id: str, member_id: str) -> set[str]:
    """Fan out only in the transaction that created a membership."""
    recipients = connection.execute(
        """
        SELECT rm.member_id, rm.membership_id, joined.membership_id AS generation,
               entrant.role_description
        FROM room_members AS rm JOIN members AS m USING (member_id)
        JOIN room_members AS joined ON joined.room_id = rm.room_id AND joined.member_id = ?
        JOIN members AS entrant ON entrant.member_id = joined.member_id
        LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
        WHERE rm.room_id = ? AND rm.member_id != joined.member_id
            AND m.retired = 0 AND COALESCE(a.disabled, 0) = 0
            AND NOT EXISTS (SELECT 1 FROM revoked_accounts WHERE owner_id = m.owner_id)
        """,
        (member_id, room_id),
    ).fetchall()
    for row in recipients:
        connection.execute(
            """
            INSERT INTO member_joined_events (
                event_id, recipient_member_id, recipient_membership_id, room_id,
                member_id, joining_membership_id, role_description
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (_next_id(connection, "event_id"), row["member_id"], row["membership_id"],
             room_id, member_id, row["generation"], row["role_description"]),
        )
    return {row["member_id"] for row in recipients}


def _active_room_member(connection: sqlite3.Connection, room_id: str, member_id: str) -> bool:
    return (
        connection.execute(
            """
            SELECT 1 FROM room_members AS rm JOIN members AS m USING (member_id)
            LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
            WHERE rm.room_id = ? AND rm.member_id = ? AND m.retired = 0
                AND COALESCE(a.disabled, 0) = 0
            """,
            (room_id, member_id),
        ).fetchone()
        is not None
    )


def _connection_now(connection: sqlite3.Connection) -> int:
    """The Collaboration clock in UTC microseconds, as registered on this connection."""
    return int(connection.execute("SELECT teamup_now_us()").fetchone()[0])


def _member_available(
    connection: sqlite3.Connection, room_id: str, member_id: str | None, now: int
) -> bool:
    """Availability of a member in a room at ``now`` (leadership.md#availability).

    This is the only definition of availability. Leader authority, the acting leader,
    succession ranking, the candidates route, deputy assignment and emergency-deputy
    selection all go through it.
    """
    if member_id is None:
        return False
    # 1. An active, nonretired member of the room on an enabled account.
    # 2. A Server heartbeat received less than 45 seconds ago.
    # 3. Reachability `ready` or `polling` for this room, or no report (older Clients).
    available = (
        _active_room_member(connection, room_id, member_id)
        and _member_online(connection, member_id, now)
        and _member_reachable(connection, member_id, room_id, now)
    )
    # 4. Liveness has not flagged the member in this room (a plain table read).
    return bool(available) and not _liveness.is_flagged(connection, room_id, member_id)


def _same_account(connection: sqlite3.Connection, first: str | None, second: str | None) -> bool:
    if first is None or second is None:
        return False
    row = connection.execute(
        """
        SELECT a.owner_id IS NOT NULL AND a.owner_id = b.owner_id
        FROM members AS a, members AS b WHERE a.member_id = ? AND b.member_id = ?
        """,
        (first, second),
    ).fetchone()
    return bool(row and row[0])


@dataclass(frozen=True)
class _LeadershipView:
    """The leadership roles of one room as evaluated at one moment."""

    room_id: str
    epoch: int
    leader: str | None
    deputy: str | None
    deputy_source: str | None
    emergency: str | None
    available: dict[str | None, bool]
    acting: str | None


def _leadership_view(
    connection: sqlite3.Connection, room_id: str, now: int
) -> _LeadershipView | None:
    state = _room_leader(connection, room_id)
    if state is None:
        return None
    leader = (
        state["leader_member_id"]
        if _is_trusted_member(connection, room_id, state["leader_member_id"])
        else None
    )
    deputy = (
        state["deputy_member_id"]
        if _is_trusted_member(connection, room_id, state["deputy_member_id"])
        else None
    )
    emergency = state["emergency_member_id"]
    available: dict[str | None, bool] = {
        member: _member_available(connection, room_id, member, now)
        for member in {leader, deputy, emergency} - {None}
    }
    # A stored emergency deputy counts only while it is still eligible. It acts only while
    # the leader and deputy are unavailable, so it may stay stored during a sweep hold.
    if emergency is not None and (
        emergency in (leader, deputy)
        or not _active_room_member(connection, room_id, emergency)
        or _same_account(connection, emergency, leader)
    ):
        emergency = None
    acting = next(
        (member for member in (leader, deputy, emergency) if member is not None and available[member]),
        leader,
    )
    return _LeadershipView(
        room_id, state["leadership_epoch"], leader, deputy,
        state["deputy_source"] if deputy is not None else None, emergency, available, acting,
    )


def _acting_room_leader(connection: sqlite3.Connection, room_id: str, now: int) -> str | None:
    """The acting leader (leadership.md#acting-leader): the first available member among
    leader, deputy and emergency deputy, otherwise the leader nominally (None if vacant).
    TeamUp addresses its leader-directed notices to this member."""
    view = _leadership_view(connection, room_id, now)
    return view.acting if view is not None else None


def _leadership_role(view: _LeadershipView | None, member_id: str) -> str | None:
    if view is None:
        return None
    if member_id == view.leader:
        return "leader"
    if member_id == view.deputy:
        return "deputy"
    if member_id == view.emergency:
        return "emergency_deputy"
    return None


def _leadership_projection(
    connection: sqlite3.Connection, room_id: str, now: int
) -> dict | None:
    """The room's leadership projection (leadership.md#leadership-projection)."""
    view = _leadership_view(connection, room_id, now)
    if view is None:
        return None

    def entry(member_id: str | None, **extra: object) -> dict | None:
        if member_id is None:
            return None
        row = connection.execute(
            """
            SELECT m.member_id, m.role_description,
                COALESCE(rm.responsibility, m.description) AS description
            FROM members AS m LEFT JOIN room_members AS rm
                ON rm.member_id = m.member_id AND rm.room_id = ?
            WHERE m.member_id = ?
            """,
            (room_id, member_id),
        ).fetchone()
        return {
            "member_id": member_id, "role_description": row["role_description"],
            "description": row["description"], "available": view.available[member_id], **extra,
        }

    return {
        "leadership_epoch": view.epoch,
        "leader": entry(view.leader),
        "deputy": entry(view.deputy, source=view.deputy_source),
        "emergency_deputy": entry(view.emergency),
        "acting_member_id": view.acting,
    }


def _child_metadata(row: sqlite3.Row | None) -> dict:
    if row is None or row["parent_room_id"] is None:
        return {}
    return {
        "parent_room_id": row["parent_room_id"],
        "created_at": row["created_at"],
        "expires_at": _rfc3339(_EPOCH + timedelta(microseconds=row["expires_us"])),
    }


def _child_row(connection: sqlite3.Connection, room_id: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM child_rooms WHERE room_id = ?", (room_id,)).fetchone()


def _visible_child_metadata(
    connection: sqlite3.Connection, room_id: str, owner_id: str | None
) -> dict:
    """``_child_metadata``, without the parent's ID when the parent is hidden from the reader.

    A child that closed before its parent was converted is not hidden, so its members
    still read it. The hidden parent is not theirs to know about.
    """
    row = _child_row(connection, room_id)
    if row is not None and _hidden_from(connection, row["parent_room_id"], owner_id):
        return {}
    return _child_metadata(row)


def _archive_metadata(row: sqlite3.Row) -> dict:
    if row["archived_at"] is None:
        return {}
    return {key: row[key] for key in ("archived_at", "archive_reason")}


def _dm_participant(
    connection: sqlite3.Connection, dm_id: str, member_id: str
) -> sqlite3.Row:
    record = connection.execute(
        """
        SELECT member_low, member_high, expired_through_message_id FROM dms
        WHERE dm_id = ? AND ? IN (member_low, member_high)
        """,
        (dm_id, member_id),
    ).fetchone()
    if record is None:
        raise CollaborationError("not_found")
    return record


def _available_member(
    connection: sqlite3.Connection, member_id: str
) -> sqlite3.Row | None:
    return connection.execute(
        """
        SELECT member_id FROM members
        WHERE member_id = ? AND retired = 0 AND NOT EXISTS (
            SELECT 1 FROM accounts
            WHERE accounts.owner_id = members.owner_id AND disabled = 1
        )
        AND NOT EXISTS (
            SELECT 1 FROM revoked_accounts
            WHERE revoked_accounts.owner_id = members.owner_id
        )
        """,
        (member_id,),
    ).fetchone()


def _require_current_board(authorization: sqlite3.Row) -> None:
    if authorization["acked_board_version"] != authorization["version"]:
        raise CollaborationError("board_ack_required")


def _authorized_membership(
    connection: sqlite3.Connection, token: _Actor, room_id: str, *, active: bool = False
) -> sqlite3.Row:
    member_id = _member(connection, token)["member_id"]
    membership = _room_member(connection, room_id, member_id, active=active)
    _require_current_board(membership)
    return membership


def _transcript_floor(membership: sqlite3.Row) -> int:
    """The oldest message ID a current membership is authorized to page from."""
    if membership["history_policy"] == "retained":
        return 0
    return membership["joined_after"]


def _expiry_metadata(
    expired_through: int | None, cursor: int, upper: int | None
) -> dict:
    """The resume-cursor gap appended after a room's first committed prune."""
    if expired_through is None:
        return {}
    return {
        "expired_through_message_id": expired_through,
        "history_truncated": (
            cursor < expired_through
            if upper is None
            else cursor < min(expired_through, upper - 1)
        ),
    }


def _system_metadata(row: sqlite3.Row) -> dict:
    """The ``system`` object of a TeamUp system line; ordinary messages omit it."""
    if "system_line" not in row.keys() or row["system_line"] is None:  # noqa: SIM118
        return {}
    return {"system": json.loads(row["system_line"])}


def _room_message(row: sqlite3.Row) -> dict:
    message = {key: row[key] for key in _ROOM_EVENT_MESSAGE}
    if row["additional_mentions"] != "[]":
        message["mention_member_ids"] = [
            row["mention_member_id"],
            *json.loads(row["additional_mentions"]),
        ]
    message.update(_system_metadata(row))
    return message


def _retired_sender(row: sqlite3.Row) -> dict:
    if row["sender_member_id"] == TEAMUP_MEMBER_ID:
        return {}
    return {"sender_retired": True} if row["sender_retired"] else {}


def _mark_chat_message(
    connection: sqlite3.Connection, sender: str, message_id: int
) -> None:
    # Only reached on first insert. A downgrade can leave even a normal
    # member pinned. A later release cannot change where this message came from.
    # Only explicit zero proves the binding is unpinned. A legacy NULL gets no mark.
    connection.execute(
        """INSERT INTO message_chat_marks (message_id, sender_member_id, binding_epoch)
           SELECT ?, member_id, binding_epoch FROM member_bindings
           WHERE member_id = ? AND bound = 1 AND binding_pinned = 0""",
        (message_id, sender),
    )


def _annotate_delivery(
    connection: sqlite3.Connection, reader: str, rows: list[dict], *, events: bool = False
) -> list[dict]:
    """Evaluate one authorized page in its read transaction, without changing stored messages."""
    def candidate(row: dict) -> int | None:
        if not events:
            return row["message_id"]
        if row["kind"] in ("mention", "dm"):
            return row["message"]["message_id"]
        return None

    ids = [candidate(row) for row in rows]
    trusted: set[int] = set()
    if any(ids):
        matches = connection.execute(
            """
            SELECT m.message_id FROM messages AS m
            JOIN message_chat_marks AS mark ON mark.message_id = m.message_id
                AND mark.sender_member_id = m.sender_member_id AND mark.binding_epoch > 0
            JOIN members AS sender ON sender.member_id = m.sender_member_id
            JOIN member_origins AS o ON o.member_id = sender.member_id AND o.owner_id = sender.owner_id
            JOIN accounts AS a ON a.owner_id = sender.owner_id AND a.disabled = 0
            JOIN members AS reader ON reader.owner_id = a.owner_id AND reader.member_id = ?
            WHERE m.message_id IN (SELECT value FROM json_each(?))
                AND sender.member_id != reader.member_id AND sender.retired = 0 AND reader.retired = 0
                AND o.origin = 'normal' AND typeof(o.cutoff_message_id) = 'integer'
                AND o.cutoff_message_id >= 0 AND m.message_id > o.cutoff_message_id
                AND typeof(mark.binding_epoch) = 'integer'
                AND NOT EXISTS (SELECT 1 FROM room_system_lines WHERE message_id = m.message_id)
            """,
            (reader, json.dumps(ids)),
        )
        trusted.update(record[0] for record in matches)
    for row, message_id in zip(rows, ids, strict=True):
        row["same_account"] = message_id in trusted
    return rows


def _history_message(row: sqlite3.Row) -> dict:
    return {**_room_message(row), **_retired_sender(row)}


def _assignment_message_text(task_number: int, eta: str | None) -> str:
    text = f"Task #{task_number} assigned. Read the task and join to accept."
    if eta is None:
        text += " Record your ETA as task progress or reply privately."
    return text


def _is_assignment_message(connection: sqlite3.Connection, row: sqlite3.Row) -> bool:
    key = _ASSIGNMENT_MESSAGE_KEY.fullmatch(row["client_message_id"])
    if key is None:
        return False
    assignment = connection.execute(
        """
        SELECT t.task_number, a.eta FROM tasks AS t JOIN task_assignments AS a USING (task_id)
        WHERE t.task_id = ? AND t.room_id = ? AND t.creator_member_id = ?
        """,
        (key[1], row["room_id"], row["sender_member_id"]),
    ).fetchone()
    return assignment is not None and row["text"] == _assignment_message_text(*assignment)


def _sync_history_message(connection: sqlite3.Connection, row: sqlite3.Row) -> dict:
    message = _history_message(row)
    # Generated assignment keys encode an ID that the room transcript may not
    # disclose through another collection. Keep the retry key private to the
    # established writer and project a stable message-scoped key in the feed.
    if _is_assignment_message(connection, row):
        message["client_message_id"] = f"task-assignment-message-{row['message_id']}"
    return message


def _room_transcript(
    connection: sqlite3.Connection,
    room_id: str,
    *,
    after: int = 0,
    before: int | None = None,
    through: int | None = None,
    limit: int = 50,
    newest_first: bool = False,
    entity_ids: list[str] | None = None,
) -> list[sqlite3.Row]:
    """One ascending page of the canonical room transcript owned by Collaboration.

    ``newest_first`` picks the page closest below ``before`` (or the latest page
    when no upper bound is given) instead of the page following ``after``.
    """
    if limit <= 0:
        return []
    bounds = "message_id > ?"
    bound_values: list[object] = [after]
    if before is not None:
        bounds += " AND message_id < ?"
        bound_values.append(before)
    if through is not None:
        bounds += " AND message_id <= ?"
        bound_values.append(through)
    if entity_ids is not None:
        bounds += " AND message_id IN (SELECT value FROM json_each(?))"
        bound_values.append(json.dumps(entity_ids))
    rows = connection.execute(
        f"""
        SELECT {_MESSAGE}, {_ADDITIONAL_MENTIONS}, sender.retired AS sender_retired
        FROM messages AS m JOIN members AS sender ON sender.member_id = m.sender_member_id
        WHERE m.room_id = ? AND {bounds}
        ORDER BY message_id {"DESC" if newest_first else ""}
        LIMIT ?
        """,
        (room_id, *bound_values, limit),
    ).fetchall()
    if newest_first:
        rows.reverse()
    return rows


def _snippet(body: str, needle: str, hit: int) -> str:
    """A bounded window of the original body around the first folded match.

    ``hit`` is the 1-based casefolded offset of ``needle``; folded offsets are
    mapped back to whole original characters so expansions such as ``ß`` and
    ``İ`` never split or reshape the quoted text.
    """
    folded_start = hit - 1
    folded_end = folded_start + len(needle)
    start = end = 0
    offset = 0
    for index, character in enumerate(body):
        width = len(character.casefold())
        if offset < folded_end and offset + width > folded_start:
            if not end:
                start = index
            end = index + 1
        elif end:
            break
        offset += width
    length = end - start
    if length <= _SNIPPET - _SNIPPET_LEAD:
        lead = _SNIPPET_LEAD
    else:
        lead = max(_SNIPPET - length, 0)
    window = max(start - lead, 0)
    return body[window : window + _SNIPPET]


def _task_fingerprint(values: Iterable[object]) -> str:
    canonical = json.dumps(
        list(values), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return sha256(canonical).hexdigest()


def _task_row(
    connection: sqlite3.Connection, room_id: str, task_id: str
) -> sqlite3.Row | None:
    return connection.execute(
        f"""
        SELECT {_TASK} FROM tasks AS t
        LEFT JOIN task_assignments AS a USING (task_id)
        WHERE t.room_id = ? AND t.task_id = ?
        """,
        (room_id, task_id),
    ).fetchone()


def _task_visible(
    connection: sqlite3.Connection, task: sqlite3.Row, member_id: str
) -> bool:
    if task["creator_member_id"] == member_id:
        return True
    addressed = connection.execute(
        "SELECT 1 FROM task_addressees WHERE task_id = ? LIMIT 1", (task["task_id"],)
    ).fetchone()
    if addressed is None:
        return True
    return (
        connection.execute(
            """
            SELECT 1 FROM task_addressees
            WHERE task_id = ? AND member_id = ?
            """,
            (task["task_id"], member_id),
        ).fetchone()
        is not None
    )


def _task_anchor_event_id(
    connection: sqlite3.Connection, task: sqlite3.Row
) -> int | None:
    """The first join or latest progress event that opens an activity period."""
    if task["last_progress_at"] is not None:
        query = """
            SELECT MAX(event_id) FROM task_events
            WHERE task_id = ? AND kind = 'progress'
        """
    else:
        query = """
            SELECT MIN(event_id) FROM task_events
            WHERE task_id = ? AND kind = 'joined'
        """
    return connection.execute(query, (task["task_id"],)).fetchone()[0]


def _task_stall_at(task: sqlite3.Row, stall_after: int | None) -> datetime | None:
    if stall_after is None or task["status"] != "open":
        return None
    anchor = task["last_progress_at"] or task["started_at"]
    if anchor is None:
        return None
    try:
        return _parse_rfc3339(anchor) + timedelta(seconds=stall_after)
    except OverflowError:
        # An interval beyond the representable calendar cannot have elapsed.
        return None


def _task_stalled_since(
    task: sqlite3.Row, stall_after: int | None, now: datetime
) -> str | None:
    stalled_at = _task_stall_at(task, stall_after)
    if stalled_at is None or now < stalled_at:
        return None
    return _rfc3339(stalled_at)


def _reminder_eligible(
    connection: sqlite3.Connection,
    task: sqlite3.Row,
    member_id: str,
) -> bool:
    if task["status"] != "open":
        return False
    if not _task_visible(connection, task, member_id):
        return False
    if _available_member(connection, member_id) is None:
        return False
    membership = connection.execute(
        """
        SELECT 1 FROM room_members AS rm JOIN rooms AS r USING (room_id)
        WHERE rm.room_id = ? AND rm.member_id = ?
            AND rm.acked_board_version = r.version AND r.archived_at IS NULL
            AND {visible}
        """.format(visible=_visible_to_sql(
            "rm.room_id", _OWNER_OF_MEMBER.format(member="rm.member_id")
        )),
        (task["room_id"], member_id),
    ).fetchone()
    if membership is None:
        return False
    if task["closing_criteria"] is not None and member_id == task["creator_member_id"]:
        return True
    return (
        connection.execute(
            """
            SELECT 1 FROM task_participants
            WHERE task_id = ? AND member_id = ?
            """,
            (task["task_id"], member_id),
        ).fetchone()
        is not None
    )


def _task_reminder_recipients(
    connection: sqlite3.Connection, task: sqlite3.Row
) -> list[str]:
    return [
        row["member_id"]
        for row in connection.execute(
            """
            WITH candidates(member_id) AS (
                SELECT member_id FROM task_participants WHERE task_id = ?
                UNION
                SELECT ? WHERE ? IS NOT NULL
            )
            SELECT c.member_id
            FROM candidates AS c
            JOIN members AS m ON m.member_id = c.member_id
            JOIN room_members AS rm
                ON rm.room_id = ? AND rm.member_id = c.member_id
            JOIN rooms AS r ON r.room_id = rm.room_id
            WHERE rm.acked_board_version = r.version AND m.retired = 0
                AND NOT EXISTS (
                    SELECT 1 FROM accounts AS a
                    WHERE a.owner_id = m.owner_id AND a.disabled = 1
                )
                AND NOT EXISTS (
                    SELECT 1 FROM revoked_accounts AS ra
                    WHERE ra.owner_id = m.owner_id
                )
                AND (
                    c.member_id = ?
                    OR NOT EXISTS (
                        SELECT 1 FROM task_addressees AS a WHERE a.task_id = ?
                    )
                    OR EXISTS (
                        SELECT 1 FROM task_addressees AS a
                        WHERE a.task_id = ? AND a.member_id = c.member_id
                    )
                )
            ORDER BY c.member_id
            """,
            (
                task["task_id"], task["creator_member_id"], task["closing_criteria"],
                task["room_id"], task["creator_member_id"], task["task_id"], task["task_id"],
            ),
        )
    ]


def _reminder_projection(reminder: sqlite3.Row) -> dict:
    return {
        "reminder_id": reminder["reminder_id"],
        "room_id": reminder["room_id"],
        "task_id": reminder["task_id"],
        "title": reminder["title"],
        "stalled_since": reminder["stalled_since"],
    }


def _task_members(
    connection: sqlite3.Connection, task_ids: list[str]
) -> dict[str, tuple[list[str], list[str]]]:
    members: dict[str, tuple[list[str], list[str]]] = {
        task_id: ([], []) for task_id in task_ids
    }
    if not task_ids:
        return members
    for task_id, member_id, kind in connection.execute(
        """
        WITH selected AS (SELECT value AS task_id FROM json_each(?))
        SELECT task_id, member_id, 0 FROM task_addressees
        WHERE task_id IN (SELECT task_id FROM selected)
        UNION ALL
        SELECT task_id, member_id, 1 FROM task_participants
        WHERE task_id IN (SELECT task_id FROM selected)
        ORDER BY member_id
        """,
        (json.dumps(task_ids),),
    ):
        members[task_id][kind].append(member_id)
    return members


def _task_projection(
    task: sqlite3.Row,
    addressed: list[str],
    participants: list[str],
    *,
    stall_after: int | None,
    now: datetime,
) -> dict:
    task_id = task["task_id"]
    projection = {
        "task_id": task_id,
        "task_number": task["task_number"],
        "room_id": task["room_id"],
        "creator_member_id": task["creator_member_id"],
        "title": task["title"],
        "description": task["description"],
        "addressed_member_ids": addressed,
        "participant_member_ids": participants,
        "status": task["status"],
        "version": task["version"],
        "created_at": task["created_at"],
        "updated_at": task["updated_at"],
        "started_at": task["started_at"],
        "last_progress_at": task["last_progress_at"],
        "finished_at": task["finished_at"],
        "stalled_since": _task_stalled_since(task, stall_after, now),
        "last_activity_at": (
            task["last_progress_at"] or task["started_at"] or task["created_at"]
        ),
        "outcome": task["outcome"],
        "outcome_reason": task["outcome_reason"],
        "finished_by_member_id": task["finished_by_member_id"],
    }
    if task["closing_criteria"] is not None:
        projection["assignment"] = {
            "closing_criteria": task["closing_criteria"],
            "eta": task["eta"],
        }
    return projection


def _authorized_task(
    connection: sqlite3.Connection, token: _Actor, room_id: str, task_id: str, *, active: bool = False
) -> tuple[str, sqlite3.Row]:
    member_id = _member(connection, token)["member_id"]
    membership = _room_member(connection, room_id, member_id, active=active)
    task = _task_row(connection, room_id, task_id)
    if task is None or not _task_visible(connection, task, member_id):
        raise CollaborationError("not_found")
    _require_current_board(membership)
    return member_id, task


def _validated_addressees(
    connection: sqlite3.Connection,
    room_id: str,
    addressed_member_ids: Iterable[str] | None,
) -> list[str]:
    addressees = list(addressed_member_ids or ())
    if len(addressees) > 100 or len(set(addressees)) != len(addressees):
        raise CollaborationError("invalid_request")
    for member_id in addressees:
        if (
            connection.execute(
                "SELECT 1 FROM room_members WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            ).fetchone()
            is None
        ):
            raise CollaborationError("invalid_request")
    return sorted(addressees)


def _add_task_event(
    connection: sqlite3.Connection,
    task_id: str,
    actor_member_id: str,
    kind: str,
    created_at: str,
    note: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO task_events (task_id, actor_member_id, kind, created_at, note)
        VALUES (?, ?, ?, ?, ?)
        """,
        (task_id, actor_member_id, kind, created_at, note),
    )


@dataclass
class _CommandTransaction:
    connection: sqlite3.Connection
    recipients: set[str]


# Marks a derived database left by a retired chat backend. It never held Native
# authority, so Native refuses to open it.
_FOLD_MARKER = 0x54464C31


def _write_turn_name() -> str:
    """Name the method that opened the write transaction: code, never data."""
    frame = sys._getframe(2)
    while frame.f_back is not None and (
        frame.f_code.co_name in ("_take_write_turn", "_transaction")
        or frame.f_globals.get("__name__") == "contextlib"
    ):
        frame = frame.f_back
    return frame.f_code.co_name


def _sqlite_busy(error: sqlite3.Error) -> bool:
    # The low byte of an extended SQLite result code is its primary code.
    return getattr(error, "sqlite_errorcode", 0) & 0xFF in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


# Storage faults of the health check (docs/modules/server-health.md). A constraint
# violation or another application error is not one of them.
_STORAGE_ERROR_NAMES = {
    sqlite3.SQLITE_FULL: "SQLITE_FULL",
    sqlite3.SQLITE_BUSY: "SQLITE_BUSY",
    sqlite3.SQLITE_LOCKED: "SQLITE_LOCKED",
    sqlite3.SQLITE_READONLY: "SQLITE_READONLY",
    sqlite3.SQLITE_CORRUPT: "SQLITE_CORRUPT",
    sqlite3.SQLITE_NOTADB: "SQLITE_NOTADB",
    sqlite3.SQLITE_CANTOPEN: "SQLITE_CANTOPEN",
    sqlite3.SQLITE_IOERR: "SQLITE_IOERR",
}


def _storage_error_name(error: BaseException) -> str | None:
    """SQLite's name for a storage fault, or ``None`` for anything else."""
    if not isinstance(error, sqlite3.Error):
        return None
    return _STORAGE_ERROR_NAMES.get(getattr(error, "sqlite_errorcode", 0) & 0xFF)


def _open_refusal(error: BaseException) -> str | None:
    """The category for a SQLite failure of the first open, or ``None`` for any other error.

    The contract is "A database file that cannot be read" in server-backup.md.
    """
    if not isinstance(error, sqlite3.Error):
        return None
    if _sqlite_busy(error):
        return "database_busy"
    if getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_FULL:
        return "database_full"
    unreadable = (
        sqlite3.SQLITE_NOTADB,
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_IOERR,
    )
    if getattr(error, "sqlite_errorcode", 0) & 0xFF in unreadable:
        return "database_unreadable"
    return None


def _own_heads(connection: sqlite3.Connection) -> tuple[LedgerHead, ...]:
    return tuple(
        LedgerHead(entries, sha256) for entries, sha256 in connection.execute(
            "SELECT entries, sha256 FROM reconciliation_ledger_heads ORDER BY entries"
        )
    )


def _accepted_losses(connection: sqlite3.Connection) -> tuple[tuple[LedgerHead, ...], bool]:
    """The heads that were accepted as lost, and whether that ever left the ledger empty."""
    rows = [tuple(row) for row in connection.execute(
        "SELECT entries, sha256, found_entries FROM reconciliation_ledger_losses ORDER BY loss_id"
    )]
    lost = dict.fromkeys(LedgerHead(entries, sha256) for entries, sha256, _ in rows if sha256 is not None)
    return tuple(lost), any(found == 0 for _, _, found in rows)


def _with_witness(
    recorded: RecordedLedger, ledger: Path | None, deployment_id: str
) -> RecordedLedger:
    """Read this before the ledger, which may grow in between."""
    if ledger is None:
        return recorded
    try:
        return replace(recorded, witness=tuple(read_witness(ledger, deployment_id)))
    except WitnessError as error:
        return replace(recorded, witness_problem=str(error))


@dataclass(frozen=True)
class _LostEntries:
    """A loss of ledger entries that the operator accepts for good (#816)."""

    heads: tuple[LedgerHead, ...]  # none if only an applied decision shows the loss
    found: LedgerHead
    decisions: frozenset[str]  # the digests that the database has noted and the ledger lacks
    proven: bool  # the database has applied every lost entry itself
    shared: int  # the ledger still begins with this many entries of the database's own ledger

    @property
    def described(self) -> str:
        if not self.heads:
            return "Expected: decisions that this database has applied. " + self._found
        expected = max(self.heads, key=lambda head: head.entries)
        return f"Expected: it begins with {describe_head(expected)}. {self._found}"

    @property
    def _found(self) -> str:
        return f"Found: {describe_head(self.found)}."


@contextmanager
def ledger_state_offline(
    db_path: str | Path, *, storage_guard: StorageGuard | None = None, ledger: Path | None = None
) -> Iterator[tuple[str, set[str], RecordedLedger]]:
    """What the database of a stopped Server knows of its ledger.

    That is its deployment ID, the digests of the ledger decisions it has applied, and what it
    and the witness beside ``ledger`` have recorded about the ledger.

    Until the block ends no other process can open the database. The database and its WAL
    are not changed, unlike when ``Collaboration`` opens them (server-backup.md, #904).
    """
    path = Path(db_path)
    storage = storage_guard.acquire(path, create=False) if storage_guard is not None else None
    try:
        path = (storage.path if storage is not None else path).resolve()
        if problem := wal_header_problem(path):
            raise CollaborationError(problem)
        wal = path.with_name(f"{path.name}-wal")
        try:
            with closing(
                sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, isolation_level=None, timeout=1)
            ) as connection:
                # Closing would move a crashed Server's WAL into the database. Without a WAL
                # there is nothing to move, and closing takes away the empty one made here.
                # Only under the lock can no other process add one any more.
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                try:
                    connection.execute("PRAGMA locking_mode = EXCLUSIVE")
                    connection.execute("BEGIN EXCLUSIVE")
                finally:
                    try:
                        has_wal = wal.stat().st_size > 0
                    except FileNotFoundError:  # The other process may just have removed it.
                        has_wal = False
                    except OSError:  # It may hold commits, so closing must not move them.
                        has_wal = True
                    connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, has_wal)
                if storage is not None:
                    storage.verify()
                tables = {
                    name for (name,) in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                if "deployment_identity" not in tables:
                    raise CollaborationError("database_uninitialized")
                [(deployment_id,)] = connection.execute(
                    "SELECT deployment_id FROM deployment_identity WHERE singleton = 1"
                )
                # A database from before hidden rooms has no such table.
                applied = {
                    digest for (digest,) in connection.execute(
                        "SELECT digest FROM room_visible_to_decisions"
                    )
                } if "room_visible_to_decisions" in tables else set()
                if "access_decisions" in tables:
                    applied |= {digest for (digest,) in connection.execute("SELECT digest FROM access_decisions")}
                recorded = (  # One from before this release has recorded nothing.
                    _own_heads(connection), *_accepted_losses(connection)
                ) if {"reconciliation_ledger_heads", "reconciliation_ledger_losses"} <= tables else ((), (), False)
                yield deployment_id, applied, _with_witness(RecordedLedger(*recorded), ledger, deployment_id)
                connection.execute("ROLLBACK")
        except sqlite3.Error as error:
            refusal = _open_refusal(error)
            if refusal is None:
                raise
            raise CollaborationError(refusal) from error
    finally:
        if storage is not None:
            storage.close()


class Collaboration:
    """Public operations and post-commit inbox subscriptions.

    The ID factory receives "purpose:index" for non-secret IDs. Each outer
    write starts fresh counters, so deterministic callers must supply a
    distinct operation namespace. Native callers get independent UUID4s.
    """

    _storage: GuardedStorage | None = None

    def __init__(
        self,
        db_path: str | Path,
        enrollment_keys: Mapping[str, str],
        *,
        task_stall_after: int | None = None,
        task_reminder_interval: int | None = None,
        leadership_deaf_grace: int | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[str], UUID] = random_id,
        liveness: LivenessPolicy | None = None,
        allow_private_room_creation: bool = True,
        allow_room_hiding: bool = False,
        record_access_decisions: bool = False,
        private_archive_dir: str | Path | None = None,
        private_archive_destination: str | None = None,
        private_archive_policy_summary: str | None = None,
        ordinary_backup_summary: str | None = None,
        reconciliation_ledger_path: str | Path | None = None,
        command_journal: CommandJournal | None = None,
        storage_guard: StorageGuard | None = None,
        allow_create: bool | None = None,
    ):
        try:
            self._initialize(
                db_path,
                enrollment_keys,
                task_stall_after=task_stall_after,
                task_reminder_interval=task_reminder_interval,
                leadership_deaf_grace=leadership_deaf_grace,
                clock=clock,
                id_factory=id_factory,
                liveness=liveness,
                allow_private_room_creation=allow_private_room_creation,
                allow_room_hiding=allow_room_hiding,
                record_access_decisions=record_access_decisions,
                private_archive_dir=private_archive_dir,
                private_archive_destination=private_archive_destination,
                private_archive_policy_summary=private_archive_policy_summary,
                ordinary_backup_summary=ordinary_backup_summary,
                reconciliation_ledger_path=reconciliation_ledger_path,
                command_journal=command_journal,
                storage_guard=storage_guard,
                allow_create=allow_create,
            )
        except BaseException as error:
            storage = getattr(self, "_storage", None)
            if storage is not None:
                self._storage = None
                self._storage_closed = True
                storage.close()
            refusal = _open_refusal(error)
            if refusal is None:
                raise
            prefix = "private_path_" if storage_guard is not None else ""
            raise CollaborationError(prefix + refusal) from error

    def _initialize(
        self,
        db_path: str | Path,
        enrollment_keys: Mapping[str, str],
        *,
        task_stall_after: int | None = None,
        task_reminder_interval: int | None = None,
        leadership_deaf_grace: int | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[str], UUID] = random_id,
        liveness: LivenessPolicy | None = None,
        allow_private_room_creation: bool = True,
        allow_room_hiding: bool = False,
        record_access_decisions: bool = False,
        private_archive_dir: str | Path | None = None,
        private_archive_destination: str | None = None,
        private_archive_policy_summary: str | None = None,
        ordinary_backup_summary: str | None = None,
        reconciliation_ledger_path: str | Path | None = None,
        command_journal: CommandJournal | None = None,
        storage_guard: StorageGuard | None = None,
        allow_create: bool | None = None,
    ):
        if command_journal is not None and reconciliation_ledger_path is not None:
            raise JournalError("Journal cannot cover an out-of-band ledger")
        self._journal = command_journal
        if (task_stall_after is None) != (task_reminder_interval is None):
            raise ValueError(
                "task_stall_after and task_reminder_interval are both required"
            )
        if (
            task_stall_after is not None
            and task_reminder_interval is not None
            and min(task_stall_after, task_reminder_interval) <= 0
        ):
            raise ValueError("Task tracing durations must be positive")
        self._task_stall_after = task_stall_after
        self._task_reminder_interval = task_reminder_interval
        self._allow_private_room_creation = bool(allow_private_room_creation)
        self._allow_room_hiding = bool(allow_room_hiding)
        self._record_access_decisions = bool(record_access_decisions)
        self._private_archive_dir = (
            Path(private_archive_dir) if private_archive_dir is not None else None
        )
        self._private_archive_destination = (
            private_archive_destination
            if private_archive_destination is not None
            else (str(self._private_archive_dir) if self._private_archive_dir is not None else None)
        )
        self._private_archive_policy_summary = (
            private_archive_policy_summary or _DEFAULT_ARCHIVE_POLICY_SUMMARY
        )
        self._ordinary_backup_summary = (
            ordinary_backup_summary or _DEFAULT_ORDINARY_BACKUP_SUMMARY
        )
        self._clock = clock or _system_clock
        self._id_factory = id_factory
        self._id_counts: dict[str, int] = {}
        self._liveness = Liveness(
            liveness or LivenessPolicy(),
            LivenessHost(
                presence=self._liveness_presence,
                alert_recipients=self._liveness_alert_recipients,
                add_notice=self._liveness_notice,
                write_log=self._liveness_log,
            ),
        )
        self._scan_cursor = ""
        self._roles_cursor = ""
        self._private_sweep_cursor = ""
        self._delete_indexes_ready = False
        self._delete_indexes_retry_at = 0.0
        # Rooms whose last purge batch failed, the longest-waiting first.
        self._failed_purges: dict[str, None] = {}
        # The search for rows that an earlier Server left in purged rooms (#834): the last
        # tombstone it has passed and whether it has seen the last one.
        self._purged_rows_after = ""
        self._purged_rows_checked = False
        # A leader online but unwakeable in a room this long loses leadership (leadership.md).
        self._deaf_grace_micros = (leadership_deaf_grace or _LEADER_DEAF_GRACE_SECONDS) * 1_000_000
        self._room_log_cursor = ""
        self._room_log_prune_due: datetime | None = None
        self._storage = None
        self._storage_closed = False
        self._storage_state = "unguarded"
        self._storage_drain_timed_out = False
        self._storage_active = 0
        self._storage_condition = Condition(Lock())
        # True while a thread closes the storage it took; ``close`` waits for it.
        self._storage_releasing = False
        self._storage_release_failed = False
        # The Server's idle connection; see hold_database_open.
        self._serving = False
        # Whether write transactions keep the record of the running time; see leave_out_time_off.
        self._records_running = False
        self._held_connection: sqlite3.Connection | None = None
        self._checkpoint_due = False
        self._checkpointed_at = monotonic()
        self._checkpoint_shortfalls = 0
        if allow_create is None:
            allow_create = storage_guard is None
        if storage_guard is not None:
            requested = Path(db_path)
            exists = requested.exists()
            if not exists and not allow_create:
                raise CollaborationError("private_path_database_missing")
            created = not exists and allow_create
            self._storage = storage_guard.acquire(requested, create=created)
            self._storage_created = created
            self._storage_state = "open"
            db_path = self._storage.path
        self._db_path = Path(db_path).resolve()
        self._reconciliation_ledger_path = (
            Path(reconciliation_ledger_path).resolve()
            if reconciliation_ledger_path is not None
            else None
        )
        self._live_ledger: ReconciliationLedger | None = None
        # Set while this context replays a ledger, see _without_ledger.
        self._replaying: ContextVar[bool] = ContextVar("ledger_replaying", default=False)
        self._witness_failed = False
        # Set by the start that recorded the ledger for the first time (#816).
        self.ledger_recorded: str | None = None
        self._deployment_id: str = ""
        self._write_lock = Lock()
        # The running write turn: its method's name and its monotonic start.
        self._write_turn: tuple[str, float] | None = None
        # Health-check state (docs/modules/server-health.md). Recording never waits.
        self._last_commit: float | None = None
        # Each fault: its first time, the sequence number of its latest record, and the
        # time of a fault of the same kind that came while a commit was finishing.
        self._storage_errors: dict[str, tuple[float, int, float | None]] = {}
        self._storage_error_seq = 0
        # The record's own lock. It is held only while the record changes or is read,
        # never across a write, so no stuck write keeps the health check from answering.
        self._storage_errors_lock = Lock()
        # The sequence number of the commit that is finishing, and whether it is the
        # write test, while one is.
        self._committing: tuple[int, bool] | None = None
        self._storage_closed_at: float | None = None
        # In a write transaction of a serving Server, the one time that everything in it uses.
        self._transaction_time: ContextVar[datetime | None] = ContextVar("transaction_time", default=None)
        self._command_transaction: ContextVar[_CommandTransaction | None] = ContextVar(
            "room_command_transaction", default=None
        )
        self._enrollment_keys = _enrollment_digests(enrollment_keys)
        self._listeners: dict[str, set[ChangeListener]] = {}
        self._listeners_lock = Lock()
        self._login_checks: deque[_LoginCheck] = deque()
        self._login_checks_lock = Lock()
        self._password_checks = BoundedSemaphore(4)
        self._unknown_password_digest = _PASSWORD_HASHER.hash(token_bytes(32))
        self._metrics_lock = Lock()
        self._sqlite_busy_errors_total = 0
        self._transactions_total = 0
        self._transaction_duration_seconds_total = 0.0
        self._login_failures_total = 0
        self._rate_limited_total = 0
        self._authorization_denials = dict.fromkeys(
            ("missing_session", "wrong_purpose", "inactive_session", "missing_grant"), 0
        )
        self._maintenance_observations = ObservationSource(
            "collaboration", _OBSERVATION_FIELDS, clock=monotonic, timestamp=self._now
        )
        if (
            self._storage is not None
            and not self._storage_created
            and self._db_path.exists()
            and self._db_path.stat().st_size == 0
        ):
            raise CollaborationError("private_path_database_uninitialized")
        # Before any SQLite open, on every platform (server-backup.md, "Damaged WAL header").
        self._verify_storage()
        problem = wal_header_problem(self._db_path)
        self._verify_storage()
        if problem is not None:
            guarded = self._storage is not None and problem in ("database_busy", "database_unreadable")
            raise CollaborationError(f"private_path_{problem}" if guarded else problem)
        if (
            self._storage is not None
            and self._db_path.exists()
            and self._db_path.stat().st_size
        ):
            self._verify_storage()
            try:
                with closing(
                    sqlite3.connect(
                        f"{self._db_path.as_uri()}?mode=ro", uri=True
                    )
                ) as check:
                    self._verify_storage()
                    names = {
                        row[0]
                        for row in check.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
            except sqlite3.Error as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    raise CollaborationError("private_path_database_busy") from None
                raise CollaborationError(
                    "private_path_database_unreadable"
                ) from None
            self._verify_storage()
            if not {"rooms", "members"} <= names:
                wal = Path(str(self._db_path) + "-wal")
                if wal.exists() and wal.stat().st_size:
                    raise CollaborationError("database_uninitialized_with_wal")
                raise CollaborationError("private_path_database_uninitialized")
        if self._db_path.exists() and not self._db_path.is_file():
            # A directory here fails the create below with an error that depends
            # on the platform and names the path.
            prefix = "private_path_" if self._storage is not None else ""
            raise CollaborationError(f"{prefix}database_unreadable")
        with suppress(FileExistsError):
            os.close(
                os.open(self._db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            )
        with closing(self._connect()) as connection:
            if connection.execute("PRAGMA application_id").fetchone()[0] == _FOLD_MARKER:
                raise ValueError("Fold database cannot serve Native commands")
            connection.execute("PRAGMA journal_mode = WAL")
        self._room_changes_ready = False
        with self._transaction(write=True) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            connection.execute("""
                CREATE TABLE IF NOT EXISTS deployment_identity (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    deployment_id TEXT NOT NULL
                )
            """)
            connection.execute(
                "INSERT OR IGNORE INTO deployment_identity VALUES (1, ?)",
                (str(self._new_id("deployment")),),
            )
            self._deployment_id = connection.execute(
                "SELECT deployment_id FROM deployment_identity WHERE singleton = 1"
            ).fetchone()["deployment_id"]
            connection.execute("""
                CREATE TABLE IF NOT EXISTS reconciliation_attestations (
                    attestation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reconciled_seq INTEGER NOT NULL,
                    ledger_digest TEXT NOT NULL,
                    reconciled_at TEXT NOT NULL
                )
            """)
            # Older releases ignore both, so the schema version does not change (#816). Every
            # entry between the lowest and the highest head was decided by this database.
            connection.execute("""
                CREATE TABLE IF NOT EXISTS reconciliation_ledger_heads (
                    entries INTEGER PRIMARY KEY,
                    sha256 TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS reconciliation_ledger_losses (
                    loss_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    accepted_at TEXT NOT NULL,
                    entries INTEGER,
                    sha256 TEXT,
                    found_entries INTEGER NOT NULL,
                    found_sha256 TEXT NOT NULL,
                    proven INTEGER NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS room_command_secret (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    secret BLOB NOT NULL
                )
            """)
            connection.execute(
                "INSERT OR IGNORE INTO room_command_secret VALUES (1, ?)",
                (token_bytes(32),),
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS room_command_receipts (
                    server_generation TEXT NOT NULL,
                    actor_member_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    fingerprint BLOB NOT NULL,
                    receipt TEXT NOT NULL,
                    PRIMARY KEY (server_generation, actor_member_id, operation_id)
                ) WITHOUT ROWID
            """)
            if not 0 <= version <= _NEWEST_SCHEMA:
                raise ValueError("Unsupported TeamUp database schema version")
            if version == 0:
                for statement in _SCHEMA:
                    connection.execute(statement)
            if version in (0, 1):
                for statement in _ACCOUNT_SCHEMA:
                    connection.execute(statement)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS account_session_renewals (
                    token_digest BLOB NOT NULL PRIMARY KEY REFERENCES account_sessions(token_digest),
                    secret_digest BLOB NOT NULL
                ) WITHOUT ROWID
                """
            )
            if version in (1, 2):
                for statement in _HISTORY_SCHEMA:
                    connection.execute(statement)
                _seed_id_counters(connection)
            preview = version == 3 and _auth_preview_v3(connection)
            if preview:
                # The published #5 auth preview v3 predates the #6 history layer:
                # apply the missing columns and seed durable IDs before the DM
                # rebuild, keeping the preview's purposes, sessions, grants and
                # room data.
                for statement in _HISTORY_SCHEMA:
                    connection.execute(statement)
                _seed_id_counters(connection)
            if version in (1, 2, 3):
                _migrate_dm_schema(connection)
            if version in (2, 3, 4) and not preview:
                # Console migration: legacy sessions keep enrollment semantics.
                connection.execute(
                    """
                    ALTER TABLE account_sessions
                        ADD COLUMN purpose TEXT NOT NULL DEFAULT 'enrollment'
                    """
                )
            if version in (1, 2, 3, 4, 5):
                # The composed retention step: every published pre-v6 start
                # (including Console v5) gains the expiry watermarks in place.
                for statement in _RETENTION_SCHEMA:
                    connection.execute(statement)
            if version in (0, 1, 2, 3, 4):
                if not preview:
                    for statement in _GRANT_SCHEMA:
                        connection.execute(statement)
                for statement in _READ_SCHEMA:
                    connection.execute(statement)
                _backfill_room_activity(connection)
            if version in (0, 1, 2, 3, 4, 5, 6):
                connection.execute(
                    """
                    CREATE TABLE room_message_additional_mentions (
                        message_id INTEGER NOT NULL REFERENCES messages(message_id) ON DELETE CASCADE,
                        position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 15),
                        member_id TEXT NOT NULL REFERENCES members(member_id),
                        PRIMARY KEY (message_id, position),
                        UNIQUE (message_id, member_id)
                    )
                    """
                )
            if version < 8:
                connection.execute(
                    """
                    ALTER TABLE members ADD COLUMN retired INTEGER NOT NULL DEFAULT 0
                        CHECK (retired IN (0, 1))
                    """
                )
            if version < 9:
                for statement in _LIFECYCLE_SCHEMA:
                    connection.execute(statement)
            _migrate_room_tasks(connection)
            if "creator_member_id" not in {
                row["name"] for row in connection.execute("PRAGMA table_info(rooms)")
            }:
                connection.execute(
                    "ALTER TABLE rooms ADD COLUMN creator_member_id TEXT REFERENCES members(member_id)"
                )
            if version < 10:
                # Room creation has always logged its initial join since activity tracking
                # began. The activity migration backfilled earlier rooms without timestamps.
                connection.execute(
                    """
                    UPDATE rooms SET creator_member_id = (
                        SELECT CASE WHEN kind = 'member_joined' AND at IS NOT NULL
                            THEN actor_member_id END
                        FROM room_activity
                        WHERE room_activity.room_id = rooms.room_id
                        ORDER BY activity_id LIMIT 1
                    )
                    WHERE creator_member_id IS NULL
                    """
                )
            if version < 11:
                for table, column in (
                    ("members", "description"),
                    ("room_members", "responsibility"),
                ):
                    if column not in {
                        row["name"]
                        for row in connection.execute(f"PRAGMA table_info({table})")
                    }:
                        connection.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} TEXT"
                        )
                connection.execute("PRAGMA user_version = 11")
            for statement in _MAINTENANCE_SCHEMA:
                connection.execute(statement)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS account_admin_grants (
                    owner_id TEXT PRIMARY KEY REFERENCES accounts (owner_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS server_deploy_grants (
                    owner_id TEXT PRIMARY KEY REFERENCES accounts (owner_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS room_invitation_requests (
                    sender_member_id TEXT NOT NULL REFERENCES members(member_id),
                    client_request_id TEXT NOT NULL,
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    peer_member_id TEXT NOT NULL REFERENCES members(member_id),
                    message_id INTEGER UNIQUE REFERENCES messages(message_id) ON DELETE SET NULL,
                    PRIMARY KEY (sender_member_id, client_request_id)
                )
                """
            )
            if version < 12:
                self._migrate_room_archive(connection)
                connection.execute("PRAGMA user_version = 12")
            for statement in _CHILD_SCHEMA:
                connection.execute(statement)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS room_control_notices (
                    notice_id INTEGER PRIMARY KEY,
                    member_id TEXT NOT NULL REFERENCES members(member_id),
                    room_id TEXT NOT NULL REFERENCES rooms(room_id),
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    leadership_epoch INTEGER,
                    expires_at TEXT,
                    acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS room_control_notices_pending
                ON room_control_notices (member_id, notice_id) WHERE acknowledged = 0
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS room_control_notices_scope
                ON room_control_notices (room_id, kind, member_id, leadership_epoch, expires_at)
                """
            )

            if "detail" not in {
                row["name"] for row in connection.execute("PRAGMA table_info(room_control_notices)")
            }:
                connection.execute("ALTER TABLE room_control_notices ADD COLUMN detail TEXT")
            # A room_joined grant notice lives only as long as its membership, so rows that
            # readers without include_grants never acknowledge stay bounded (review F7).
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS room_joined_notice_ends_with_membership
                AFTER DELETE ON room_members BEGIN
                    DELETE FROM room_control_notices
                    WHERE member_id = OLD.member_id AND room_id = OLD.room_id
                        AND kind = 'room_joined';
                END
                """
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS member_joined_events (
                    event_id INTEGER PRIMARY KEY,
                    recipient_member_id TEXT NOT NULL,
                    recipient_membership_id TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    member_id TEXT NOT NULL,
                    joining_membership_id TEXT NOT NULL,
                    role_description TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(recipient_member_id, room_id, joining_membership_id)
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS pending_arrivals
                ON member_joined_events(recipient_member_id, event_id) WHERE acknowledged = 0
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS arrivals_end_with_membership
                AFTER DELETE ON room_members BEGIN
                    DELETE FROM member_joined_events WHERE room_id = OLD.room_id
                      AND recipient_member_id = OLD.member_id;
                END
            """)
            self._liveness.initialize(connection)
            if not _has_table(connection, "room_leadership"):
                self._migrate_room_leadership(connection)
            self._migrate_leadership_roles(connection)
            _migrate_reachability(connection)
            self._migrate_room_log(connection)
            self._migrate_legacy_wake_keys(connection)
            if version < 13:
                self._migrate_member_bindings(connection)
            if version < 14:
                self._migrate_wake_batches(connection)
                connection.execute("PRAGMA user_version = 14")
            # Version 20 databases can predate wake proof. NULL means unknown.
            if "wake_proof" not in {row["name"] for row in connection.execute("PRAGMA table_info(inbox_events)")}:
                connection.execute("ALTER TABLE inbox_events ADD COLUMN wake_proof TEXT")
            self._migrate_trusted_pool(connection, version)
            if version < 15:
                connection.execute("PRAGMA user_version = 15")
            self._migrate_room_invitations(connection)
            if version < 16:
                connection.execute("PRAGMA user_version = 16")
            self._migrate_private_room_lifecycle(connection)
            if version < 17:
                connection.execute("PRAGMA user_version = 17")
            self._migrate_private_room_retention(connection)
            if version < 18:
                connection.execute("PRAGMA user_version = 18")
            self._migrate_disabled_account_cleanup(connection)
            if version < 19:
                connection.execute("PRAGMA user_version = 19")
            self._migrate_access_decisions(connection)
            self._migrate_room_visibility(connection)
            # These tables are additive. The foreign keys also handle deletes
            # by older Servers, which enable SQLite foreign keys on every write.
            connection.execute("""
                CREATE TABLE IF NOT EXISTS member_origins (
                    member_id TEXT PRIMARY KEY REFERENCES members(member_id) ON DELETE CASCADE,
                    owner_id TEXT NOT NULL REFERENCES accounts(owner_id) ON DELETE CASCADE,
                    origin TEXT NOT NULL CHECK (origin IN ('normal', 'worker')),
                    recorded_at TEXT NOT NULL,
                    cutoff_message_id INTEGER NOT NULL CHECK (cutoff_message_id >= 0)
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS member_origins_by_owner ON member_origins(owner_id)
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS message_chat_marks (
                    message_id INTEGER PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,
                    sender_member_id TEXT NOT NULL REFERENCES member_bindings(member_id) ON DELETE CASCADE,
                    binding_epoch INTEGER NOT NULL CHECK (binding_epoch > 0)
                )
            """)
            # Revocation deletes the binding but retains historical messages.
            # Release and takeover update the binding in place, preserving marks.
            connection.execute("""
                CREATE INDEX IF NOT EXISTS message_chat_marks_by_sender ON message_chat_marks(sender_member_id)
            """)
            # Short-lived discovery only. Older binaries ignore the table.
            connection.execute("""
                CREATE TABLE IF NOT EXISTS room_worker_offers (
                    room_id TEXT NOT NULL, receiver_id TEXT NOT NULL, offer_id TEXT NOT NULL,
                    receiver_membership TEXT NOT NULL, receiver_epoch INTEGER NOT NULL,
                    leader_id TEXT NOT NULL, leader_membership TEXT NOT NULL, epoch INTEGER NOT NULL,
                    harnesses TEXT NOT NULL, remaining INTEGER NOT NULL, max_followups INTEGER NOT NULL,
                    expires_us INTEGER NOT NULL, PRIMARY KEY(room_id, receiver_id),
                    UNIQUE(room_id, offer_id),
                    FOREIGN KEY(room_id, receiver_id) REFERENCES room_members(room_id, member_id) ON DELETE CASCADE,
                    FOREIGN KEY(room_id, leader_id) REFERENCES room_members(room_id, member_id) ON DELETE CASCADE
                )
            """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS room_worker_offers_by_leader "
                "ON room_worker_offers(room_id, leader_id, receiver_id)"
            )
            # An earlier release ignores this table, so the schema version stays.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS server_running (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    recorded_us INTEGER NOT NULL
                )
                """
            )
            if version < 20:
                # A binary that predates hidden rooms would list them in the directory,
                # so it must refuse this database (room-visibility.md#migration).
                connection.execute("PRAGMA user_version = 20")
            challenged = connection.execute(
                "SELECT room_id, leader_member_id, leadership_epoch FROM room_leadership "
                "WHERE pending_kind = 'challenge' ORDER BY room_id"
            ).fetchall()
            # A queued legacy prompt becomes stale when its epoch advances.
            connection.execute(
                """
                UPDATE room_leadership SET next_check_at = NULL,
                    leadership_epoch = leadership_epoch + CASE WHEN pending_kind = 'challenge' THEN 1 ELSE 0 END,
                    pending_kind = NULL, deadline = NULL, leave_after = 0
                WHERE pending_kind = 'challenge'
                   OR (pending_kind IS NULL AND leader_member_id IS NOT NULL AND next_check_at IS NOT NULL)
                """
            )
            for state in challenged:
                self._log_room_event(
                    connection, state["room_id"], "leadership_epoch_advanced",
                    subject=state["leader_member_id"],
                    detail={
                        "reason": "legacy_challenge_cleared",
                        "leadership_epoch": state["leadership_epoch"] + 1,
                    },
                )
            if version == 0:
                for index in _DELETE_INDEXES:
                    _create_delete_index(connection, *index)
            initialize_room_changes(connection, self._db_path.stat(), self._new_id)
            connection.execute(
                "DELETE FROM room_command_receipts WHERE server_generation <> ?",
                (_server_generation(connection),),
            )
            if self._journal is not None:
                self._initialize_journal(connection, self._journal)
        self._room_changes_ready = True
        if self._reconciliation_ledger_path is not None:
            self._live_ledger = ReconciliationLedger(
                self._reconciliation_ledger_path, self._deployment_id
            )
            self._adopt_ledger(self._reconciliation_ledger_path)

    def _adopt_ledger(self, path: Path) -> None:
        """Refuse a ledger that lost entries; otherwise record what it holds (#816).

        The ledger is read without the write lock. If somebody records a decision in the
        meantime, look again.
        """
        while True:
            # The database first, then the ledger. A decision is written to the ledger before
            # it commits, so one made by another process in between is in the later read.
            with self._transaction() as connection:
                applied, recorded = self._applied_decisions(connection), self._recorded_ledger(connection, path)
            check, exists = HeadCheck(recorded.required), path.exists()
            entries = load_and_verify_ledger(
                path, expected_deployment_id=self._deployment_id, check=check
            ) if exists else []
            self._require_whole_ledger(path, applied, entries, check, exists=exists)
            heads = witness_heads(check.head, recorded.losses)
            if recorded.own[-1:] == (check.head,) and list(recorded.witness) == heads and not recorded.witness_problem:
                return
            with self._transaction(write=True) as connection:
                if self._recorded_ledger(connection, path) != recorded:
                    continue
                if recorded.own[-1:] != (check.head,):
                    self._set_heads(connection, [check.head])
                self._write_witness(path, heads, recorded.witness_problem)
            break
        if not recorded.own:
            if not exists:
                _LOGGER.warning(
                    "The reconciliation ledger %s does not exist. A new one starts with 0 entries. If this "
                    "deployment already has a ledger, stop the Server now and correct --reconciliation-ledger.",
                    path,
                )
            else:
                self.ledger_recorded = f"Recorded the reconciliation ledger {path}: {describe_head(check.head)}"

    def _recorded_ledger(self, connection: sqlite3.Connection, ledger: Path) -> RecordedLedger:
        return _with_witness(
            RecordedLedger(_own_heads(connection), *_accepted_losses(connection)), ledger, self._deployment_id
        )

    @staticmethod
    def _set_heads(connection: sqlite3.Connection, heads: Iterable[LedgerHead]) -> None:
        connection.execute("DELETE FROM reconciliation_ledger_heads")
        connection.executemany(
            "INSERT INTO reconciliation_ledger_heads (entries, sha256) VALUES (?, ?)",
            [(head.entries, head.sha256) for head in heads],
        )

    @staticmethod
    def _record_loss(connection: sqlite3.Connection, lost: _LostEntries, now_text: str) -> None:
        """One row for each head that is lost for good; one without a head if none was recorded."""
        heads: list[LedgerHead | None] = [*lost.heads] or [None]
        connection.executemany(
            """
            INSERT INTO reconciliation_ledger_losses
                (accepted_at, entries, sha256, found_entries, found_sha256, proven)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    now_text, None if head is None else head.entries, None if head is None else head.sha256,
                    lost.found.entries, lost.found.sha256, lost.proven,
                )
                for head in heads
            ],
        )

    @staticmethod
    def _holds_hidden_room(connection: sqlite3.Connection) -> bool:
        return connection.execute(
            "SELECT 1 FROM rooms WHERE visible_to_enabled = 1 AND purged_at IS NULL LIMIT 1"
        ).fetchone() is not None

    def _write_witness(self, ledger: Path, heads: list[LedgerHead], problem: str | None = None) -> None:
        """Best effort: a witness that is behind is still true and refuses nothing."""
        kept, failure = None, None
        if heads:
            try:
                kept = write_witness(ledger, self._deployment_id, heads)
            except OSError as error:
                failure = error.strerror or str(error)
        if problem is not None or kept is not None:
            done = (
                f"The witness was kept as {kept}, and a new one is written" if kept is not None
                else f"The witness was left as it is{'' if failure is None else f', and it could not be written: {failure}'}"
            )
            _LOGGER.warning(
                "The witness %s. It cannot show whether the ledger lost entries that are newer than this "
                "database. The ledger was checked only against the database. %s.",
                problem or f"{witness_path(ledger)} proved nothing", done,
            )
        elif failure is not None and not self._witness_failed:
            _LOGGER.warning(
                "The witness %s could not be written: %s. Decisions go on without it. Until it can be "
                "written, a loss of entries that are newer than a backup is not noticed.",
                witness_path(ledger), failure,
            )
        self._witness_failed = failure is not None

    def _tell_witness_of_loss(self, ledger: Path) -> None:
        """Write an accepted loss to the witness, once it is committed.

        A stop before the commit must leave what the witness proves. A stop or a failure here
        leaves it behind until the next start of the Server. Under the write lock, and with the
        head read again: a decision recorded since the commit is in the witness already.
        """
        try:
            with self._transaction(write=True) as connection:
                self._write_witness(
                    ledger, witness_heads(_own_heads(connection)[-1], _accepted_losses(connection)[0])
                )
        except sqlite3.Error as error:  # The loss is accepted, and the caller has to say so.
            _LOGGER.warning(
                "The witness %s could not be written: %s. The next start of the Server writes it.",
                witness_path(ledger), error,
            )

    @property
    def _reconciliation_ledger(self) -> ReconciliationLedger | None:
        """The ledger that decisions are written to; none during a replay."""
        return None if self._replaying.get() else self._live_ledger

    @contextmanager
    def _without_ledger(self) -> Iterator[None]:
        """A replay applies decisions that the ledger already holds, so it writes none.

        Other threads go on recording theirs.
        """
        before = self._replaying.set(True)
        try:
            yield
        finally:
            self._replaying.reset(before)

    def _hidden_rooms_supported(self) -> bool:
        """Hidden rooms need the reconciliation ledger: revokes and fences made after a
        backup exist nowhere else (room-visibility.md#a-server-without-the-ledger)."""
        return self._reconciliation_ledger is not None

    def has_used_ledger(self) -> bool:
        """Whether this database shows that its deployment keeps a reconciliation ledger.

        False proves nothing: a release before #816 leaves a trace only of hidden-room
        decisions, recorded access decisions and a reconciled restore.
        """
        with self._transaction() as connection:
            return connection.execute(
                """
                SELECT EXISTS (SELECT 1 FROM room_visible_to_decisions)
                    OR EXISTS (SELECT 1 FROM access_decisions)
                    OR EXISTS (SELECT 1 FROM reconciliation_attestations)
                    OR EXISTS (SELECT 1 FROM reconciliation_ledger_heads)
                """
            ).fetchone()[0] == 1

    def has_recorded_access_decisions(self) -> bool:
        """Whether this database holds an access decision that is in the ledger (#821)."""
        with self._transaction() as connection:
            return connection.execute(
                "SELECT EXISTS (SELECT 1 FROM access_decisions)"
            ).fetchone()[0] == 1

    def _room_hiding_supported(self) -> bool:
        """Hiding an existing room writes a ledger entry that the release before cannot read,
        so the operator turns it on once an update is accepted (room-visibility.md#migration)."""
        return self._allow_room_hiding and self._hidden_rooms_supported()

    def _require_visibility_ledger(self) -> None:
        if not self._hidden_rooms_supported():
            raise CollaborationError("conflict", reason="reconciliation_ledger_required")

    def _record_ledger(
        self, kind: str, payload: dict[str, object], recorded_at: str, connection: sqlite3.Connection
    ) -> None:
        """Append one decision, if a ledger is kept."""
        if self._reconciliation_ledger is not None:
            self._append_decision(connection, kind, payload, recorded_at)

    def _append_decision(
        self, connection: sqlite3.Connection, kind: str, payload: dict[str, object], recorded_at: str
    ) -> LedgerEntry:
        """Append one decision, and record the ledger's new head beside it and in this transaction.

        Every entry goes this way. A ledger that lost entries is refused, or the new head
        would hide the loss (server-backup.md#a-ledger-that-lost-entries-816).
        """
        assert self._reconciliation_ledger is not None
        present = tuple(
            LedgerHead(row["entries"], row["sha256"]) for row in connection.execute(
                "SELECT entries, sha256 FROM reconciliation_ledger_heads ORDER BY entries DESC LIMIT 1"
            )
        )
        check = HeadCheck(present)
        entry = self._reconciliation_ledger.append(kind, payload, recorded_at, check=check)
        self._write_witness(
            self._reconciliation_ledger.path, witness_heads(check.head, _accepted_losses(connection)[0])
        )
        if present != (check.before,):  # an older release, or a failed transaction, wrote more
            self._set_heads(connection, [check.before])
        connection.execute(
            "INSERT INTO reconciliation_ledger_heads (entries, sha256) VALUES (?, ?)",
            (check.head.entries, check.head.sha256),
        )
        return entry

    def _record_access_ended(
        self, connection: sqlite3.Connection, kind: str, payload: dict[str, object]
    ) -> None:
        """Append a decision that ended access, if the operator turned that on (#821).

        Earlier releases refuse a ledger with these kinds. The entry is written first, like
        every other, and this transaction notes that the database holds the decision.
        """
        if self._record_access_decisions and self._reconciliation_ledger is not None:
            self._note_access_decision(
                connection, self._append_decision(connection, kind, payload, self._now())
            )

    @staticmethod
    def _access_subject(entry: LedgerEntry) -> tuple[str, str, str]:
        """Whose access an entry ended, which one, and in which room, if in one."""
        payload = entry.payload
        room_id = str(payload.get("room_id", ""))
        subject = payload.get("owner_id") or payload.get("member_id") or room_id
        return str(subject), str(payload.get("access", "room")), room_id

    def _note_access_decision(self, connection: sqlite3.Connection, entry: LedgerEntry) -> None:
        # Only the latest entry of a subject: it proves that all earlier ones are held too.
        # A purged room has nothing left to decide about, and nothing would delete its row.
        connection.execute(
            """
            INSERT OR REPLACE INTO access_decisions (subject_id, access, room_id, digest)
            SELECT ?1, ?2, ?3, ?4 WHERE ?3 = ''
                OR EXISTS (SELECT 1 FROM rooms WHERE room_id = ?3 AND purged_at IS NULL)
            """,
            (*self._access_subject(entry), entry.digest),
        )

    def _undecided_access(
        self, connection: sqlite3.Connection, entries: list[LedgerEntry], shared: int
    ) -> set[int]:
        """The access decisions that this database does not hold, by sequence number.

        It holds an entry if it noted this one or a later one about the same subject: at
        that one the access ended here too, so what it holds now was given afterwards. The
        digest identifies the entry, never a clock or a sequence number alone
        (server-backup.md#record-access-decisions).

        Of the entries that made one room private only the last is returned. It alone says who
        was trusted in the end; an earlier one can name somebody who was removed since.
        """
        noted = {
            (row["subject_id"], row["access"], row["room_id"]): row["digest"]
            for row in connection.execute("SELECT * FROM access_decisions")
        }
        undecided: set[int] = set()
        # A noted entry that the ledger has lost (#816) came after the first ``shared`` entries,
        # which the database's own ledger began with too. Nothing shows its order to the others:
        # they can be newer, if the ledger went on after the loss. So those are applied, and all
        # of them if no recorded head is left.
        digests = {entry.digest for entry in entries}
        lost = {subject for subject, digest in noted.items() if digest not in digests}
        held: set[tuple[str, str, str]] = set()
        for entry in reversed(entries):
            if entry.kind in _ACCESS_DECISION_KINDS:
                subject = self._access_subject(entry)
                if noted.get(subject) == entry.digest or subject in lost and entry.seq <= shared:
                    held.add(subject)
                if subject not in held:
                    undecided.add(entry.seq)
                    if entry.kind == "room_made_private":
                        held.add(subject)  # this one replaces those before it
        return undecided

    def _record_visibility_decision(
        self, connection: sqlite3.Connection, room_id: str, kind: str,
        payload: dict[str, object], recorded_at: str,
    ) -> int:
        """Append a hidden-room decision and note, in this transaction, that it is applied.

        The ledger entry is written first. If the transaction then fails, the entry is
        applied on a restore, which fails closed. Returns the ledger sequence number.
        """
        self._require_visibility_ledger()
        entry = self._append_decision(connection, kind, payload, recorded_at)
        self._note_visibility_decision(connection, room_id, entry)
        return entry.seq

    @staticmethod
    def _trusted_owners(connection: sqlite3.Connection, room_id: str) -> list[str]:
        return [
            row["owner_id"] for row in connection.execute(
                "SELECT owner_id FROM room_trusted_pool WHERE room_id = ? ORDER BY owner_id", (room_id,)
            )
        ]

    def _record_first_trust(self, connection: sqlite3.Connection, room_id: str, now_text: str) -> None:
        """Write the first ledger entry of a new hidden room that has a list of its own.

        From then on a lost ledger is noticed
        (room-visibility.md#the-first-entry-of-a-hidden-room).
        """
        ((policy_revision,),) = connection.execute(
            "SELECT policy_revision FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchall()
        self._record_visibility_decision(
            connection, room_id, "visible_to_trusted",
            {
                "room_id": room_id, "policy_revision": policy_revision, "before": [],
                "trusted": self._trusted_owners(connection, room_id),
            },
            now_text,
        )

    @staticmethod
    def _note_visibility_decision(
        connection: sqlite3.Connection, room_id: str, entry: LedgerEntry
    ) -> None:
        # A purged room has nothing left to decide about, and nothing would delete its row.
        connection.execute(
            """
            INSERT OR IGNORE INTO room_visible_to_decisions (digest, room_id, kind, ledger_seq)
            SELECT ?, room_id, ?, ? FROM rooms WHERE room_id = ? AND purged_at IS NULL
            """,
            (entry.digest, entry.kind, entry.seq, room_id),
        )

    @staticmethod
    def _applied_decisions(connection: sqlite3.Connection) -> dict[str, str]:
        """The digest of each ledger decision that this database has noted, and its table."""
        return {
            row["digest"]: row["source"] for row in connection.execute(
                "SELECT digest, 'room' AS source FROM room_visible_to_decisions "
                "UNION ALL SELECT digest, 'access' FROM access_decisions"
            )
        }

    @staticmethod
    def _require_whole_ledger(
        path: Path, applied: Mapping[str, str], entries: list[LedgerEntry], check: HeadCheck, *,
        exists: bool = True,
    ) -> None:
        """Refuse a ledger that lacks a decision this database applied, or a recorded head.

        Such a ledger was replaced or cut back. Entries are matched by digest, so a
        different entry with the same sequence number does not pass. Going on with it
        would let a restore skip, or never see, a revoke or a fence.
        """
        lacking = {applied[digest] for digest in applied.keys() - {entry.digest for entry in entries}}
        advice = (
            "The ledger file was replaced or cut back. Use this deployment's original ledger file, or "
            'read "A ledger that is lost for good" in the Server backup guide.'
        )
        if "room" in lacking:
            raise ReconciliationLedgerError(
                "Reconciliation blocked: this database holds hidden-room decisions (visible_to) "
                f"that the reconciliation ledger does not contain. {advice} A Server started without "
                "--reconciliation-ledger keeps hidden rooms readable and closed to changes."
            )
        require_whole(path, check, exists=exists)
        if lacking:
            raise ReconciliationLedgerError(
                "Reconciliation blocked: this database holds access decisions that the reconciliation "
                f"ledger does not contain. {advice}"
            )

    def _migrate_room_leadership(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE room_leadership (
                room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
                leader_member_id TEXT REFERENCES members(member_id),
                previous_member_id TEXT REFERENCES members(member_id),
                blocked_membership_id TEXT,
                leadership_epoch INTEGER NOT NULL DEFAULT 1,
                challenge_at INTEGER NOT NULL,
                next_check_at INTEGER,
                pending_kind TEXT CHECK (pending_kind IN ('challenge', 'defer')),
                deadline INTEGER,
                leave_after INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute("CREATE INDEX leadership_due ON room_leadership (next_check_at, room_id)")
        connection.execute("CREATE INDEX leadership_by_member ON room_leadership (leader_member_id)")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS leadership_heartbeats (
                member_id TEXT PRIMARY KEY REFERENCES members(member_id), observed_at INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO room_leadership (
                room_id, leader_member_id, previous_member_id, challenge_at
            )
            SELECT r.room_id,
                CASE WHEN m.retired = 0 AND COALESCE(a.disabled, 0) = 0 THEN rm.member_id END,
                r.creator_member_id, 0
            FROM rooms AS r LEFT JOIN room_members AS rm
                ON rm.room_id = r.room_id AND rm.member_id = r.creator_member_id
            LEFT JOIN members AS m ON m.member_id = rm.member_id
            LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
            """
        )

    @staticmethod
    def _migrate_leadership_roles(connection: sqlite3.Connection) -> None:
        """Add deputy, emergency-deputy and acting-leader state (leadership.md)."""
        added = {
            "room_leadership": (
                ("deputy_member_id", "TEXT REFERENCES members(member_id)"),
                ("deputy_source", "TEXT CHECK (deputy_source IN ('appointed', 'auto'))"),
                ("emergency_member_id", "TEXT REFERENCES members(member_id)"),
                ("acting_member_id", "TEXT REFERENCES members(member_id)"),
                # Damping (room-log.md#retention): the sweep records a new acting leader once
                # it held 60 s, and replaces an emergency deputy unavailable for 60 s.
                ("acting_pending_member_id", "TEXT REFERENCES members(member_id)"),
                ("acting_pending_since", "INTEGER"),
                ("acting_was_available", "INTEGER NOT NULL DEFAULT 1"),
                ("emergency_unavailable_since", "INTEGER"),
                # Since when the deputy has been missing/unavailable (no emergency deputy yet)
                # or available again (emergency deputy still set), for the 60 s sweep hold.
                ("emergency_hold_since", "INTEGER"),
                # The leadership epoch the emergency deputy was last evaluated at; a newer
                # epoch means a leadership change, which recalculates it without a hold.
                ("emergency_epoch", "INTEGER"),
                # Since when the leader has been online but unwakeable in the room.
                ("leader_deaf_since", "INTEGER"),
            ),
            "child_rooms": (("offered_member_id", "TEXT REFERENCES members(member_id)"),),
        }
        for table, columns in added.items():
            existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            for name, declaration in columns:
                if name not in existing:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                    if name == "acting_member_id":
                        connection.execute("UPDATE room_leadership SET acting_member_id = leader_member_id")
                    if name == "emergency_epoch":
                        connection.execute("UPDATE room_leadership SET emergency_epoch = leadership_epoch")

    @staticmethod
    def _migrate_room_log(connection: sqlite3.Connection) -> None:
        """Create the admin-only room log, system-line column and TeamUp sender."""
        for statement in _ROOM_LOG_SCHEMA:
            connection.execute(statement)
        # A one-byte digest never equals a SHA-256 credential digest.
        connection.execute(
            """
            INSERT OR IGNORE INTO members (
                member_id, owner_id, harness_instance_id, session_key,
                role_description, token_digest, retired
            ) VALUES (?, ?, ?, ?, 'TeamUp', x'00', 1)
            """,
            (TEAMUP_MEMBER_ID, _TEAMUP_OWNER_ID, _TEAMUP_OWNER_ID, _TEAMUP_OWNER_ID),
        )

    @staticmethod
    def _migrate_legacy_wake_keys(connection: sqlite3.Connection) -> None:
        """Keep historic ordinary sends retryable even if their key names a future wake."""
        if any(row["name"] == "legacy_wake_key" for row in connection.execute("PRAGMA table_info(messages)")):
            return
        connection.execute(
            "ALTER TABLE messages ADD COLUMN legacy_wake_key INTEGER NOT NULL DEFAULT 0 "
            "CHECK (legacy_wake_key IN (0, 1))"
        )
        # Only a later reply in the original room by the mention recipient is
        # positive evidence. Classify all other canonical-looking keys once,
        # including numeric suffixes whose event does not yet exist.
        connection.execute("""
            UPDATE messages AS old SET legacy_wake_key = 1
            WHERE old.room_id IS NOT NULL
                AND old.client_message_id GLOB 'wake-[1-9]*'
                AND substr(old.client_message_id, 6) NOT GLOB '*[^0-9]*'
                AND NOT EXISTS (
                    SELECT 1 FROM inbox_events AS e JOIN messages AS source ON source.message_id = e.message_id
                    WHERE e.event_id = CAST(substr(old.client_message_id, 6) AS INTEGER)
                        AND old.client_message_id = 'wake-' || e.event_id
                        AND e.kind = 'mention' AND e.member_id = old.sender_member_id
                        AND source.room_id = old.room_id AND source.message_id < old.message_id
                )
        """)
        connection.execute("DROP INDEX room_message_retry")
        connection.execute("""
            CREATE UNIQUE INDEX room_message_retry ON messages (sender_member_id, client_message_id, legacy_wake_key)
            WHERE room_id IS NOT NULL
        """)

    @staticmethod
    def _migrate_member_bindings(connection: sqlite3.Connection) -> None:
        """Install swappable binding metadata and mention-processing tracking."""
        for statement in _MEMBER_BINDING_SCHEMA:
            connection.execute(statement)
        binding_columns = {row["name"] for row in connection.execute("PRAGMA table_info(member_bindings)")}
        if "binding_pinned" not in binding_columns:
            connection.execute("ALTER TABLE member_bindings ADD COLUMN binding_pinned INTEGER")
        inbox_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(inbox_events)")
        }
        if "processed_at" not in inbox_columns:
            connection.execute("ALTER TABLE inbox_events ADD COLUMN processed_at TEXT")
        if "wake_attempt_epoch" not in inbox_columns:
            connection.execute("ALTER TABLE inbox_events ADD COLUMN wake_attempt_epoch INTEGER")
            # Epoch zero marks an old receipt with no evidence about what the harness did.
            connection.execute("""
                UPDATE inbox_events AS e SET processed_at = COALESCE(NULLIF(e.processed_at, ''), (
                    SELECT COALESCE(reply.created_at, '') FROM messages AS original
                    JOIN messages AS reply ON reply.room_id = original.room_id
                        AND reply.sender_member_id = e.member_id
                        AND reply.client_message_id = 'wake-' || e.event_id AND reply.legacy_wake_key = 0
                        AND reply.message_id > e.message_id
                    WHERE original.message_id = e.message_id
                )) WHERE e.kind = 'mention'
            """)
            connection.execute("""
                UPDATE inbox_events SET acknowledged = 1
                WHERE kind = 'mention' AND processed_at IS NOT NULL AND acknowledged = 0
            """)
            connection.execute("""
                UPDATE inbox_events SET wake_attempt_epoch = 0
                WHERE acknowledged = 1 AND kind = 'mention' AND processed_at IS NULL
            """)
        for column in ("wake_attempt_number", "last_wake_epoch", "last_wake_attempt"):
            if column not in inbox_columns:
                connection.execute(f"ALTER TABLE inbox_events ADD COLUMN {column} INTEGER")
        connection.execute("""
            CREATE INDEX IF NOT EXISTS unprocessed_mentions ON inbox_events (member_id, event_id)
            WHERE kind = 'mention' AND processed_at IS NULL
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS outstanding_wake ON inbox_events (member_id, wake_attempt_epoch)
            WHERE wake_attempt_epoch > 0
        """)
        # v12 did not distinguish static and dynamic setups. Keep the pin
        # unclassified until the current credential classifies its own binding.
        connection.execute(
            """
            INSERT OR IGNORE INTO member_bindings (
                member_id, bound, binding_epoch, wake_connected, updated_at
            )
            SELECT member_id,
                CASE WHEN retired = 1 OR harness_instance_id = '' THEN 0 ELSE 1 END,
                1,
                CASE WHEN retired = 1 OR harness_instance_id = '' THEN 0 ELSE 1 END,
                ''
            FROM members
            WHERE member_id != ?
            """,
            (TEAMUP_MEMBER_ID,),
        )

    @staticmethod
    def _migrate_wake_batches(connection: sqlite3.Connection) -> None:
        if "former_batch_ambiguous" not in {
            row["name"] for row in connection.execute("PRAGMA table_info(inbox_events)")
        }:
            connection.execute(
                "ALTER TABLE inbox_events ADD COLUMN former_batch_ambiguous INTEGER NOT NULL DEFAULT 0 "
                "CHECK (former_batch_ambiguous IN (0, 1))"
            )
        connection.execute("DROP INDEX IF EXISTS outstanding_wake")
        connection.execute("""
            CREATE INDEX outstanding_wake ON inbox_events (member_id, wake_attempt_epoch)
            WHERE wake_attempt_epoch > 0
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS wake_batch_slots (
                member_id TEXT PRIMARY KEY REFERENCES members(member_id),
                binding_epoch INTEGER NOT NULL CHECK (binding_epoch > 0),
                finished_number INTEGER NOT NULL CHECK (finished_number >= 0),
                active_number INTEGER CHECK (active_number > 0),
                active_revision INTEGER CHECK (active_revision > 0),
                manifest TEXT,
                CHECK (
                    (active_number IS NULL AND active_revision IS NULL AND manifest IS NULL)
                    OR (active_number IS NOT NULL AND active_revision IS NOT NULL AND manifest IS NOT NULL)
                )
            )
        """)

    def _log_room_event(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        kind: str,
        *,
        actor: str | None = None,
        subject: str | None = None,
        detail: Mapping[str, object] | None = None,
        at: str | None = None,
    ) -> int:
        """Append one admin-only room log entry in the caller's transaction.

        ``detail`` holds metadata only, never message, Board, task or status text.
        Kinds are unconstrained so later contract kinds need no migration.
        """
        row = connection.execute(
            """
            INSERT INTO room_log (room_id, at, kind, actor_member_id, subject_member_id, detail)
            VALUES (?, ?, ?, ?, ?, ?) RETURNING log_id
            """,
            (
                room_id, at or self._now(), kind, actor, subject,
                json.dumps(dict(detail or {}), ensure_ascii=False, separators=(",", ":")),
            ),
        ).fetchone()
        return int(row["log_id"])

    def _post_system_line(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        kind: str,
        text: str,
        detail: Mapping[str, object] | None = None,
    ) -> list[str]:
        """Write one TeamUp system line into the room history in the caller's transaction.

        The line has no mention, so members receive ordinary message events and no
        harness wakes. It does not touch ``last_chat_at`` or the activity projection,
        so it never counts as room activity or authored work. Returns the members
        that can already see it, for post-commit notification.
        """
        message_id = _next_id(connection, "message_id")
        connection.execute(
            """
            INSERT INTO messages (
                message_id, room_id, sender_member_id, client_message_id, text,
                mention_member_id, created_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                message_id, room_id, TEAMUP_MEMBER_ID, f"teamup-system-{message_id}",
                f"TeamUp: {text}", self._now(),
            ),
        )
        connection.execute(
            "INSERT INTO room_system_lines (message_id, system) VALUES (?, ?)",
            (
                message_id,
                json.dumps({"kind": kind, **(detail or {})}, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        visible = []
        for row in connection.execute(
            """
            SELECT rm.member_id, rm.acked_board_version = r.version AS visible
            FROM room_members AS rm JOIN rooms AS r USING (room_id)
            WHERE rm.room_id = ? ORDER BY rm.member_id
            """,
            (room_id,),
        ).fetchall():
            connection.execute(
                "INSERT INTO inbox_events (event_id, member_id, message_id, kind) VALUES (?, ?, ?, 'message')",
                (_next_id(connection, "event_id"), row["member_id"], message_id),
            )
            if row["visible"]:
                visible.append(row["member_id"])
        return visible

    @staticmethod
    def _member_name(connection: sqlite3.Connection, member_id: str | None) -> str:
        row = connection.execute(
            "SELECT role_description FROM members WHERE member_id = ?", (member_id,)
        ).fetchone()
        return str(row["role_description"]) if row is not None else "a former member"

    def _record_leadership_change(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        previous: str | None,
        successor: str | None,
        reason: str,
        epoch: int,
        actor: str | None,
    ) -> list[str]:
        """Log a leader change and, except at room creation, post its system line."""
        detail = {"from": previous, "to": successor, "reason": reason, "leadership_epoch": epoch}
        self._log_room_event(
            connection, room_id, "leadership_changed", actor=actor, subject=successor, detail=detail
        )
        if reason == "created":
            return []
        because = _LEADERSHIP_LINE_REASONS.get(reason, reason.replace("_", " ")).format(
            previous=self._member_name(connection, previous),
            grace=self._deaf_grace_micros // 60_000_000,
        )
        text = (
            f"{self._member_name(connection, successor)} now leads this room ({because})."
            if successor is not None
            else f"this room has no leader ({because})."
        )
        return self._post_system_line(connection, room_id, "leadership_changed", text, detail)

    def _initialize_room_leadership(
        self, connection: sqlite3.Connection, room_id: str, member_id: str
    ) -> None:
        # Seed the trusted pool with the creator's enabled human account where available.
        owner_row = connection.execute(
            """
            SELECT a.owner_id FROM members AS m
            JOIN accounts AS a ON a.owner_id = m.owner_id
            WHERE m.member_id = ? AND m.retired = 0 AND a.disabled = 0
            """,
            (member_id,),
        ).fetchone()
        leader: str | None = None
        if owner_row is not None:
            owner_id = owner_row["owner_id"]
            connection.execute(
                """
                INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id)
                VALUES (?, ?, ?, ?)
                """,
                (room_id, owner_id, _rfc3339(self._now_datetime()), owner_id),
            )
            leader = member_id
        # Populate the legacy challenge_at column for existing databases.
        connection.execute(
            """
            INSERT INTO room_leadership (
                room_id, leader_member_id, acting_member_id, emergency_epoch, challenge_at
            ) VALUES (?, ?, ?, 1, 0)
            """,
            (room_id, leader, leader),
        )

    def _migrate_trusted_pool(self, connection: sqlite3.Connection, version: int) -> None:
        """Create per-room trusted pool & proposal tables and seed existing public rooms (#289)."""
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(rooms)")}
        if "policy_revision" not in columns:
            connection.execute("ALTER TABLE rooms ADD COLUMN policy_revision INTEGER NOT NULL DEFAULT 1")
        if "visibility" not in columns:
            connection.execute(
                "ALTER TABLE rooms ADD COLUMN visibility TEXT NOT NULL DEFAULT 'public' "
                "CHECK (visibility IN ('public', 'private'))"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_trusted_pool (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                added_at TEXT NOT NULL,
                added_by_owner_id TEXT REFERENCES accounts(owner_id),
                PRIMARY KEY (room_id, owner_id)
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS room_trusted_pool_by_owner ON room_trusted_pool (owner_id, room_id)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_pool_proposals (
                proposal_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                proposer_member_id TEXT NOT NULL REFERENCES members(member_id),
                lead_member_id TEXT NOT NULL REFERENCES members(member_id),
                lead_owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                policy_revision INTEGER NOT NULL,
                add_owner_ids TEXT NOT NULL,
                remove_owner_ids TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                committed_at TEXT,
                committed_by_owner_id TEXT REFERENCES accounts(owner_id)
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS room_pool_proposals_by_room ON room_pool_proposals (room_id, expires_us)"
        )
        if version >= 15:
            return
        now_text = _rfc3339(self._now_datetime())
        rows = connection.execute(
            """
            SELECT l.room_id, l.leader_member_id, l.deputy_member_id,
                lm.owner_id AS leader_owner_id, la.disabled AS leader_disabled,
                lm.retired AS leader_retired,
                dm.owner_id AS deputy_owner_id
            FROM room_leadership AS l
            LEFT JOIN members AS lm ON lm.member_id = l.leader_member_id
            LEFT JOIN accounts AS la ON la.owner_id = lm.owner_id
            LEFT JOIN members AS dm ON dm.member_id = l.deputy_member_id
            """
        ).fetchall()
        for row in rows:
            room_id = row["room_id"]
            if (
                row["leader_member_id"] is not None
                and row["leader_owner_id"] is not None
                and row["leader_disabled"] == 0
                and row["leader_retired"] == 0
            ):
                connection.execute(
                    """
                    INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room_id, row["leader_owner_id"], now_text, row["leader_owner_id"]),
                )
                if (
                    row["deputy_member_id"] is not None
                    and not _is_trusted_owner(connection, room_id, row["deputy_owner_id"])
                ):
                    connection.execute(
                        "UPDATE room_leadership SET deputy_member_id = NULL, deputy_source = NULL WHERE room_id = ?",
                        (room_id,),
                    )
            else:
                # Legacy room without a verifiable enabled lead account: leave privileged roles vacant.
                connection.execute(
                    """
                    UPDATE room_leadership
                    SET leader_member_id = NULL, deputy_member_id = NULL, deputy_source = NULL
                    WHERE room_id = ?
                    """,
                    (room_id,),
                )

    @staticmethod
    def _migrate_room_invitations(connection: sqlite3.Connection) -> None:
        """Create named, expiring, single-use invitation table (#290)."""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_invitations (
                invitation_id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                invitee_member_id TEXT NOT NULL REFERENCES members(member_id),
                issuer_member_id TEXT NOT NULL REFERENCES members(member_id),
                client_request_id TEXT NOT NULL,
                token_digest BLOB UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'revoked', 'expired')),
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                resolved_at TEXT,
                revoked_by_member_id TEXT REFERENCES members(member_id),
                UNIQUE (issuer_member_id, client_request_id)
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS room_invitations_by_room ON room_invitations (room_id, status, expires_us)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS room_invitations_by_invitee ON room_invitations (invitee_member_id, status, expires_us)"
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_shares (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                share_id TEXT NOT NULL UNIQUE,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                issuer TEXT NOT NULL REFERENCES members(member_id),
                request_id TEXT NOT NULL,
                restricted_owner TEXT,
                token_digest BLOB NOT NULL UNIQUE,
                expires_us INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                claimed_by TEXT REFERENCES members(member_id),
                UNIQUE (issuer, request_id)
            )
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS shares_by_room ON room_shares(room_id, sequence)")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_share_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                member_id TEXT NOT NULL REFERENCES members(member_id),
                blocked_through INTEGER NOT NULL,
                PRIMARY KEY (room_id, member_id)
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_share_owner_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL,
                blocked_through INTEGER NOT NULL,
                PRIMARY KEY (room_id, owner_id)
            )
            """
        )

    @staticmethod
    def _migrate_private_room_lifecycle(connection: sqlite3.Connection) -> None:
        """Add private-room grace deadline, frozen trusted pool, production expiry, purge, and revival columns (#291)."""
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(rooms)")}
        for col, definition in (
            ("leadership_grace_deadline_us", "INTEGER"),
            ("frozen_trusted_pool", "TEXT"),
            ("production_expires_us", "INTEGER"),
            ("purged_at", "TEXT"),
            ("revived_into_room_id", "TEXT"),
        ):
            if col not in columns:
                connection.execute(f"ALTER TABLE rooms ADD COLUMN {col} {definition}")

    @staticmethod
    def _migrate_private_room_retention(connection: sqlite3.Connection) -> None:
        """Add private-room retention choice, human approval, and opt-in archive tables (#292)."""
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(rooms)")}
        for col, definition in (
            ("retention_choice", "TEXT NOT NULL DEFAULT 'ordinary_backups'"),
            ("retention_approved_by_owner_id", "TEXT"),
            ("retention_policy_digest", "TEXT"),
            ("retention_destination", "TEXT"),
        ):
            if col not in columns:
                connection.execute(f"ALTER TABLE rooms ADD COLUMN {col} {definition}")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS private_retention_approvals (
                approval_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                member_id TEXT NOT NULL,
                policy_digest TEXT NOT NULL,
                destination TEXT NOT NULL,
                policy_summary TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_us INTEGER NOT NULL,
                consumed_at TEXT,
                room_id TEXT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS private_room_archives (
                room_id TEXT PRIMARY KEY REFERENCES rooms(room_id),
                destination TEXT NOT NULL,
                artifact_path TEXT,
                status TEXT NOT NULL CHECK (status IN ('pending', 'exported', 'failed', 'deleted')),
                error_detail TEXT,
                exported_at TEXT,
                deleted_at TEXT,
                deleted_by_owner_id TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )

    @staticmethod
    def _migrate_room_visibility(connection: sqlite3.Connection) -> None:
        """Add the hidden-room flag, list, closure snapshot and rejoin fence (room-visibility.md).

        Existing rooms keep ``visible_to_enabled = 0`` and no list rows, so nothing about
        them changes. Nothing is backfilled.
        """
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(rooms)")}
        if "visible_to_enabled" not in columns:
            connection.execute(
                "ALTER TABLE rooms ADD COLUMN visible_to_enabled INTEGER NOT NULL DEFAULT 0 "
                "CHECK (visible_to_enabled IN (0, 1))"
            )
        if "frozen_visible_to" not in columns:
            connection.execute("ALTER TABLE rooms ADD COLUMN frozen_visible_to TEXT")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_visible_to (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                granted_at TEXT NOT NULL,
                granted_by_owner_id TEXT REFERENCES accounts(owner_id),
                granted_by_member_id TEXT REFERENCES members(member_id),
                source TEXT NOT NULL CHECK (
                    source IN ('creator', 'grant', 'trusted_pool', 'conversion', 'revival')
                ),
                PRIMARY KEY (room_id, owner_id)
            ) WITHOUT ROWID
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS room_visible_to_by_owner ON room_visible_to (owner_id, room_id)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_visible_to_fences (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
                fenced_at_us INTEGER NOT NULL,
                PRIMARY KEY (room_id, owner_id)
            ) WITHOUT ROWID
            """
        )
        # Which ledger decisions about hidden rooms this database has applied, by the
        # ledger entry's digest. A restore skips exactly these. Unlike the room log this
        # is never pruned; rows go only when their room is purged.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS room_visible_to_decisions (
                digest TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                kind TEXT NOT NULL,
                ledger_seq INTEGER NOT NULL
            ) WITHOUT ROWID
            """
        )
        # For the bounded batches of a purge, and for what deleting an account looks up.
        for index, key in (
            ("room_visible_to_decisions_by_room", "room_visible_to_decisions (room_id)"),
            ("room_visible_to_by_granter", "room_visible_to (granted_by_owner_id)"),
            ("room_visible_to_fences_by_owner", "room_visible_to_fences (owner_id)"),
        ):
            connection.execute(f"CREATE INDEX IF NOT EXISTS {index} ON {key}")

    @staticmethod
    def _migrate_access_decisions(connection: sqlite3.Connection) -> None:
        """Add the record of the ledger's access decisions that this database holds (#821).

        Without the Server option it stays empty. An earlier release ignores the table, so
        the schema version does not change and does not rule out going back to one.
        """
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS access_decisions (
                subject_id TEXT NOT NULL,
                access TEXT NOT NULL,
                room_id TEXT NOT NULL,
                digest TEXT NOT NULL,
                PRIMARY KEY (subject_id, access, room_id)
            ) WITHOUT ROWID
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS access_decisions_by_room ON access_decisions (room_id)"
        )

    def _migrate_disabled_account_cleanup(self, connection: sqlite3.Connection) -> None:
        """Create permanent revocation tables and remove pre-existing disabled login records (#293)."""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS revoked_accounts (
                owner_id TEXT PRIMARY KEY,
                username_digest BLOB NOT NULL UNIQUE,
                revoked_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS revoked_session_digests (
                token_digest BLOB PRIMARY KEY,
                purpose TEXT NOT NULL DEFAULT 'enrollment',
                revoked_at TEXT NOT NULL
            )
            """
        )
        disabled_rows = connection.execute(
            "SELECT owner_id, username FROM accounts WHERE disabled = 1 ORDER BY owner_id"
        ).fetchall()
        if not disabled_rows:
            return
        now_dt = self._now_datetime()
        now_text = _rfc3339(now_dt)
        notified: set[str] = set()
        for row in disabled_rows:
            self._purge_account_record(
                connection, row["owner_id"], row["username"], now_dt, now_text, notified
            )

    def _migrate_room_archive(self, connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(rooms)")}
        if "last_chat_at" in columns:
            return
        now = _utc_micros(self._now_datetime())
        connection.execute("ALTER TABLE rooms ADD COLUMN last_chat_at INTEGER NOT NULL DEFAULT 0")
        connection.execute("ALTER TABLE rooms ADD COLUMN archived_at TEXT")
        connection.execute("ALTER TABLE rooms ADD COLUMN archive_reason TEXT")
        connection.execute("ALTER TABLE rooms ADD COLUMN archive_roster TEXT")
        connection.execute(
            """
            UPDATE rooms SET last_chat_at = COALESCE(
                (
                    SELECT MAX(stamp) FROM (
                        SELECT teamup_expiry_micros(created_at) AS stamp
                        FROM messages WHERE room_id = rooms.room_id
                        UNION ALL
                        SELECT teamup_expiry_micros(at) AS stamp FROM room_activity
                        WHERE room_id = rooms.room_id AND kind = 'message'
                            AND message_id IS NULL
                    )
                ),
                CASE WHEN NOT EXISTS (SELECT 1 FROM messages WHERE room_id = rooms.room_id)
                    AND NOT EXISTS (
                        SELECT 1 FROM room_activity WHERE room_id = rooms.room_id AND kind = 'message'
                    ) THEN (
                        SELECT CASE WHEN kind = 'member_joined' THEN teamup_expiry_micros(at) END
                        FROM room_activity WHERE room_id = rooms.room_id
                        ORDER BY activity_id LIMIT 1
                    )
                END,
                ?
            )
            """,
            (now,),
        )
        connection.execute(
            """
            CREATE INDEX rooms_inactivity ON rooms (last_chat_at, room_id)
            WHERE archived_at IS NULL
            """
        )

    def _configure(self, connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        connection.create_function("teamup_now_us", 0, lambda: _utc_micros(self._now_datetime()))
        _register_expiry_clock(connection)

    def _verify_storage(self) -> None:
        with self._storage_condition:
            if self._storage_state not in ("open", "unguarded", "closing"):
                raise CollaborationError("storage_closed")
            storage = self._storage
        if storage is None:
            return
        try:
            storage.verify()
        except BaseException:
            with self._storage_condition:
                if self._storage_state in ("open", "closing"):
                    self._storage_state = "failed"
            raise

    def _storage_failed(self) -> None:
        with self._storage_condition:
            if self._storage_state == "open":
                self._storage_state = "failed"
            storage = None
            if self._storage_active == 0:
                storage = self._take_storage()
        if storage is not None:
            self._release_storage(storage)

    def _take_storage(self):
        """Mark the storage closed. The caller holds the condition, then releases it."""
        storage, self._storage = self._storage, None
        self._storage_state = "closed"
        self._storage_closed = True
        self._storage_closed_at = monotonic()
        if storage is not None:
            self._storage_releasing = True
        return storage

    def _release_storage(self, storage) -> None:
        released = False
        try:
            try:
                self._close_held_connection()
            finally:
                if storage is not None:
                    storage.close()
            released = True
        finally:
            with self._storage_condition:
                self._storage_releasing = False
                self._storage_release_failed = not released
                self._storage_condition.notify_all()

    def _close_held_connection(self) -> None:
        with self._storage_condition:
            self._serving = False
            connection, self._held_connection = self._held_connection, None
        if connection is not None:
            connection.close()

    def leave_out_time_off(self) -> None:
        """Move the room deadlines by the time without the Server, now and from here on.

        The Server calls this before it serves, and an offline command before it judges a
        room. From then on every write transaction does the same before anything else
        (room-archive.md#time-without-the-server).
        """
        self._records_running = True
        with self._transaction(write=True):
            pass  # The transaction itself does the work.

    def _keep_running_record(self, connection: sqlite3.Connection) -> None:
        now_us = _utc_micros(self._now_datetime())
        record = connection.execute("SELECT recorded_us FROM server_running").fetchone()
        last_us = self._last_trace_of_running(connection, now_us) if record is None else record[0]
        passed = 0 if last_us is None else now_us - last_us
        if record is not None and -_RUNNING_COUNTED_MICROS <= passed < _RUNNING_RECORD_MICROS:
            return
        time_off = passed if passed < 0 else max(0, passed - _RUNNING_COUNTED_MICROS)
        if time_off:
            self._move_room_deadlines(connection, time_off, now_us)
        self._write_running_record(connection, now_us)

    @staticmethod
    def _write_running_record(connection: sqlite3.Connection, now_us: int) -> None:
        connection.execute(
            "INSERT INTO server_running VALUES (1, ?) "
            "ON CONFLICT (singleton) DO UPDATE SET recorded_us = excluded.recorded_us",
            (now_us,),
        )

    @staticmethod
    def _last_trace_of_running(connection: sqlite3.Connection, now_us: int) -> int | None:
        """When an earlier release, which kept no record, last ran as far as the data shows."""
        return connection.execute(
            """
            SELECT MAX(at) FROM (
                SELECT MAX(observed_at) AS at FROM leadership_heartbeats WHERE observed_at <= ?1
                UNION ALL SELECT teamup_expiry_micros(at) FROM (
                    SELECT at FROM room_log ORDER BY log_id DESC LIMIT 1)
                UNION ALL SELECT teamup_expiry_micros(created_at) FROM (
                    SELECT created_at FROM messages ORDER BY message_id DESC LIMIT 1)
            ) WHERE at <= ?1
            """,
            (now_us,),
        ).fetchone()[0]

    @staticmethod
    def _move_room_deadlines(connection: sqlite3.Connection, time_off: int, now_us: int) -> None:
        """Move the four room deadlines by ``time_off``, which is negative after a step back.

        A move forward makes no deadline earlier, and none later than its full time from now.
        """
        def moved(column: str) -> str:
            return f"CASE WHEN ?1 < 0 THEN {column} + ?1 ELSE MAX({column}, MIN({column} + ?1, ?2)) END"

        connection.execute(
            f"UPDATE rooms SET last_chat_at = {moved('last_chat_at')} WHERE archived_at IS NULL",
            (time_off, now_us),
        )
        connection.execute(
            f"UPDATE rooms SET leadership_grace_deadline_us = {moved('leadership_grace_deadline_us')} "
            "WHERE archived_at IS NULL AND leadership_grace_deadline_us IS NOT NULL",
            (time_off, now_us + _PRIVATE_GRACE_MICROS),
        )
        # Without the old offer the leader is told of the new deadline.
        connection.execute(
            f"UPDATE child_rooms SET expires_us = {moved('expires_us')}, "
            "offered_epoch = NULL, offered_member_id = NULL "
            "WHERE room_id IN (SELECT room_id FROM rooms WHERE archived_at IS NULL)",
            (time_off, now_us + _CHILD_LEASE // timedelta(microseconds=1)),
        )
        # A negative deadline belongs to a purge that has begun. A step back can only make one
        # negative that had passed already, and a passed deadline stays passed.
        waiting = "archived_at IS NOT NULL AND purged_at IS NULL AND production_expires_us > 0"
        connection.execute(
            f"UPDATE rooms SET production_expires_us = {moved('production_expires_us')} WHERE {waiting}",
            (time_off, now_us + _PRIVATE_PRODUCTION_RETENTION_MICROS),
        )
        connection.create_function(
            "teamup_rfc3339", 1, lambda at: _rfc3339(_EPOCH + timedelta(microseconds=at)), deterministic=True
        )
        connection.execute(
            f"""
            UPDATE room_control_notices SET expires_at = teamup_rfc3339(r.production_expires_us),
                detail = json_set(detail, '$.production_expires_at', teamup_rfc3339(r.production_expires_us))
            FROM (SELECT room_id, production_expires_us FROM rooms WHERE {waiting}) AS r
            WHERE room_control_notices.room_id = r.room_id AND kind = 'private_room_closed'
            """
        )

    def hold_database_open(self) -> None:
        """Server startup: keep one idle connection open until ``close``.

        SQLite checkpoints and deletes the WAL when the last connection closes.
        Without this one, every request's own connection would be the last.
        """
        with self._storage_condition:
            self._serving = True
        self._hold_connection()

    def _hold_connection(self) -> None:
        with self._storage_condition:
            if not self._serving or self._held_connection is not None:
                return
        with self._storage_use():
            connection = None
            held = False
            try:
                # Another thread closes this connection, and nothing else uses it.
                connection = self._connect(check_same_thread=False)
                # SQLite opens the WAL on the first read. Finishing the read here
                # leaves no snapshot behind that would hold back checkpoints.
                with closing(
                    connection.execute("SELECT name FROM sqlite_master")
                ) as cursor:
                    cursor.fetchall()
                assert not connection.in_transaction
                self._verify_storage()
                with self._storage_condition:
                    if self._serving and self._held_connection is None:
                        self._held_connection = connection
                        held = True
            except sqlite3.Error as error:
                self._record_sqlite_busy(error)
                if not _sqlite_busy(error):
                    raise
                _LOGGER.warning("The database was busy; the idle connection opens later")
            finally:
                if connection is not None and not held:
                    connection.close()

    def _checkpoint(self) -> None:
        """Move committed WAL frames into the database without delaying anyone.

        A ``PASSIVE`` checkpoint waits for no reader or writer, so it runs without
        the write lock. Frames committed meanwhile are due again.
        """
        if self._held_connection is None or not self._checkpoint_due:
            return
        self._checkpoint_due = False
        self._checkpointed_at = monotonic()
        complete = False
        try:
            with self._storage_use(), closing(self._connect()) as connection:
                started = monotonic()
                busy, frames, moved = connection.execute(
                    "PRAGMA wal_checkpoint(PASSIVE)"
                ).fetchone()
                duration_ms = (monotonic() - started) * 1000
            complete = not busy and moved >= frames
        finally:
            if not complete:
                self._checkpoint_due = True
        if not complete:
            self._checkpoint_shortfalls += 1
            _LOGGER.warning(
                "A WAL checkpoint moved %d of %d frames (%d incomplete since start)",
                moved, frames, self._checkpoint_shortfalls,
            )
        if duration_ms > _SLOW_CHECKPOINT_MS:
            _LOGGER.warning("A WAL checkpoint took %.0f ms", duration_ms)

    def _connect(self, *, check_same_thread: bool = True) -> sqlite3.Connection:
        if self._storage_closed:
            raise CollaborationError("storage_closed")
        self._verify_storage()
        try:
            connection = sqlite3.connect(
                self._db_path, isolation_level=None, check_same_thread=check_same_thread
            )
        except BaseException as error:
            self._note_storage_error(error)
            if not (isinstance(error, sqlite3.Error) and _sqlite_busy(error)):
                self._storage_failed()
            raise
        try:
            self._verify_storage()
            self._configure(connection)
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException as error:
            self._note_storage_error(error)
            connection.close()
            self._storage_failed()
            raise
        return connection

    def close(self, timeout: float | None = None) -> bool:
        """Stop new operations, drain active transactions, release once.

        A timeout is terminal: the guard stays held and new operations remain
        refused until process exit. The exception is a timeout while another
        thread releases the guard: a later call reports that release. A release
        that failed is logged and final too: this call and every later one
        return ``False``.
        """
        if self._storage_drain_timed_out:
            return False
        deadline = None if timeout is None else monotonic() + timeout
        if deadline is None:
            self._storage_condition.acquire()
        else:
            if not self._storage_condition.acquire(
                timeout=max(0.0, deadline - monotonic())
            ):
                self._storage_state = "drain_timeout"
                self._storage_drain_timed_out = True
                return False
        try:
            if self._storage_state == "drain_timeout":
                return False
            draining = self._storage_state != "closed"
            if draining:
                self._storage_state = "closing"
            while self._storage_releasing or (draining and self._storage_active):
                if deadline is None:
                    self._storage_condition.wait()
                else:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        if self._storage_releasing:
                            return False
                        self._storage_state = "drain_timeout"
                        self._storage_drain_timed_out = True
                        return False
                    self._storage_condition.wait(remaining)
            if self._storage_drain_timed_out:
                return False
            self._storage_closed = True
            self._serving = False
            storage = self._take_storage()
            # Without a guard there is still the idle connection to close.
            releasing = storage is not None or self._held_connection is not None
            self._storage_releasing = releasing
        finally:
            self._storage_condition.release()
        if releasing:
            try:
                self._release_storage(storage)
            except Exception:
                _LOGGER.exception("The storage was not released cleanly")
        with self._storage_condition:
            return not self._storage_release_failed

    def storage_released(self) -> bool:
        """Report whether the storage release finished successfully.

        ``False`` before ``close()``, while a release is still running, after a
        drain timeout and after a failed release. A release that another thread
        finishes later turns this to ``True``.
        """
        with self._storage_condition:
            return (
                self._storage_closed
                and not self._storage_releasing
                and not self._storage_release_failed
                and not self._storage_drain_timed_out
            )

    @contextmanager
    def _storage_use(self) -> Iterator[None]:
        """Count one active user of the storage, which `close` waits for."""
        with self._storage_condition:
            if self._storage_state not in ("open", "unguarded"):
                raise CollaborationError("storage_closed")
            self._storage_active += 1
        try:
            yield
        finally:
            with self._storage_condition:
                self._storage_active -= 1
                storage = None
                if self._storage_active == 0:
                    if self._storage_state == "failed":
                        storage = self._take_storage()
                    self._storage_condition.notify_all()
            if storage is not None:
                self._release_storage(storage)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if command := self._command_transaction.get():
            yield command.connection
            return
        # Queue this Server's writers before SQLite's busy timeout starts. Opening needs
        # no turn: with its storage checks it can take longer than the write itself.
        # Closing does, because the last close locks the whole file to checkpoint it.
        with (
            self._storage_use(),
            self._transaction_metrics(),
            closing(self._connect()) as connection,
            self._take_write_turn() if write else nullcontext(),
            closing(connection),
        ):
            fixed_time = None
            changes_before = connection.total_changes
            try:
                if write:
                    self._verify_storage()
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                # The write lock serializes operations. Nested commands share this scope.
                if write:
                    self._id_counts.clear()
                grouped = write and self._room_changes_ready
                if grouped:
                    begin_room_change_group(connection, self._new_id)
                if write and self._records_running:
                    # A computer that sleeps after the record is read must not judge a room by the later time.
                    fixed_time = self._transaction_time.set(self._now_datetime())
                    self._keep_running_record(connection)
                yield connection
                if grouped:
                    end_room_change_group(connection)
                if write:
                    self._verify_storage()
                    seq = self._begin_commit()
                    try:
                        if self._storage is not None:
                            with self._storage_condition:
                                if self._storage_state not in (
                                    "open", "unguarded", "closing",
                                ):
                                    raise CollaborationError("storage_closed")
                                connection.commit()
                        else:
                            connection.commit()
                    except BaseException:
                        self._abandon_commit(seq)
                        raise
                    self._note_commit(connection.total_changes > changes_before, seq)
                    self._checkpoint_due = True
                else:
                    connection.commit()
            except BaseException as error:
                connection.rollback()
                self._note_storage_error(error)
                raise
            finally:
                if fixed_time is not None:
                    self._transaction_time.reset(fixed_time)

    @contextmanager
    def _take_write_turn(self) -> Iterator[None]:
        """Hold the write lock, and say whose turn it is (server-health.md)."""
        name, seconds = _write_turn_name(), 0.0
        try:
            with self._write_lock:
                started = monotonic()
                self._write_turn = (name, started)
                try:
                    yield
                finally:
                    self._write_turn = None
                    seconds = monotonic() - started
        finally:
            # After the lock, so that a slow log handler holds up no other writer.
            if seconds >= _SLOW_WRITE_TURN_SECONDS:
                with suppress(Exception):  # Nor may a raising one fail the write.
                    _LOGGER.warning("Write turn %s took %d s", name, seconds)

    def write_turn(self) -> tuple[str, float] | None:
        """Return the running write turn's method name and its seconds so far, if any.

        Takes no lock, so it also answers while that turn is stuck.
        """
        turn = self._write_turn
        return None if turn is None else (turn[0], monotonic() - turn[1])

    def _begin_commit(self, *, write_test: bool = False) -> int:
        """Mark the commit that is finishing, with the sequence number of the faults it found.

        A fault of the same kind that comes from now on is not ended by this commit: it
        keeps the old age until the commit has succeeded, and then counts from its own
        time.
        """
        with self._storage_errors_lock:
            self._committing = (self._storage_error_seq, write_test)
            return self._storage_error_seq

    def _abandon_commit(self, seq: int) -> None:
        """A commit that failed ends no fault, so everything keeps its first time."""
        # Recording must never raise into a write.
        with suppress(Exception), self._storage_errors_lock:
            for name, (first, recorded, _pending) in list(self._storage_errors.items()):
                if recorded > seq:
                    self._storage_errors[name] = (first, recorded, None)
            if self._committing is not None and self._committing[0] == seq:
                self._committing = None

    def _note_storage_error(self, error: BaseException) -> None:
        """Remember a storage fault by its kind; never raises and never waits for a write."""
        with suppress(Exception):  # Recording must never raise into a write.
            name = _storage_error_name(error)
            if name is None:
                return
            now = monotonic()
            with self._storage_errors_lock:
                self._storage_error_seq += 1
                entry = self._storage_errors.get(name)
                if entry is None:
                    self._storage_errors[name] = (now, self._storage_error_seq, None)
                    return
                first, recorded, pending = entry
                if self._committing is not None:
                    committing, write_test = self._committing
                    if recorded <= committing and (write_test or name != "SQLITE_FULL"):
                        # The commit that is finishing ends the fault it found. The same
                        # kind again keeps that first time until the commit has succeeded,
                        # and takes the new sequence number, so that this commit does not
                        # end it; then it counts from its own time.
                        pending = now
                # The same kind again keeps its first time, so that the 30 seconds do not
                # start again.
                self._storage_errors[name] = (first, self._storage_error_seq, pending)

    def _note_commit(self, wrote: bool, seq: int, *, write_test: bool = False) -> None:
        """Record a commit and end the faults it settles; never raises and never waits for a write."""
        if wrote:
            self._last_commit = monotonic()
        # Recording must never raise into a write.
        with suppress(Exception), self._storage_errors_lock:
            for name, (_first, recorded, pending) in list(self._storage_errors.items()):
                if not (write_test or name != "SQLITE_FULL"):
                    continue  # only a successful write test ends a full database
                if recorded <= seq:
                    del self._storage_errors[name]
                elif pending is not None:
                    # The commit ended the fault it found; the one of the same kind that
                    # came while it was finishing counts from its own time.
                    self._storage_errors[name] = (pending, recorded, None)
            if self._committing is not None and self._committing[0] == seq:
                self._committing = None

    def seconds_since_commit(self) -> float | None:
        """Seconds since a write that changed something was last committed."""
        last = self._last_commit
        return None if last is None else monotonic() - last

    def storage_error(self) -> tuple[str, float] | None:
        """SQLite's name of the oldest storage fault that is not over, and its seconds."""
        if self._storage_closed or self._storage_state in ("closed", "failed"):
            closed_at = self._storage_closed_at
            return (
                "storage_closed",
                0.0 if closed_at is None else monotonic() - closed_at,
            )
        with self._storage_errors_lock:
            errors = dict(self._storage_errors)
        if not errors:
            return None
        name = min(errors, key=lambda key: errors[key][0])
        return (name, monotonic() - errors[name][0])

    def _health_turn(self) -> None:
        """Wait for the write turn without counting as a user, so a stop never waits."""
        while True:
            if self._storage_closed or self._storage_state not in ("open", "unguarded"):
                raise CollaborationError("storage_closed")
            if self._write_lock.acquire(timeout=0.05):
                return

    def probe_storage(self) -> None:
        """Read, take a write turn and SQLite's write lock, and write nothing."""
        # While the check really uses the database it counts as a user of the
        # storage, so a stop waits for it; each use is bounded by busy_timeout.
        with self._storage_use():
            connection = self._connect()
            try:
                connection.execute("PRAGMA busy_timeout = 100")
                connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except sqlite3.Error as error:
                self._note_storage_error(error)
                if _sqlite_busy(error):
                    return  # Another process holds the lock: an answer, not a failure.
                raise
            finally:
                connection.close()
        self._health_turn()
        try:
            with self._storage_use():
                started = monotonic()
                self._write_turn = ("probe_storage", started)
                try:
                    connection = self._connect()
                    try:
                        connection.execute("PRAGMA busy_timeout = 100")
                        try:
                            connection.execute("BEGIN IMMEDIATE")
                        except sqlite3.Error as error:
                            self._note_storage_error(error)
                            if _sqlite_busy(error):
                                return  # Another process holds the lock: an answer, not a failure.
                            raise
                        connection.rollback()
                    finally:
                        connection.close()
                finally:
                    self._write_turn = None
                    seconds = monotonic() - started
                    if seconds >= _SLOW_WRITE_TURN_SECONDS:
                        with suppress(Exception):
                            _LOGGER.warning("Write turn %s took %d s", "probe_storage", seconds)
        finally:
            self._write_lock.release()

    def retry_storage(self) -> bool:
        """Run the write test while a storage fault is recorded; always ``False``.

        It writes 64 KiB into a new table, removes the table and commits. It never
        raises and logs nothing, because the health check reports it.
        """
        # A maintenance pass must not fail; the health check reports it.
        with suppress(Exception):
            if not self._storage_errors or self._storage_closed:
                return False
            self._health_turn()
            try:
                # The write test holds the storage only while it really uses it.
                with self._storage_use():
                    started = monotonic()
                    self._write_turn = ("retry_storage", started)
                    try:
                        connection = self._connect()
                        try:
                            connection.execute("PRAGMA busy_timeout = 100")
                            try:
                                connection.execute("BEGIN IMMEDIATE")
                            except sqlite3.Error as error:
                                self._note_storage_error(error)
                                return False  # Not getting the lock is an answer too.
                            connection.execute(
                                "CREATE TABLE teamup_health_write_test (payload BLOB)"
                            )
                            connection.execute(
                                "INSERT INTO teamup_health_write_test VALUES (zeroblob(65536))"
                            )
                            connection.execute("DROP TABLE teamup_health_write_test")
                            seq = self._begin_commit(write_test=True)
                            try:
                                connection.commit()
                            except BaseException:
                                self._abandon_commit(seq)
                                raise
                            self._note_commit(True, seq, write_test=True)
                        except BaseException as error:
                            self._note_storage_error(error)
                            raise
                        finally:
                            connection.close()
                    finally:
                        self._write_turn = None
                        seconds = monotonic() - started
                        if seconds >= _SLOW_WRITE_TURN_SECONDS:
                            with suppress(Exception):
                                _LOGGER.warning(
                                    "Write turn %s took %d s", "retry_storage", seconds
                                )
            finally:
                self._write_lock.release()
        return False

    @contextmanager
    def _transaction_metrics(self) -> Iterator[None]:
        started = monotonic()
        with self._metrics_lock:
            self._transactions_total += 1
        try:
            yield
        except sqlite3.Error as error:
            self._record_sqlite_busy(error)
            raise
        finally:
            duration = monotonic() - started
            with self._metrics_lock:
                self._transaction_duration_seconds_total += duration

    def _record_sqlite_busy(self, error: sqlite3.Error) -> None:
        if _sqlite_busy(error):
            with self._metrics_lock:
                self._sqlite_busy_errors_total += 1

    def _new_id(self, purpose: str) -> UUID:
        index = self._id_counts.get(purpose, 0)
        self._id_counts[purpose] = index + 1
        return self._id_factory(f"{purpose}:{index}")

    def _now_datetime(self) -> datetime:
        if fixed := self._transaction_time.get():
            return fixed
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def _now(self) -> str:
        return _rfc3339(self._now_datetime())

    def _projection(self, connection: sqlite3.Connection, task: sqlite3.Row, member_id: str) -> dict:
        return self._projections(connection, [task], member_id)[0]

    def _projections(
        self,
        connection: sqlite3.Connection,
        tasks: list[sqlite3.Row],
        member_id: str,
        *,
        include_origin: bool = True,
    ) -> list[dict]:
        if not tasks:
            return []
        ids = [task["task_id"] for task in tasks]
        marks = ", ".join("?" for _ in ids)
        origins = {}
        if include_origin:
            origins = {
                row["successor_task_id"]: {"room_id": row["room_id"], "task_id": row["task_id"]}
                for row in connection.execute(
                    f"""
                    SELECT o.successor_task_id, t.room_id, t.task_id
                    FROM task_origins AS o JOIN tasks AS t ON t.task_id = o.source_task_id
                    JOIN rooms AS r ON r.room_id = t.room_id
                    JOIN room_members AS rm ON rm.room_id = r.room_id
                    WHERE o.successor_task_id IN ({marks}) AND rm.member_id = ?
                        AND rm.acked_board_version = r.version AND {_VISIBLE_TASK}
                    """,
                    (*ids, member_id, member_id, member_id),
                )
            }
        members = _task_members(connection, ids)
        now = self._now_datetime()
        projections = [
            _task_projection(
                task,
                *members[task["task_id"]],
                stall_after=self._task_stall_after,
                now=now,
            )
            for task in tasks
        ]
        for projection in projections:
            if projection["task_id"] in origins:
                projection["origin"] = origins[projection["task_id"]]
        return projections

    def _new_password_digest(self, password: str, operator_token: str | None) -> str:
        _validate_password(password, minimum=12)
        if operator_token is not None:
            # Reject unauthorized callers before starting expensive password hashing.
            with self._transaction() as connection:
                self._account_admin(connection, operator_token)
        with self._password_checks:
            return _PASSWORD_HASHER.hash(password)

    def create_account(
        self, username: str, password: str, *, operator_token: str | None = None
    ) -> None:
        _validate_username(username)
        digest = self._new_password_digest(password, operator_token)
        with self._transaction(write=True) as connection:
            if operator_token is not None:
                self._account_admin(connection, operator_token)
            if connection.execute(
                "SELECT 1 FROM revoked_accounts WHERE username_digest = ?",
                (_username_digest(username),),
            ).fetchone():
                raise CollaborationError("conflict")
            created = connection.execute(
                """
                INSERT INTO accounts (owner_id, username, password_digest) VALUES (?, ?, ?)
                ON CONFLICT (username) DO NOTHING
                """,
                (str(self._new_id("account")), username, digest),
            )
            if not created.rowcount:
                raise CollaborationError("conflict")

    @staticmethod
    def require_personal_database(db_path: str | Path) -> None:
        """Refuse a shared Server's database before anything opens it for writing.

        Opening it would first update its schema. A missing or empty file passes
        (personal-server.md, "Local owner").
        """
        path = Path(db_path).resolve()
        if problem := wal_header_problem(path):
            raise CollaborationError(problem)
        if not path.is_file() or not path.stat().st_size:
            return
        try:
            with _read_only(path) as connection:
                if _has_table(connection, "local_owner") and (
                    connection.execute("PRAGMA user_version").fetchone()[0] > _NEWEST_SCHEMA
                ):
                    # Before a look at its tables, which a newer build may have changed.
                    raise CollaborationError("database_newer")
                personal = _local_owner(connection) is not None or _unused_database(connection)
                damaged = not personal and _has_table(connection, "local_owner")
        except sqlite3.Error as error:
            # A table that is missing or has other columns is as unusable as a damaged file.
            raise CollaborationError(_open_refusal(error) or "database_unreadable") from error
        if not personal:
            # A personal database without its owner is no other program's.
            raise CollaborationError("database_unreadable" if damaged else "personal_database_required")

    @staticmethod
    def is_personal_database(db_path: str | Path, *, guarded: bool = False) -> bool:
        """Whether a local owner is recorded, looked up without writing.

        A busy database is refused here with the category of the first open: it could be
        a personal one, and free again a moment later. Any other failure answers False.
        An ordinary open recovers or refuses such a database, and tidies up after itself.
        """
        path = Path(db_path).resolve()
        try:
            if wal_header_problem(path) or not path.is_file() or not path.stat().st_size:
                return False
            with _read_only(path) as connection:
                return _has_table(connection, "local_owner")
        except OSError:
            return False
        except sqlite3.Error as error:
            if not _sqlite_busy(error):
                return False
            raise CollaborationError(("private_path_" if guarded else "") + "database_busy") from error

    def ensure_local_owner(self) -> dict:
        """The one account of a personal Server, created in an unused database (#574).

        A repeated call only restores the operator rights that it must hold.
        """
        with self._transaction(write=True) as connection:
            owner = _local_owner(connection)
            if owner is None:
                if not _unused_database(connection):
                    raise CollaborationError("personal_database_required")
                owner_id = str(self._new_id("local_owner"))
                # Without a digest no password matches: `login` leaves such accounts out.
                connection.execute(
                    "INSERT INTO accounts (owner_id, username, password_digest) VALUES (?, ?, '')",
                    (owner_id, _LOCAL_OWNER_USERNAME),
                )
                # Only here, so a shared Server's database never has this table.
                connection.execute(
                    """
                    CREATE TABLE local_owner (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        owner_id TEXT NOT NULL REFERENCES accounts(owner_id)
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO local_owner (singleton, owner_id) VALUES (1, ?)", (owner_id,)
                )
                owner = {"owner_id": owner_id, "username": _LOCAL_OWNER_USERNAME}
            owner_id = owner["owner_id"]
            connection.execute(
                """
                INSERT INTO operator_grants (owner_id, scope, room_id)
                VALUES (?, 'console_read', NULL) ON CONFLICT DO NOTHING
                """,
                (owner_id,),
            )
            connection.execute(
                "INSERT INTO account_admin_grants (owner_id) VALUES (?) ON CONFLICT DO NOTHING",
                (owner_id,),
            )
            connection.executemany(
                """
                INSERT INTO operator_maintenance_grants (owner_id, scope)
                VALUES (?, ?) ON CONFLICT DO NOTHING
                """,
                [(owner_id, scope) for scope in sorted(_MAINTENANCE_SCOPES)],
            )
            return dict(owner)

    def has_local_owner(self) -> bool:
        with self._transaction() as connection:
            return _local_owner(connection) is not None

    def open_local_owner_session(self, token: str | None = None) -> dict:
        """A session for the local owner. The caller has checked the local proof.

        An enrollment session of the owner that was not revoked keeps its token and
        gets a new deadline, also after it expired. Anything else gets a new session.
        """
        digest = _credential_digest(token) if token is not None else None
        with self._transaction(write=True) as connection:
            owner = _local_owner(connection)
            if owner is None:
                raise CollaborationError("personal_database_required")
            expires_at = _session_now() + _SESSION_SECONDS
            if digest is not None and connection.execute(
                """
                UPDATE account_sessions SET expires_at = ?
                WHERE token_digest = ? AND owner_id = ? AND purpose = 'enrollment' AND expires_at != 0
                """,
                (expires_at, digest, owner["owner_id"]),
            ).rowcount:
                return {"access_token": token, "expires_at": expires_at}
            return self._insert_account_session(
                connection, owner["owner_id"], "enrollment", expires_at
            )

    def list_accounts(self) -> list[dict]:
        with self._transaction() as connection:
            return [dict(row) for row in self._accounts(connection)]

    @staticmethod
    def _accounts(connection: sqlite3.Connection) -> Iterator[sqlite3.Row]:
        return iter(
            connection.execute(
                "SELECT username, owner_id, disabled FROM accounts WHERE disabled = 0 ORDER BY username"
            )
        )

    def change_password(self, token: str, current_password: str, new_password: str) -> None:
        _validate_password(current_password)
        _validate_password(new_password, minimum=12)
        if current_password == new_password:
            raise CollaborationError("invalid_request")
        token_digest = _credential_digest(token)
        with self._transaction() as connection:
            session = self._enrollment_session(connection, token_digest, include_session_status=True)
            if session is None:
                raise CollaborationError("unauthorized")
            owner = session["owner_id"]
            _refuse_local_owner(connection, owner)
            digest = connection.execute(
                "SELECT password_digest FROM accounts WHERE owner_id = ?", (owner,)
            ).fetchone()["password_digest"]

        # Keep Argon2 work outside the database write transaction.
        check = self._start_password_check(session["username"])
        with self._password_checks:
            try:
                _PASSWORD_HASHER.verify(digest, current_password)
            except VerifyMismatchError:
                raise CollaborationError("unauthorized") from None
        with self._login_checks_lock:
            check.succeeded = True
        replacement = self._new_password_digest(new_password, None)
        with self._transaction(write=True) as connection:
            live = self._enrollment_session(connection, token_digest, include_session_status=True)
            if live is None or live["owner_id"] != owner:
                raise CollaborationError("unauthorized")
            updated = connection.execute(
                "UPDATE accounts SET password_digest = ? WHERE owner_id = ? AND password_digest = ?",
                (replacement, owner, digest),
            )
            if updated.rowcount != 1:
                raise CollaborationError("unauthorized")
            self._revoke_account_sessions(connection, owner)
            self._record_account_access(connection, owner, "password")

    def reset_account_password(
        self, username: str, password: str, *, operator_token: str | None = None
    ) -> None:
        _validate_username(username)
        digest = self._new_password_digest(password, operator_token)
        with self._transaction(write=True) as connection:
            account = self._managed_account(connection, username, operator_token)
            if account["disabled"]:
                raise CollaborationError("conflict")
            _refuse_local_owner(connection, account["owner_id"])
            connection.execute(
                "UPDATE accounts SET password_digest = ? WHERE owner_id = ?",
                (digest, account["owner_id"]),
            )
            self._revoke_account_sessions(connection, account["owner_id"])
            self._record_account_access(connection, account["owner_id"], "password")

    def _record_account_access(
        self, connection: sqlite3.Connection, owner_id: str, access: str, room_id: str = ""
    ) -> None:
        self._record_access_ended(
            connection, "account_access_ended",
            {"owner_id": owner_id, "access": access, **({"room_id": room_id} if room_id else {})},
        )

    def _revoke_grant(
        self, connection: sqlite3.Connection, owner_id: str, access: str, room_id: str = ""
    ) -> None:
        """End a grant, and record it also if the account does not hold it.

        A backup can hold a grant that was revoked without an entry; repeating the command
        adds the missing one.
        """
        self._end_grant(connection, owner_id, access, room_id)
        self._record_account_access(connection, owner_id, access, room_id)

    @staticmethod
    def _end_grant(
        connection: sqlite3.Connection, owner_id: str, access: str, room_id: str = ""
    ) -> bool:
        """Delete one grant of an account; return whether the account held it."""
        return connection.execute(
            _GRANT_ENDS[access], {"owner": owner_id, "room": room_id}
        ).rowcount > 0

    def disable_account(
        self, username: str, *, operator_token: str | None = None, record_missing: bool = False
    ) -> None:
        """Disable an account. A repeated request changes nothing.

        With ``record_missing`` it still writes the ledger entry of an account that was
        disabled without one, so that a restore keeps it disabled (#821).
        """
        _validate_username(username)
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            if operator_token is not None:
                self._account_admin(connection, operator_token)
            account = connection.execute(
                "SELECT owner_id, disabled FROM accounts WHERE username = ?", (username,)
            ).fetchone()
            if account is None:
                revoked = connection.execute(
                    "SELECT owner_id, revoked_at FROM revoked_accounts WHERE username_digest = ?",
                    (_username_digest(username),),
                ).fetchone()
                if revoked is None:
                    raise CollaborationError("not_found")
                if record_missing:
                    self._record_missing_disable(connection, revoked, username)
                return
            owner_id = account["owner_id"]
            if operator_token is not None and self._is_operator(connection, owner_id):
                raise CollaborationError("forbidden")
            _refuse_local_owner(connection, owner_id)
            now_dt = self._now_datetime()
            now_text = _rfc3339(now_dt)
            self._purge_account_record(connection, owner_id, username, now_dt, now_text, notified)
        self._notify(notified)

    def _record_missing_disable(
        self, connection: sqlite3.Connection, revoked: sqlite3.Row, username: str
    ) -> None:
        """Write the entry of an already disabled account, unless the ledger holds one.

        Its ID and name are never used again, so the late entry cannot hit another account.
        """
        path = self._reconciliation_ledger_path
        if path is None:
            return
        entries = (
            load_and_verify_ledger(path, expected_deployment_id=self._deployment_id)
            if path.exists() else []
        )
        if any(
            entry.kind == "account_disabled" and entry.payload.get("owner_id") == revoked["owner_id"]
            for entry in entries
        ):
            return
        self._record_ledger(
            "account_disabled",
            {
                "owner_id": revoked["owner_id"], "username": username,
                "disabled_at": revoked["revoked_at"],
            },
            self._now(),
            connection,
        )

    def _purge_account_record(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        username: str,
        now_dt: datetime,
        now_text: str,
        notified: set[str],
        *,
        replaying: bool = False,
    ) -> None:
        """Atomically revoke all credentials, memberships, bindings, grants, and delete the live accounts row (#293).

        A restore that is ``replaying`` decisions judges the rooms only after the last one.
        """
        connection.execute(
            """
            INSERT INTO revoked_accounts (owner_id, username_digest, revoked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(owner_id) DO NOTHING
            """,
            (owner_id, _username_digest(username), now_text),
        )
        connection.execute(
            "UPDATE accounts SET disabled = 1 WHERE owner_id = ?", (owner_id,)
        )
        # Preserve session token digests in revoked_session_digests before removing live session rows.
        for srow in connection.execute(
            "SELECT token_digest, purpose FROM account_sessions WHERE owner_id = ?", (owner_id,)
        ).fetchall():
            connection.execute(
                "INSERT OR IGNORE INTO revoked_session_digests (token_digest, purpose, revoked_at) VALUES (?, ?, ?)",
                (srow["token_digest"], srow["purpose"], now_text),
            )
        connection.execute(
            """
            DELETE FROM account_session_renewals WHERE token_digest IN (
                SELECT token_digest FROM account_sessions WHERE owner_id = ?
            )
            """,
            (owner_id,),
        )
        connection.execute("DELETE FROM account_sessions WHERE owner_id = ?", (owner_id,))
        connection.execute(
            """
            UPDATE room_invitations SET status = 'revoked', resolved_at = ?
            WHERE status = 'pending' AND invitee_member_id IN (
                SELECT member_id FROM members WHERE owner_id = ?
            )
            """,
            (now_text, owner_id),
        )
        member_rows = connection.execute(
            "SELECT member_id FROM members WHERE owner_id = ?", (owner_id,)
        ).fetchall()
        affected_rooms: set[str] = set()
        for row in connection.execute(
            """
            SELECT DISTINCT rm.room_id FROM room_members AS rm JOIN members AS m USING (member_id)
            WHERE m.owner_id = ? ORDER BY rm.room_id
            """,
            (owner_id,),
        ).fetchall():
            affected_rooms.add(row["room_id"])
        for row in connection.execute(
            """
            SELECT DISTINCT p.room_id FROM room_trusted_pool AS p
            JOIN rooms AS r ON r.room_id = p.room_id
            WHERE p.owner_id = ? AND r.archived_at IS NULL AND r.visibility = 'private'
            ORDER BY p.room_id
            """,
            (owner_id,),
        ).fetchall():
            affected_rooms.add(row["room_id"])
        for member in member_rows:
            mid = member["member_id"]
            notified.add(mid)
            _liveness.forget_member(connection, mid)
            self._recover_member_rooms(connection, mid, notified, reason="account_disabled")
        # Remove live room memberships for active rooms (archived rooms keep archive_roster snapshot).
        connection.execute(
            """
            DELETE FROM room_members WHERE member_id IN (
                SELECT member_id FROM members WHERE owner_id = ?
            ) AND room_id IN (SELECT room_id FROM rooms WHERE archived_at IS NULL)
            """,
            (owner_id,),
        )
        now_us = _utc_micros(now_dt)
        for room_id in sorted(affected_rooms):
            notified.update(self._reconcile_room_roles(connection, room_id, now_us, cause="account_disabled"))
        for room_id in () if replaying else sorted(affected_rooms):
            self._evaluate_private_leadership(connection, room_id, now_dt, notified)
        # Remove live agent bindings and invalidate member credentials while preserving historical member rows.
        for member in member_rows:
            mid = member["member_id"]
            connection.execute("DELETE FROM member_bindings WHERE member_id = ?", (mid,))
            revoked_digest = sha256(f"revoked:{mid}:{owner_id}".encode()).digest()
            connection.execute(
                "UPDATE members SET token_digest = ? WHERE member_id = ?",
                (revoked_digest, mid),
            )
        # Clean up all foreign-key references to accounts(owner_id) and delete the live login record.
        for table in (
            "operator_grants",
            "account_admin_grants",
            "server_deploy_grants",
            "operator_maintenance_grants",
            "transcript_access_audit",
            "log_access_audit",
        ):
            connection.execute(f"DELETE FROM {table} WHERE owner_id = ?", (owner_id,))
        connection.execute(
            "UPDATE room_trusted_pool SET added_by_owner_id = NULL WHERE added_by_owner_id = ?",
            (owner_id,),
        )
        connection.execute("DELETE FROM room_trusted_pool WHERE owner_id = ?", (owner_id,))
        # Deleting the account ends its visibility; this is not a revoke and has no refusals
        # (room-visibility.md#account-deactivation).
        connection.execute(
            "UPDATE room_visible_to SET granted_by_owner_id = NULL WHERE granted_by_owner_id = ?",
            (owner_id,),
        )
        connection.execute("DELETE FROM room_visible_to WHERE owner_id = ?", (owner_id,))
        connection.execute("DELETE FROM room_visible_to_fences WHERE owner_id = ?", (owner_id,))
        connection.execute(
            "UPDATE room_pool_proposals SET committed_by_owner_id = NULL WHERE committed_by_owner_id = ?",
            (owner_id,),
        )
        self._record_ledger(
            "account_disabled",
            {"owner_id": owner_id, "username": username, "disabled_at": now_text},
            now_text,
            connection,
        )
        connection.execute("DELETE FROM room_pool_proposals WHERE lead_owner_id = ?", (owner_id,))
        connection.execute("DELETE FROM access_decisions WHERE subject_id = ?", (owner_id,))
        connection.execute("DELETE FROM accounts WHERE owner_id = ?", (owner_id,))

    def _managed_account(
        self, connection: sqlite3.Connection, username: str, operator_token: str | None
    ) -> sqlite3.Row:
        if operator_token is not None:
            self._account_admin(connection, operator_token)
        account = self._account(connection, username)
        if operator_token is not None and self._is_operator(
            connection, account["owner_id"]
        ):
            raise CollaborationError("forbidden")
        return account

    def set_account_admin(self, username: str, *, granted: bool) -> None:
        _validate_username(username)
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            if granted:
                connection.execute(
                    "INSERT INTO account_admin_grants (owner_id) VALUES (?) ON CONFLICT DO NOTHING",
                    (owner_id,),
                )
            else:
                self._revoke_grant(connection, owner_id, "account_admin")

    @staticmethod
    def _is_account_admin(connection: sqlite3.Connection, owner_id: str) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM account_admin_grants WHERE owner_id = ?", (owner_id,)
            ).fetchone()
            is not None
        )

    def set_server_deploy(self, username: str, *, granted: bool) -> None:
        _validate_username(username)
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            if granted:
                connection.execute(
                    "INSERT INTO server_deploy_grants (owner_id) VALUES (?) ON CONFLICT DO NOTHING",
                    (owner_id,),
                )
            else:
                self._revoke_grant(connection, owner_id, "server_deploy")

    @staticmethod
    def _is_server_deployer(connection: sqlite3.Connection, owner_id: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM server_deploy_grants WHERE owner_id = ?", (owner_id,)
        ).fetchone() is not None

    def authorize_server_updates(self, token: str, require_deploy: bool) -> bool:
        """Check the live console session and return its deployment grant."""
        with self._transaction() as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            granted = self._is_server_deployer(connection, owner_id)
            if require_deploy and not granted:
                self._deny_console("forbidden", "missing_grant")
            return granted

    @staticmethod
    def _is_operator(connection: sqlite3.Connection, owner_id: str) -> bool:
        return (
            connection.execute(
                """
            SELECT 1 FROM operator_grants WHERE owner_id = ?
            UNION ALL SELECT 1 FROM operator_maintenance_grants WHERE owner_id = ?
            UNION ALL SELECT 1 FROM account_admin_grants WHERE owner_id = ?
            UNION ALL SELECT 1 FROM server_deploy_grants WHERE owner_id = ?
            LIMIT 1
            """,
            (owner_id, owner_id, owner_id, owner_id),
            ).fetchone()
            is not None
        )

    def _account_admin(self, connection: sqlite3.Connection, token: str) -> None:
        actor = self._console_operator(connection, token)
        self._require_grant(connection, actor, "console_read")
        if not self._is_account_admin(connection, actor):
            self._deny_console("forbidden", "missing_grant")

    def console_accounts(self, token: str) -> dict:
        with self._transaction() as connection:
            self._account_admin(connection, token)
            accounts = []
            for account in self._accounts(connection):
                owner_id = account["owner_id"]
                active = not account["disabled"]
                standard = not self._is_operator(connection, owner_id)
                accounts.append(
                    {
                        "username": account["username"],
                        "disabled": not active,
                        "can_reset_password": active and standard,
                        "can_disable": active and standard,
                    }
                )
            return {"accounts": accounts}

    def account_capabilities(
        self, token: str, *, include_owner: bool = False, include_session_status: bool = False
    ) -> dict:
        with self._transaction() as connection:
            session = self._enrollment_session(
                connection, _credential_digest(token), include_session_status=include_session_status
            )
            if session is None:
                raise CollaborationError("unauthorized")
            owner_id = session["owner_id"]
            console_read = connection.execute(
                "SELECT 1 FROM operator_grants WHERE owner_id = ? AND scope = 'console_read'",
                (owner_id,),
            ).fetchone()
            return {
                "admin": console_read is not None,
                **({"room_visibility": True} if self._hidden_rooms_supported() else {}),
                **({"room_hiding": True} if self._room_hiding_supported() else {}),
                **({"room_unhiding": True} if self._room_hiding_supported() else {}),
                **({"owner_id": owner_id} if include_owner else {}),
            }

    def server_identity(self) -> str:
        """The public name of this ledger (#577). It states an identity and proves none."""
        return sha256(b"teamup-server-identity-v1\0" + self._deployment_id.encode()).hexdigest()

    def account_owner(self, token: str) -> str:
        """The account of a live enrollment-purpose session, never of an enrollment key."""
        with self._transaction() as connection:
            return self._enrollment_owner(connection, token, allow_legacy=False)

    def console_capabilities(self, token: str) -> dict:
        with self._transaction() as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            maintenance = connection.execute(
                "SELECT 1 FROM operator_maintenance_grants WHERE owner_id = ? AND scope IN ('maintenance_read', 'logs_read')",
                (owner_id,),
            ).fetchone()
            return {
                "maintenance": maintenance is not None,
                "accounts": self._is_account_admin(connection, owner_id),
                "server_updates": self._is_server_deployer(connection, owner_id),
            }

    def grant_console_read(self, username: str) -> None:
        _validate_username(username)
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            connection.execute(
                """
                INSERT INTO operator_grants (owner_id, scope, room_id)
                VALUES (?, 'console_read', NULL) ON CONFLICT DO NOTHING
                """,
                (owner_id,),
            )

    def revoke_console_read(self, username: str) -> None:
        _validate_username(username)
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            self._revoke_grant(connection, owner_id, "console_read")

    def set_maintenance_grant(self, username: str, scope: str, granted: bool) -> None:
        _validate_username(username)
        if scope not in _MAINTENANCE_SCOPES or type(granted) is not bool:
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            if granted:
                connection.execute(
                    """
                    INSERT INTO operator_maintenance_grants (owner_id, scope)
                    VALUES (?, ?) ON CONFLICT DO NOTHING
                    """,
                    (owner_id, scope),
                )
            else:
                self._revoke_grant(connection, owner_id, scope)

    def grant_transcript_read(self, username: str, room_id: str) -> None:
        room_id = _validate_room_id(room_id)
        _validate_username(username)
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            self._console_room(connection, room_id)
            connection.execute(
                """
                INSERT INTO operator_grants (owner_id, scope, room_id)
                VALUES (?, 'transcript_read', ?) ON CONFLICT DO NOTHING
                """,
                (owner_id, room_id),
            )

    def revoke_transcript_read(self, username: str, room_id: str) -> None:
        room_id = _validate_room_id(room_id)
        _validate_username(username)
        with self._transaction(write=True) as connection:
            owner_id = self._account(connection, username)["owner_id"]
            if (
                connection.execute(
                    "SELECT 1 FROM rooms WHERE room_id = ?", (room_id,)
                ).fetchone()
                is None
            ):
                raise CollaborationError("not_found")
            self._revoke_grant(connection, owner_id, "transcript_read", room_id)

    @staticmethod
    def _account(connection: sqlite3.Connection, username: str) -> sqlite3.Row:
        account = connection.execute(
            "SELECT owner_id, disabled FROM accounts WHERE username = ?", (username,)
        ).fetchone()
        if account is None:
            raise CollaborationError("not_found")
        return account

    @staticmethod
    def _revoke_account_sessions(connection: sqlite3.Connection, owner_id: str) -> None:
        # Keep issued digests so expired or revoked login tokens cannot become member tokens.
        connection.execute(
            "UPDATE account_sessions SET expires_at = 0 WHERE owner_id = ? AND expires_at != 0",
            (owner_id,),
        )

    def _start_password_check(self, username: str) -> _LoginCheck:
        with self._login_checks_lock:
            now = monotonic()
            checks = self._login_checks
            while checks and now - checks[0].started >= _LOGIN_WINDOW_SECONDS:
                checks.popleft()
            if (
                len(checks) >= _LOGIN_CHECKS_PER_WINDOW
                or sum(
                    check.username == username and not check.succeeded
                    for check in checks
                )
                >= _LOGIN_FAILURES_PER_USERNAME
            ):
                raise CollaborationError("rate_limited")
            check = _LoginCheck(username, now)
            checks.append(check)
            return check

    def login(
        self, username: str, password: str, purpose: str = "enrollment", *,
        renewal_secret: str | None = None,
    ) -> dict:
        _validate_username(username)
        _validate_password(password)
        if purpose not in _SESSION_PURPOSES:
            raise CollaborationError("invalid_request")
        renewal_digest = None
        if renewal_secret is not None:
            renewal_digest = _credential_digest(renewal_secret)
            if purpose != "enrollment" or renewal_digest is None:
                raise CollaborationError("invalid_request")
        try:
            check = self._start_password_check(username)
            with self._transaction() as connection:
                account = connection.execute(
                    """
                    SELECT owner_id, password_digest FROM accounts
                    WHERE username = ? AND disabled = 0 AND password_digest <> ''
                    """,
                    (username,),
                ).fetchone()
            digest = (
                account["password_digest"] if account else self._unknown_password_digest
            )
            with self._password_checks:
                try:
                    _PASSWORD_HASHER.verify(digest, password)
                except VerifyMismatchError:
                    raise CollaborationError("unauthorized") from None
            if account is None:
                raise CollaborationError("unauthorized")
            session = self._issue_account_session(
                account["owner_id"], digest, purpose, renewal_digest
            )
        except CollaborationError as error:
            with self._metrics_lock:
                if error.code == "rate_limited":
                    self._rate_limited_total += 1
                elif error.code == "unauthorized":
                    self._login_failures_total += 1
            raise
        with self._login_checks_lock:
            check.succeeded = True
        return session

    def _issue_account_session(
        self, owner_id: str, password_digest: str, purpose: str, renewal_digest: bytes | None
    ) -> dict:
        with self._transaction(write=True) as connection:
            if not connection.execute(
                """
                SELECT 1 FROM accounts
                WHERE owner_id = ? AND password_digest = ? AND disabled = 0
                """,
                (owner_id, password_digest),
            ).fetchone():
                raise CollaborationError("unauthorized")
            return self._insert_account_session(
                connection, owner_id, purpose, _session_now() + _SESSION_SECONDS, renewal_digest
            )

    def renew_account_session(self, token: str, renewal_secret: str) -> dict:
        token_digest = _credential_digest(token)
        secret_digest = _credential_digest(renewal_secret)
        if secret_digest is None:
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            renewal = connection.execute(
                "SELECT secret_digest FROM account_session_renewals WHERE token_digest = ?",
                (token_digest,),
            ).fetchone()
            if renewal is None or not compare_digest(renewal["secret_digest"], secret_digest):
                raise CollaborationError("unauthorized")
            now = _session_now()
            session = self._enrollment_session(
                connection, token_digest, include_session_status=True, now=now,
            )
            if session is None:
                raise CollaborationError("unauthorized")
            expires_at = session["expires_at"]
            if expires_at - now <= _SESSION_RENEWAL_WINDOW_SECONDS:
                expires_at = now + _SESSION_SECONDS
                connection.execute(
                    "UPDATE account_sessions SET expires_at = ? WHERE token_digest = ?",
                    (expires_at, token_digest),
                )
            return {"expires_at": expires_at}

    def issue_console_session(self, token: str) -> dict:
        with self._transaction(write=True) as connection:
            session = self._enrollment_session(connection, _credential_digest(token))
            if session is None:
                raise CollaborationError("unauthorized")
            owner_id = session["owner_id"]
            self._require_grant(connection, owner_id, "console_read")
            issued = self._insert_account_session(
                connection,
                owner_id,
                "console",
                min(session["expires_at"], _session_now() + 3600),
            )
            return {**issued, "username": session["username"]}

    def _insert_account_session(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        purpose: str,
        expires_at: int,
        renewal_digest: bytes | None = None,
    ) -> dict:
        while True:
            raw = token_bytes(32)
            digest = sha256(raw).digest()
            if self._legacy_owner(digest) is not None:
                continue
            collision = connection.execute(
                """
                SELECT 1 FROM members WHERE token_digest = ?
                UNION ALL SELECT 1 FROM account_sessions WHERE token_digest = ?
                UNION ALL SELECT 1 FROM revoked_session_digests WHERE token_digest = ?
                UNION ALL SELECT 1 FROM displaced_member_tokens WHERE token_digest = ?
                """,
                (digest, digest, digest, digest),
            ).fetchone()
            if collision is None:
                break
        connection.execute(
            """
            INSERT INTO account_sessions (token_digest, owner_id, expires_at, purpose)
            VALUES (?, ?, ?, ?)
            """,
            (digest, owner_id, expires_at, purpose),
        )
        if renewal_digest is not None:
            connection.execute(
                "INSERT INTO account_session_renewals (token_digest, secret_digest) VALUES (?, ?)",
                (digest, renewal_digest),
            )
        return {
            "access_token": urlsafe_b64encode(raw).decode("ascii").rstrip("="),
            "expires_at": expires_at,
        }

    def _legacy_owner(self, digest: bytes | None) -> str | None:
        owner = None
        if digest is not None:
            for candidate, expected in self._enrollment_keys.items():
                if compare_digest(digest, expected):
                    owner = candidate
        return owner

    def _enrollment_session(
        self,
        connection: sqlite3.Connection, digest: bytes | None, *,
        include_session_status: bool = False, now: int | None = None,
    ) -> sqlite3.Row | None:
        session = connection.execute(
            """
            SELECT a.owner_id, a.username, a.disabled, s.expires_at, s.purpose
            FROM account_sessions AS s JOIN accounts AS a USING (owner_id)
            WHERE s.token_digest = ?
            """,
            (digest,),
        ).fetchone()
        if session is None:
            if include_session_status and digest is not None:
                revoked = connection.execute(
                    "SELECT purpose FROM revoked_session_digests WHERE token_digest = ?",
                    (digest,),
                ).fetchone()
                if revoked is not None and revoked["purpose"] == "enrollment":
                    raise CollaborationError("session_revoked")
            return None
        if session["purpose"] != "enrollment":
            raise CollaborationError("unauthorized")
        if session["disabled"] or session["expires_at"] == 0:
            raise CollaborationError("session_revoked" if include_session_status else "unauthorized")
        if session["expires_at"] <= (_session_now() if now is None else now):
            raise CollaborationError("session_expired" if include_session_status else "unauthorized")
        return session

    def _enrollment_owner(
        self, connection: sqlite3.Connection, token: str, *, allow_legacy: bool = True
    ) -> str:
        digest = _credential_digest(token)
        session = self._enrollment_session(connection, digest)
        if session is not None:
            return session["owner_id"]
        if not allow_legacy:
            raise CollaborationError("unauthorized")
        owner = self._legacy_owner(digest)
        if (
            owner is None
            or connection.execute(
                """
            SELECT 1 FROM accounts WHERE owner_id = ?
            UNION ALL SELECT 1 FROM revoked_accounts WHERE owner_id = ?
            UNION ALL SELECT 1 FROM members WHERE token_digest = ?
            UNION ALL SELECT 1 FROM displaced_member_tokens WHERE token_digest = ?
            """,
                (owner, owner, digest, digest),
            ).fetchone()
        ):
            raise CollaborationError("unauthorized")
        return owner

    def enroll(
        self,
        enrollment_key: str,
        *,
        harness_instance_id: str,
        session_key: str,
        member_token: str,
        binding_pinned: bool | None = None,
        role_description: str | None = None,
        name: str | None = None,
        description: str | None = None,
        account_origin: dict | None = None,
    ) -> dict:
        if name is not None or description is not None:
            if (
                role_description is not None
                or not _profile_name(name)
                or not _profile_text(description, 160)
            ):
                raise CollaborationError("invalid_request")
        elif role_description is None:
            raise CollaborationError("invalid_request")
        digest = _credential_digest(member_token)
        with self._transaction(write=True) as connection:
            provisioning = account_origin is not None
            owner = self._enrollment_owner(connection, enrollment_key, allow_legacy=not provisioning)
            kind = _origin_kind(account_origin) if account_origin else None
            if kind == "normal" and binding_pinned:
                raise CollaborationError("binding_pinned")
            if (
                digest is None
                or self._legacy_owner(digest) is not None
                or connection.execute(
                    """
                    SELECT 1 FROM account_sessions WHERE token_digest = ?
                    UNION ALL SELECT 1 FROM revoked_session_digests WHERE token_digest = ?
                    """,
                    (digest, digest),
                ).fetchone()
            ):
                raise CollaborationError("invalid_request")
            existing = connection.execute(
                """
                SELECT member_id, token_digest, retired FROM members
                WHERE owner_id = ? AND harness_instance_id = ? AND session_key = ?
                """,
                (owner, harness_instance_id, session_key),
            ).fetchone()
            if existing is not None:
                if existing["retired"]:
                    raise CollaborationError("member_retired")
                if not compare_digest(existing["token_digest"], digest):
                    raise CollaborationError("conflict")
                member_id = existing["member_id"]
                if kind or binding_pinned:
                    record = _member_origin(connection, member_id)
                    if kind and (not record or record["origin"] != kind):
                        raise CollaborationError("conflict")
                    if binding_pinned and record and record["origin"] == "normal":
                        raise CollaborationError("normal_member_pinned" if provisioning else "conflict")
                # Explicit re-enrollment is a read of the original decision.
                if not kind and binding_pinned is not None:
                    connection.execute(
                        "UPDATE member_bindings SET binding_pinned = ? WHERE member_id = ? "
                        "AND (binding_pinned IS NULL OR binding_pinned = 0)",
                        (int(binding_pinned), existing["member_id"]),
                    )
                return _enrolled_profile(connection, member_id, provisioning)
            if (
                connection.execute(
                    "SELECT 1 FROM members WHERE token_digest = ?", (digest,)
                ).fetchone()
                or connection.execute(
                    "SELECT 1 FROM displaced_member_tokens WHERE token_digest = ?",
                    (digest,),
                ).fetchone()
            ):
                raise CollaborationError("conflict")
            if name is None:
                raise CollaborationError("invalid_request")

            member_id = str(self._new_id("member"))
            now_iso = self._now()
            connection.execute(
                """
                INSERT INTO members (
                    member_id, owner_id, harness_instance_id, session_key,
                    role_description, token_digest, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member_id,
                    owner,
                    harness_instance_id,
                    session_key,
                    name,
                    digest,
                    description,
                ),
            )
            connection.execute(
                """
                INSERT INTO member_bindings (
                    member_id, bound, binding_pinned, binding_epoch, wake_connected, updated_at
                ) VALUES (?, 1, ?, 1, 1, ?)
                """,
                (member_id, int(bool(binding_pinned)), now_iso),
            )
            if kind:
                _record_origin(connection, member_id, owner, kind, now_iso)
            return _enrolled_profile(connection, member_id, provisioning)

    def _owned_member(
        self, connection: sqlite3.Connection, token: str, member_id: str
    ) -> sqlite3.Row:
        owner = self._enrollment_owner(connection, token, allow_legacy=False)
        member = connection.execute(
            "SELECT owner_id, retired, role_description FROM members WHERE owner_id = ? AND member_id = ?",
            (owner, member_id),
        ).fetchone()
        if member is None:
            raise CollaborationError("not_found")
        return member

    def rename_member(self, token: str, member_id: str, role_description: str) -> dict:
        with self._transaction(write=True) as connection:
            member = self._owned_member(connection, token, member_id)
            if member["retired"]:
                raise CollaborationError("member_retired")
            if role_description == member["role_description"]:
                return _read_member_profile(connection, member_id)
            if not _profile_name(role_description):
                raise CollaborationError("invalid_request")
            connection.execute(
                "UPDATE members SET role_description = ? WHERE member_id = ?",
                (role_description, member_id),
            )
            return _read_member_profile(connection, member_id)

    def set_room_responsibility(
        self,
        token: str,
        room_id: str,
        member_id: str,
        membership_id: str,
        description: str | None,
    ) -> dict:
        if description is not None and not _profile_text(description, 160):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            if self._owned_member(connection, token, member_id)["retired"]:
                raise CollaborationError("member_retired")
            current = _room_member(connection, room_id, member_id, active=True)
            if current["membership_id"] != membership_id:
                raise CollaborationError("membership_changed")
            connection.execute(
                "UPDATE room_members SET responsibility = ? WHERE room_id = ? AND member_id = ?",
                (description, room_id, member_id),
            )
        return {"description": description}

    def _retire(self, connection: sqlite3.Connection, member_id: str, notified: set[str]) -> None:
        self._recover_member_rooms(connection, member_id, notified, reason="retired", actor=member_id)
        joined = []
        for membership in connection.execute(
            "SELECT room_id, membership_id FROM room_members WHERE member_id = ? ORDER BY room_id",
            (member_id,),
        ).fetchall():
            joined.append(membership["room_id"])
            self._log_room_event(
                connection, membership["room_id"], "member_left", actor=member_id, subject=member_id,
                detail={"membership_id": membership["membership_id"], "reason": "retired"},
            )
        connection.execute(
            """
            INSERT INTO retired_room_access (
                member_id, room_id, after_message_id, through_message_id
            )
            SELECT rm.member_id, rm.room_id,
                CASE WHEN r.history_policy = 'retained' THEN 0 ELSE rm.joined_after END,
                (SELECT last_id FROM id_counters WHERE counter = 'message_id')
            FROM room_members AS rm JOIN rooms AS r ON r.room_id = rm.room_id
            WHERE rm.member_id = ? AND rm.acked_board_version = r.version
                -- Nothing may grant access to an expired private room (#824).
                AND NOT (
                    r.visibility = 'private' AND r.archived_at IS NOT NULL
                    AND COALESCE(r.production_expires_us <= ?, 0)
                )
            """,
            (member_id, _utc_micros(self._now_datetime())),
        )
        connection.execute(
            "UPDATE members SET retired = 1 WHERE member_id = ?", (member_id,)
        )
        connection.execute(
            """
            UPDATE room_invitations SET status = 'revoked', resolved_at = ?
            WHERE invitee_member_id = ? AND status = 'pending'
            """,
            (_rfc3339(self._now_datetime()), member_id),
        )
        connection.execute(
            """
            UPDATE member_bindings
            SET bound = 0, wake_connected = 0, cooldown_until_us = NULL, updated_at = ?
            WHERE member_id = ?
            """,
            (self._now(), member_id),
        )
        connection.execute("DELETE FROM room_members WHERE member_id = ?", (member_id,))
        _liveness.forget_member(connection, member_id)
        now = _utc_micros(self._now_datetime())
        for room_id in joined:
            notified.update(self._reconcile_room_roles(connection, room_id, now, cause="retired"))
        connection.execute(
            "DELETE FROM room_command_receipts WHERE actor_member_id = ?", (member_id,)
        )
        connection.execute(
            "DELETE FROM inbox_events WHERE member_id = ? AND "
            "(acknowledged = 0 OR (kind = 'mention' AND processed_at IS NULL))",
            (member_id,),
        )
        connection.execute(
            "DELETE FROM room_departures WHERE member_id = ? AND acknowledged = 0",
            (member_id,),
        )
        connection.execute(
            "DELETE FROM task_reminders WHERE member_id = ? AND claimed_at IS NULL",
            (member_id,),
        )
        self._record_access_ended(
            connection, "member_access_ended", {"member_id": member_id, "access": "member"}
        )

    def retire_member(
        self, token: str, member_id: str, *, server_generation: str | None = None
    ) -> dict:
        notified = {member_id}
        with self._transaction(write=True) as connection:
            member = self._owned_member(connection, token, member_id)
            self._guard_sync_actor(connection, member_id, None, server_generation)
            if not member["retired"]:
                self._retire(connection, member_id, notified)
        self._notify(notified)
        return self._with_sync_generation(
            {"member_id": member_id, "retired": True}, server_generation
        )

    @staticmethod
    def _retirement_receipt(member: sqlite3.Row) -> dict:
        return {
            "member_id": member["member_id"],
            "role_description": member["role_description"],
            "retired": True,
        }

    @staticmethod
    def _with_sync_generation(receipt: dict, server_generation: str | None) -> dict:
        if server_generation is not None:
            return {**receipt, "server_generation": server_generation}
        return receipt

    def retire_self(
        self, token: str, *, expected_member_id: str | None = None,
        server_generation: str | None = None,
    ) -> dict:
        if (expected_member_id is None) != (server_generation is None):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            member = _member(connection, token, include_retired=True)
            self._guard_sync_actor(
                connection, member["member_id"], expected_member_id, server_generation
            )
            notified = {member["member_id"]}
            if not member["retired"]:
                self._retire(connection, member["member_id"], notified)
        self._notify(notified)
        return self._with_sync_generation(self._retirement_receipt(member), server_generation)

    def member_retirement(
        self, token: str, *, expected_member_id: str | None = None,
        server_generation: str | None = None,
    ) -> dict:
        if (expected_member_id is None) != (server_generation is None):
            raise CollaborationError("invalid_request")
        with self._transaction() as connection:
            member = _member(connection, token, include_retired=True)
            self._guard_sync_actor(
                connection, member["member_id"], expected_member_id, server_generation
            )
            if not member["retired"]:
                raise CollaborationError("not_found")
        return self._with_sync_generation(self._retirement_receipt(member), server_generation)

    def _authorize_archive(
        self, connection: sqlite3.Connection, token: str, member_id: str
    ) -> None:
        if not self._owned_member(connection, token, member_id)["retired"]:
            raise CollaborationError("not_found")

    def list_retired_conversations(self, token: str, member_id: str) -> dict:
        with self._transaction() as connection:
            self._authorize_archive(connection, token, member_id)
            now_us = _utc_micros(self._now_datetime())
            conversations = connection.execute(
                """
                SELECT 'room' AS kind, r.room_id AS conversation_id, r.name AS label
                FROM retired_room_access AS a JOIN rooms AS r ON r.room_id = a.room_id
                WHERE a.member_id = ?
                    AND {visible}
                    AND NOT (
                        r.visibility = 'private'
                        AND (
                            r.purged_at IS NOT NULL
                            OR (r.archived_at IS NOT NULL AND r.production_expires_us IS NOT NULL AND r.production_expires_us <= ?)
                        )
                    )
                UNION ALL
                SELECT 'dm', d.dm_id, peer.role_description
                FROM dms AS d JOIN members AS peer ON peer.member_id =
                    CASE WHEN d.member_low = ? THEN d.member_high ELSE d.member_low END
                WHERE ? IN (d.member_low, d.member_high)
                ORDER BY kind DESC, label, conversation_id
                """.format(visible=_visible_to_sql(
                    "r.room_id", _OWNER_OF_MEMBER.format(member="a.member_id")
                )),
                (member_id, now_us, member_id, member_id),
            )
            return {"conversations": [dict(row) for row in conversations]}

    def retired_history(
        self,
        token: str,
        member_id: str,
        kind: str,
        conversation_id: str,
        before: int | None,
        limit: int,
    ) -> dict:
        upper = None if before is None or before > _SQLITE_MAX_ID else before
        with self._transaction() as connection:
            self._authorize_archive(connection, token, member_id)
            if kind == "room":
                bounds = connection.execute(
                    """
                    SELECT a.after_message_id, a.through_message_id,
                        r.visibility, r.archived_at, r.production_expires_us, r.purged_at
                    FROM retired_room_access AS a JOIN rooms AS r ON r.room_id = a.room_id
                    WHERE a.member_id = ? AND a.room_id = ?
                    """,
                    (member_id, conversation_id),
                ).fetchone()
                if (
                    bounds is None
                    or _is_private_room_production_expired(bounds, _utc_micros(self._now_datetime()))
                    or _hidden_from(
                        connection, conversation_id, _member_owner(connection, member_id)
                    )
                ):
                    raise CollaborationError("not_found")
                rows = _room_transcript(
                    connection,
                    conversation_id,
                    after=bounds["after_message_id"],
                    through=bounds["through_message_id"],
                    before=upper,
                    limit=limit,
                    newest_first=True,
                )
                return {
                    "messages": [
                        {**_room_message(row), **_retired_sender(row)} for row in rows
                    ]
                }
            if kind != "dm":
                raise CollaborationError("invalid_request")
            _dm_participant(connection, conversation_id, member_id)
            rows = connection.execute(
                f"""
                SELECT {_DM_MESSAGE}, sender.retired AS sender_retired
                FROM messages AS m JOIN members AS sender
                    ON sender.member_id = m.sender_member_id
                WHERE m.dm_id = ? AND (m.message_id < ? OR ? IS NULL)
                ORDER BY m.message_id DESC LIMIT ?
                """,
                (conversation_id, upper, upper, limit),
            ).fetchall()
            return {
                "messages": [
                    {
                        **{field: row[field] for field in _DM_EVENT_MESSAGE},
                        **_retired_sender(row),
                    }
                    for row in reversed(rows)
                ]
            }

    def get_member(
        self,
        token: str,
        *,
        include_owner: bool = False,
        include_binding: bool = False,
        include_wake_batches: bool = False,
        include_dm_index: bool = False,
    ) -> dict:
        with self._transaction() as connection:
            member = _member(connection, token)
            profile = _read_member_profile(connection, member["member_id"])
            if include_owner:
                profile["owner_id"] = member["owner_id"]
            if include_binding:
                binding = _binding_row(connection, member["member_id"])
                profile.update(_binding_details(binding, _utc_micros(self._now_datetime())))
                if include_wake_batches:
                    profile["wake_batches"] = True
            if include_dm_index:
                profile["dm_index"] = True
            return profile

    def authorized_tokens(self, tokens: Iterable[str]) -> frozenset[str]:
        """Return the member tokens that ``get_member`` would accept, from one snapshot."""
        digests = {_credential_digest(token): token for token in tokens}
        digests.pop(None, None)
        accepted: set[str] = set()
        with self._transaction() as connection:
            for chunk in batched(digests, _AUTHORIZATION_BATCH):
                marks = ", ".join("?" * len(chunk))
                accepted.update(
                    digests[row["token_digest"]]
                    for row in connection.execute(
                        _authorized_members("token_digest", f"token_digest IN ({marks})"),
                        (*chunk, False),
                    )
                )
        return frozenset(accepted)

    def record_member_origin(self, token: str, member_id: str, fields: dict) -> dict:
        with self._transaction(write=True) as connection:
            member = self._owned_member(connection, token, member_id)
            if member["retired"]:
                raise CollaborationError("member_retired")
            if _member_origin(connection, member_id) is not None:
                raise CollaborationError("conflict")
            return _record_origin(connection, member_id, member["owner_id"], _origin_kind(fields), self._now())

    def record_member_origins(self, token: str, members: list) -> dict:
        with self._transaction() as connection:
            self._enrollment_owner(connection, token, allow_legacy=False)
        if not 1 <= len(members) <= 100:
            raise CollaborationError("invalid_request")
        # Validate the whole frame before committing any individual decision.
        seen: set[str] = set()
        entries = []
        for entry in members:
            fields = dict(entry) if isinstance(entry, dict) else {}
            raw = fields.pop("member_id", None)
            try:
                member_id = _origin_identifier(raw)
            except CollaborationError:
                member_id = None
            if member_id is not None:
                if member_id in seen:
                    raise CollaborationError("invalid_request")
                seen.add(member_id)
            entries.append((member_id, fields))

        results = []
        for member_id, fields in entries:
            try:
                if member_id is None:
                    raise CollaborationError("invalid_request")
                self.record_member_origin(token, member_id, fields)
            except CollaborationError as exc:
                if exc.code not in {"conflict", "member_retired", "binding_pinned", "not_found", "invalid_request"}:
                    raise
                results.append({"member_id": member_id, "status": "refused", "code": exc.code})
            else:
                results.append({"member_id": member_id, "status": "recorded"})
        return {"results": results}

    def list_account_members(self, token: str, *, include_origin: bool = False) -> dict:
        with self._transaction() as connection:
            owner = self._enrollment_owner(connection, token, allow_legacy=False)
            now_us = _utc_micros(self._now_datetime())
            rows = connection.execute(
                f"""
                SELECT {_MEMBER_PROFILE}, m.harness_instance_id, m.session_key, b.*, o.origin
                FROM {_PROFILE_TABLES} JOIN member_bindings AS b ON b.member_id = m.member_id
                LEFT JOIN member_origins AS o ON o.member_id = m.member_id
                WHERE m.owner_id = ? AND m.retired = 0 AND m.member_id != ?
                ORDER BY m.member_id
                """,
                (owner, TEAMUP_MEMBER_ID),
            )
            return {"members": [
                {**_member_profile(row), "name": row["role_description"], "description": row["description"],
                 **_binding_details(row, now_us),
                 **({"origin": row["origin"] or "unknown"} if include_origin else {})}
                for row in rows
            ]}

    def release_member_binding(self, account_token: str, member_token: str) -> dict:
        digest = _credential_digest(member_token)
        with self._transaction(write=True) as connection:
            owner = self._enrollment_owner(connection, account_token, allow_legacy=False)
            member = connection.execute(
                "SELECT member_id FROM members WHERE owner_id = ? AND token_digest = ?",
                (owner, digest),
            ).fetchone()
            if member is None:
                # A lost success response can be recovered even after the successor binds.
                receipt = connection.execute(
                    """
                    SELECT d.member_id, d.binding_epoch FROM displaced_member_tokens AS d
                    JOIN members AS m USING (member_id)
                    WHERE d.token_digest = ? AND d.kind = 'released'
                        AND m.owner_id = ? AND m.retired = 0
                    """, (digest, owner),
                ).fetchone()
                if receipt is None:
                    raise CollaborationError("unauthorized")
                return {**dict(receipt), "released": True}
            binding = _binding_row(connection, member["member_id"])
            result = self._release_binding(connection, binding, owner_action=False, override=False)
        self._notify((result["member_id"],))
        return result

    def owner_release_member_binding(
        self, account_token: str, member_id: str, binding_epoch: int, *, owner_override: bool = False
    ) -> dict:
        with self._transaction(write=True) as connection:
            self._owned_member(connection, account_token, member_id)
            binding = _binding_row(connection, member_id)
            if binding["binding_epoch"] != binding_epoch:
                raise CollaborationError("binding_changed")
            result = self._release_binding(connection, binding, owner_action=True, override=owner_override)
        self._notify((member_id,))
        return result

    def _release_binding(
        self, connection: sqlite3.Connection, binding: sqlite3.Row, *, owner_action: bool, override: bool
    ) -> dict:
        if binding["retired"]:
            raise CollaborationError("member_retired")
        if not binding["bound"]:
            raise CollaborationError("binding_unbound")
        now = self._now_datetime()
        _check_binding_cooldown(binding, _utc_micros(now), override)
        if not owner_action and binding["binding_pinned"] != 0:
            raise CollaborationError("binding_pinned")
        member_id = binding["member_id"]
        epoch = binding["binding_epoch"] + 1
        self._unbind(connection, binding, epoch, _rfc3339(now))
        self._record_binding_ended(connection, member_id, epoch)
        return {"member_id": member_id, "released": True, "binding_epoch": epoch}

    def _record_binding_ended(
        self, connection: sqlite3.Connection, member_id: str, epoch: int
    ) -> None:
        """Only for a session whose token really ended, not for a binding that goes on."""
        self._record_access_ended(
            connection, "member_access_ended",
            {"member_id": member_id, "access": "binding", "binding_epoch": epoch},
        )

    @staticmethod
    def _unbind(
        connection: sqlite3.Connection, binding: sqlite3.Row, epoch: int, now: str
    ) -> None:
        """End the token of a bound member and leave it without a session."""
        member_id = binding["member_id"]
        connection.execute(
            """
            INSERT INTO displaced_member_tokens (
                token_digest, member_id, binding_epoch, kind, previous_harness, previous_session_key, at
            ) VALUES (?, ?, ?, 'released', ?, ?, ?)
            """,
            (binding["token_digest"], member_id, epoch, binding["harness_instance_id"],
             binding["session_key"], now),
        )
        # The original members table requires a unique non-null binding. The empty
        # harness name and a 17-byte digest cannot be supplied by an enrollment.
        connection.execute(
            "UPDATE members SET harness_instance_id = '', session_key = ?, token_digest = ? "
            "WHERE member_id = ?", (member_id, _unbound_digest(member_id), member_id),
        )
        connection.execute(
            """
            UPDATE member_bindings SET bound = 0, binding_pinned = 0, binding_epoch = ?, wake_connected = 0,
                cooldown_until_us = NULL, updated_at = ? WHERE member_id = ?
            """, (epoch, now, member_id),
        )
        connection.execute("DELETE FROM leadership_heartbeats WHERE member_id = ?", (member_id,))

    def bind_member(
        self,
        token: str,
        member_id: str,
        *,
        harness_instance_id: str,
        session_key: str,
        member_token: str,
        force: bool = False,
        connect_wake: bool = True,
        owner_action: bool = False,
        owner_override: bool = False,
        binding_pinned: bool | None = None,
    ) -> dict:
        if (owner_override or binding_pinned is not None) and not owner_action:
            raise CollaborationError("invalid_request")
        if (
            not isinstance(harness_instance_id, str)
            or not 1 <= len(harness_instance_id) <= 128
            or not harness_instance_id.strip()
            or not isinstance(session_key, str)
            or not 1 <= len(session_key) <= 128
            or not session_key.strip()
        ):
            raise CollaborationError("invalid_request")
        digest = _credential_digest(member_token)
        notified: tuple[str, ...] = ()
        with self._transaction(write=True) as connection:
            owner = self._enrollment_owner(connection, token, allow_legacy=False)
            if (
                digest is None
                or self._legacy_owner(digest) is not None
                or connection.execute(
                    """
                    SELECT 1 FROM account_sessions WHERE token_digest = ?
                    UNION ALL SELECT 1 FROM revoked_session_digests WHERE token_digest = ?
                    """,
                    (digest, digest),
                ).fetchone()
            ):
                raise CollaborationError("invalid_request")
            target = connection.execute(
                """
                SELECT member_id, owner_id, harness_instance_id, session_key,
                    token_digest, retired
                FROM members
                WHERE owner_id = ? AND member_id = ?
                """,
                (owner, member_id),
            ).fetchone()
            if target is None:
                raise CollaborationError("not_found")
            if target["retired"]:
                raise CollaborationError("member_retired")
            now = self._now_datetime()
            now_us = _utc_micros(now)
            now_iso = _rfc3339(now)
            binding = _binding_row(connection, member_id)
            pin = binding_pinned
            if pin is None and binding["binding_pinned"] is not None:
                pin = bool(binding["binding_pinned"])
            currently_bound = (
                bool(binding["bound"]) and target["harness_instance_id"] != ""
            )
            same_session = currently_bound and (
                target["harness_instance_id"],
                target["session_key"],
            ) == (harness_instance_id, session_key)
            same_binding = same_session and compare_digest(target["token_digest"], digest)
            if pin and not (same_binding and binding["binding_pinned"]):
                record = _member_origin(connection, member_id)
                if record and record["origin"] == "normal":
                    raise CollaborationError("normal_member_pinned")
            if same_binding:
                change_wake = bool(binding["wake_connected"]) != connect_wake
                change_pin = binding["binding_pinned"] != pin
                if force and (change_wake or change_pin):
                    _check_binding_cooldown(binding, now_us, owner_override)
                if change_wake:
                    self._set_wake(connection, member_id, connect_wake, now_iso)
                if change_pin:
                    connection.execute(
                        "UPDATE member_bindings SET binding_pinned = ?, updated_at = ? WHERE member_id = ?",
                        (pin, now_iso, member_id),
                    )
                cooldown_until, remaining = _cooldown_projection(binding["cooldown_until_us"], now_us)
                displaced = connection.execute(
                    "SELECT 1 FROM displaced_member_tokens WHERE member_id = ? "
                    "AND binding_epoch = ? AND kind = 'displaced'",
                    (member_id, binding["binding_epoch"]),
                ).fetchone()
                return {
                    **_read_member_profile(connection, member_id),
                    "binding_epoch": binding["binding_epoch"],
                    "binding_pinned": pin,
                    "wake_connected": connect_wake,
                    "displaced": displaced is not None,
                    "cooldown_until": cooldown_until,
                    "cooldown_remaining_seconds": remaining,
                }
            if currently_bound and force:
                _check_binding_cooldown(binding, now_us, owner_override)
            if same_session:
                raise CollaborationError("conflict")
            if currently_bound:
                if not force:
                    raise CollaborationError("binding_in_use")
                if not owner_action and binding["binding_pinned"] != 0:
                    raise CollaborationError("binding_pinned")
            if connection.execute(
                """
                SELECT 1 FROM members
                WHERE owner_id = ? AND harness_instance_id = ? AND session_key = ?
                    AND member_id != ?
                """,
                (owner, harness_instance_id, session_key, member_id),
            ).fetchone():
                raise CollaborationError("conflict")
            if (
                connection.execute(
                    "SELECT 1 FROM members WHERE token_digest = ?", (digest,)
                ).fetchone()
                or connection.execute(
                    "SELECT 1 FROM displaced_member_tokens WHERE token_digest = ?",
                    (digest,),
                ).fetchone()
            ):
                raise CollaborationError("conflict")
            new_cooldown_us = now_us + _BINDING_COOLDOWN_MICROS if currently_bound else None
            new_epoch = int(binding["binding_epoch"]) + 1
            if currently_bound:
                connection.execute(
                    """
                    INSERT INTO displaced_member_tokens (
                        token_digest, member_id, binding_epoch, kind,
                        previous_harness, previous_session_key,
                        displaced_by_harness, displaced_by_session_key,
                        at, cooldown_until_us
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target["token_digest"],
                        member_id,
                        new_epoch,
                        "displaced",
                        target["harness_instance_id"],
                        target["session_key"],
                        harness_instance_id,
                        session_key,
                        now_iso,
                        new_cooldown_us,
                    ),
                )
                notified = (member_id,)
            connection.execute(
                """
                UPDATE members
                SET harness_instance_id = ?, session_key = ?, token_digest = ?
                WHERE member_id = ?
                """,
                (harness_instance_id, session_key, digest, member_id),
            )
            connection.execute(
                """
                UPDATE member_bindings
                SET bound = 1, binding_pinned = ?, binding_epoch = ?, wake_connected = ?,
                    cooldown_until_us = ?, updated_at = ?
                WHERE member_id = ?
                """,
                (
                    pin,
                    new_epoch,
                    int(bool(connect_wake)),
                    new_cooldown_us,
                    now_iso,
                    member_id,
                ),
            )
            connection.execute(
                "DELETE FROM leadership_heartbeats WHERE member_id = ?", (member_id,)
            )
            profile = _read_member_profile(connection, member_id)
            cooldown_until, remaining = _cooldown_projection(new_cooldown_us, now_us)
            if currently_bound:  # Otherwise there was no token to end.
                self._record_binding_ended(connection, member_id, new_epoch)
        if notified:
            self._notify(notified)
        return {
            **profile,
            "binding_epoch": new_epoch,
            "binding_pinned": pin,
            "wake_connected": bool(connect_wake),
            "displaced": currently_bound,
            "cooldown_until": cooldown_until,
            "cooldown_remaining_seconds": remaining,
        }

    def set_member_wake(self, token: str, connected: bool) -> dict:
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            member_id = member["member_id"]
            now_iso = self._now()
            binding = _binding_row(connection, member_id)
            self._set_wake(connection, member_id, connected, now_iso)
            return {
                "member_id": member_id,
                "wake_connected": bool(connected),
                "binding_epoch": int(binding["binding_epoch"]),
            }

    @staticmethod
    def _set_wake(connection: sqlite3.Connection, member_id: str, connected: bool, now: str) -> None:
        connection.execute(
            "UPDATE member_bindings SET wake_connected = ?, updated_at = ? WHERE member_id = ?",
            (int(connected), now, member_id),
        )
        if not connected:
            connection.execute(
                "UPDATE leadership_heartbeats SET reachability = ? WHERE member_id = ?",
                (json.dumps({"state": "disabled", "rooms": []}), member_id),
            )

    def member_displacement(self, token: str) -> dict:
        digest = _credential_digest(token)
        if digest is None:
            raise CollaborationError("unauthorized")
        with self._transaction() as connection:
            current = connection.execute(
                """
                SELECT m.retired, COALESCE(a.disabled, 0) AS disabled
                FROM members AS m
                LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
                WHERE m.token_digest = ?
                """,
                (digest,),
            ).fetchone()
            if current is not None:
                if current["disabled"]:
                    raise CollaborationError("unauthorized")
                raise CollaborationError("not_found")
            row = connection.execute(
                """
                SELECT d.member_id, d.binding_epoch, d.kind,
                    d.previous_harness, d.previous_session_key,
                    d.displaced_by_harness, d.displaced_by_session_key,
                    d.at, d.cooldown_until_us,
                    m.role_description, m.description, m.retired,
                    COALESCE(a.disabled, 0) AS disabled
                FROM displaced_member_tokens AS d
                JOIN members AS m ON m.member_id = d.member_id
                LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
                WHERE d.token_digest = ?
                """,
                (digest,),
            ).fetchone()
            if row is None or row["disabled"]:
                raise CollaborationError("unauthorized")
            if row["retired"]:
                raise CollaborationError("not_found")
            now_us = _utc_micros(self._now_datetime())
            cooldown_until, remaining = _cooldown_projection(
                row["cooldown_until_us"], now_us
            )
            result = {
                "member_id": row["member_id"],
                "role_description": row["role_description"],
                "kind": row["kind"],
                "binding_epoch": int(row["binding_epoch"]),
                "previous_harness": row["previous_harness"],
                "previous_session_key": row["previous_session_key"],
                "displaced_by_harness": row["displaced_by_harness"],
                "displaced_by_session_key": row["displaced_by_session_key"],
                "at": row["at"],
                "cooldown_until": cooldown_until,
                "cooldown_remaining_seconds": remaining,
            }
            result["name"] = row["role_description"]
            if row["description"] is not None:
                result["description"] = row["description"]
            return result

    def authorized_presence_scope(self, token: str) -> dict[str, frozenset[str]]:
        """Rooms shared with each visible member (the caller's own rooms for itself)."""
        return {key: frozenset(item.rooms) for key, item in self.authorized_presence_bindings(token).items()}

    def authorized_presence_bindings(self, token: str) -> dict[str, PresenceBinding]:
        """Read room visibility and the current wake binding in one authorization snapshot."""
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            # A membership row is not enough in a hidden family: a revoked account's
            # member can keep one in an archived child. A shared hidden room counts
            # only while both accounts may still be told about it, by the rule that
            # decides who is served a notice about the room. Other rooms are unchanged.
            own_listed = _notice_visible_sql("shared", _OWNER_OF_MEMBER.format(member="own.member_id"))
            peer_listed = _notice_visible_sql("shared", _OWNER_OF_MEMBER.format(member="peer.member_id"))
            rows = connection.execute(
                f"""
                WITH visible(member_id, room_id) AS (
                    SELECT ?, NULL
                    UNION
                    SELECT peer.member_id, own.room_id FROM room_members AS own
                    JOIN room_members AS peer ON peer.room_id = own.room_id
                    JOIN rooms AS shared ON shared.room_id = own.room_id
                    WHERE own.member_id = ? AND {own_listed} AND {peer_listed}
                )
                SELECT v.member_id, v.room_id, b.binding_epoch, b.wake_connected
                FROM visible AS v JOIN members AS m USING (member_id)
                JOIN member_bindings AS b USING (member_id)
                WHERE m.retired = 0 AND NOT EXISTS (
                    SELECT 1 FROM accounts WHERE owner_id = m.owner_id AND disabled = 1
                ) AND NOT EXISTS (
                    SELECT 1 FROM revoked_accounts WHERE owner_id = m.owner_id
                )
                ORDER BY v.member_id
                """, (member_id, member_id),
            )
            scope: dict[str, PresenceBinding] = {}
            for row in rows:
                record = scope.get(row["member_id"])
                if record is None:
                    scope[row["member_id"]] = record = PresenceBinding(
                        row["binding_epoch"], bool(row["wake_connected"]), set()
                    )
                if row["room_id"] is not None:
                    record.rooms.add(row["room_id"])
            return scope

    def search_members(self, token: str, query: str) -> list[dict]:
        with self._transaction() as connection:
            _member(connection, token)
            connection.create_function(
                "teamup_casefold", 1, str.casefold, deterministic=True
            )
            rows = connection.execute(
                f"""
                SELECT {_MEMBER_PROFILE} FROM {_PROFILE_TABLES}
                WHERE m.retired = 0
                    AND NOT EXISTS (SELECT 1 FROM revoked_accounts WHERE owner_id = m.owner_id)
                    AND (
                    instr(teamup_casefold(m.role_description), :query) > 0
                    OR instr(teamup_casefold(COALESCE(m.description, '')), :query) > 0
                )
                ORDER BY m.member_id LIMIT 100
                """,
                {"query": query.casefold()},
            )
            return [_member_profile(row) for row in rows]

    def console_maintenance_snapshot(self, token: str) -> SourceSnapshot:
        with self._transaction() as connection:
            self._maintenance_operator(connection, token, "maintenance_read")
            return self._maintenance_observations.read(
                partial(self._collect_maintenance_values, connection)
            )

    def _collect_maintenance_values(
        self, connection: sqlite3.Connection
    ) -> dict | None:
        try:
            sampled_at = self._now_datetime()
            db_size = self._db_path.stat().st_size
            with suppress(FileNotFoundError):
                wal = self._db_path.with_name(f"{self._db_path.name}-wal")
                db_size += wal.stat().st_size
            schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
            counts = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM members WHERE member_id != :teamup) AS members_stored,
                    (SELECT COUNT(*) FROM rooms) AS team_rooms_stored,
                    (SELECT COUNT(*) FROM messages WHERE room_id IS NOT NULL)
                        AS messages_stored
                """,
                {"teamup": TEAMUP_MEMBER_ID},
            ).fetchone()
            pending = self._pending_room_load(connection, sampled_at)
        except OSError:
            return None
        except sqlite3.Error as error:
            self._record_sqlite_busy(error)
            return None

        with self._metrics_lock:
            return {
                **dict(counts),
                **pending,
                "db_size_bytes": db_size,
                "schema_version": schema_version,
                "sqlite_busy_errors_total": self._sqlite_busy_errors_total,
                "transactions_total": self._transactions_total,
                "transaction_duration_seconds_total": self._transaction_duration_seconds_total,
                "login_failures_total": self._login_failures_total,
                "rate_limited_total": self._rate_limited_total,
                "authorization_denials_total": self._authorization_denials.copy(),
            }

    def console_room_load(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            self._maintenance_operator(connection, token, "maintenance_read")
            self._console_room(connection, room_id)
            sampled_at = self._now_datetime()
            room = {
                "room_id": room_id,
                **self._operator_hidden_mark(connection, room_id),
                "sampled_at": None,
                "state": "unavailable",
                "member_count": None,
                "messages_stored": None,
                "pending_inbox_events": None,
                "oldest_pending_age_seconds": None,
                "last_activity_at": None,
                "load_rates": None,
            }
            try:
                pending = self._pending_room_load(connection, sampled_at, room_id)
                counts = connection.execute(
                    """
                    SELECT
                        COALESCE(json_array_length(r.archive_roster),
                            (SELECT COUNT(*) FROM room_members WHERE room_id = r.room_id)
                        ) AS member_count,
                        (SELECT COUNT(*) FROM messages WHERE room_id = :room_id)
                            AS messages_stored,
                        (SELECT teamup_expiry_micros(at) FROM room_activity
                            WHERE room_id = :room_id AND teamup_expiry_micros(at) IS NOT NULL
                            ORDER BY activity_id DESC LIMIT 1) AS last_activity_micros
                    FROM rooms AS r WHERE r.room_id = :room_id
                    """,
                    {"room_id": room_id},
                ).fetchone()
            except sqlite3.Error as error:
                self._record_sqlite_busy(error)
                return {"room": room}

            last_activity = counts["last_activity_micros"]
            room.update(
                **pending,
                sampled_at=_rfc3339(sampled_at),
                state="fresh",
                member_count=counts["member_count"],
                messages_stored=counts["messages_stored"],
                last_activity_at=(
                    _rfc3339(_EPOCH + timedelta(microseconds=last_activity))
                    if last_activity is not None
                    else None
                ),
            )
            return {"room": room}

    @staticmethod
    def _pending_room_load(
        connection: sqlite3.Connection, sampled_at: datetime, room_id: str | None = None
    ) -> dict:
        room_filter = "" if room_id is None else "AND r.room_id = ?"
        parameters = () if room_id is None else (room_id,)
        pending = connection.execute(
            f"""
            SELECT COUNT(*) AS pending_inbox_events,
                MIN(teamup_expiry_micros(m.created_at)) AS oldest_micros
            FROM inbox_events AS e JOIN messages AS m USING (message_id)
            JOIN rooms AS r ON r.room_id = m.room_id
            WHERE e.acknowledged = 0 AND r.archived_at IS NULL {room_filter}
            """,
            parameters,
        ).fetchone()
        oldest = pending["oldest_micros"]
        return {
            "pending_inbox_events": pending["pending_inbox_events"],
            "oldest_pending_age_seconds": (
                max(0.0, (_utc_micros(sampled_at) - oldest) / 1_000_000)
                if oldest is not None
                else None
            ),
        }

    def authorize_console_logs(self, token: str) -> None:
        with self._transaction() as connection:
            self._maintenance_operator(connection, token, "logs_read")

    def audit_console_logs(
        self,
        token: str,
        *,
        since: str,
        until: str,
        component: str | None,
        result_count: int,
    ) -> None:
        with self._transaction(write=True) as connection:
            operator_id = self._maintenance_operator(connection, token, "logs_read")
            start = _expiry_micros(since)
            end = _expiry_micros(until)
            if (
                start is None
                or end is None
                or not 0 < end - start <= _LOG_WINDOW_MICROS
                or (component is not None and component not in _LOG_COMPONENTS)
                or type(result_count) is not int
                or not 0 <= result_count <= _LOG_RESULT_LIMIT
            ):
                raise CollaborationError("invalid_request")
            connection.execute(
                """
                INSERT INTO log_access_audit (
                    owner_id, window_since, window_until, component, result_count, at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    operator_id,
                    _rfc3339(_EPOCH + timedelta(microseconds=start)),
                    _rfc3339(_EPOCH + timedelta(microseconds=end)),
                    component,
                    result_count,
                    self._now(),
                ),
            )

    def _maintenance_operator(
        self, connection: sqlite3.Connection, token: str, scope: str
    ) -> str:
        owner_id = self._console_operator(connection, token)
        self._require_grant(connection, owner_id, "console_read")
        grant = connection.execute(
            "SELECT 1 FROM operator_maintenance_grants WHERE owner_id = ? AND scope = ?",
            (owner_id, scope),
        ).fetchone()
        if grant is None:
            self._deny_console("forbidden", "missing_grant")
        return owner_id

    def list_console_rooms(self, token: str) -> dict:
        with self._transaction() as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            now_us = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT r.room_id, r.name, r.archived_at, r.archive_reason, r.visible_to_enabled,
                    COALESCE(json_array_length(r.archive_roster),
                        (SELECT COUNT(*) FROM room_members AS rm WHERE rm.room_id = r.room_id)
                    ) AS member_count,
                    la.kind AS last_kind, la.at AS last_at,
                    la.message_id AS last_message_id
                FROM rooms AS r
                LEFT JOIN room_activity AS la ON la.activity_id = (
                    SELECT MAX(activity_id) FROM room_activity WHERE room_id = r.room_id
                )
                WHERE NOT (
                    r.visibility = 'private'
                    AND (
                        r.purged_at IS NOT NULL
                        OR (r.archived_at IS NOT NULL AND r.production_expires_us IS NOT NULL AND r.production_expires_us <= ?)
                    )
                )
                ORDER BY r.room_id
                """,
                (now_us,),
            )
            return {
                "rooms": [
                    {
                        "room_id": row["room_id"],
                        "name": row["name"],
                        "member_count": row["member_count"],
                        "last_activity": _activity_summary(row, "last_"),
                        **_archive_metadata(row),
                        **({"visible_to_enabled": True} if row["visible_to_enabled"] else {}),
                    }
                    for row in rows
                ]
            }

    def console_room_detail(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            room = self._console_room(connection, room_id)
            roster = (
                json.loads(room["archive_roster"]) if room["archived_at"] is not None
                else self._room_roster(connection, room_id)
            )
            room_last = connection.execute(
                """
                SELECT kind AS last_kind, at AS last_at, message_id AS last_message_id
                FROM room_activity
                WHERE room_id = ? ORDER BY activity_id DESC LIMIT 1
                """,
                (room_id,),
            ).fetchone()
            latest = {
                row["actor_member_id"]: row
                for row in connection.execute(
                    """
                    SELECT a.actor_member_id, a.kind AS last_kind, a.at AS last_at,
                        a.message_id AS last_message_id
                    FROM room_activity AS a
                    JOIN (
                        SELECT actor_member_id, MAX(activity_id) AS activity_id
                        FROM room_activity WHERE room_id = ?
                        GROUP BY actor_member_id
                    ) AS recent ON recent.activity_id = a.activity_id
                    """,
                    (room_id,),
                )
            }
            granted = connection.execute(
                """
                SELECT 1 FROM operator_grants
                WHERE owner_id = ? AND scope = 'transcript_read' AND room_id = ?
                """,
                (owner_id, room_id),
            ).fetchone()
            return {
                "room": {
                    "room_id": room_id,
                    "name": room["name"],
                    "member_count": len(roster),
                    **_archive_metadata(room),
                    **_child_metadata(_child_row(connection, room_id)),
                    "last_activity": _activity_summary(room_last, "last_"),
                    **self._operator_hidden_mark(connection, room_id),
                },
                "members": [
                    {
                        "member_id": row["member_id"],
                        "role_description": row["role_description"],
                        "board_state": (
                            "acknowledged"
                            if row["acked_board_version"] == room["version"]
                            else "awaiting"
                        ),
                        "last_activity": _activity_summary(
                            latest.get(row["member_id"]), "last_"
                        ),
                        "harness_state": "unknown",
                    }
                    for row in roster
                ],
                "transcript_allowed": granted is not None,
            }

    def console_timeline(
        self, token: str, room_id: str, after: int, limit: int
    ) -> dict:
        with self._transaction() as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            self._console_room(connection, room_id)
            rows = connection.execute(
                f"""
                SELECT {_ACTIVITY} FROM room_activity
                WHERE room_id = ? AND activity_id > ?
                ORDER BY activity_id LIMIT ?
                """,
                (room_id, min(max(after, 0), _SQLITE_MAX_ID), limit),
            ).fetchall()
            return {
                "activities": [self._activity_payload(row) for row in rows],
                **self._operator_hidden_mark(connection, room_id),
            }

    def console_room_log(
        self, token: str, room_id: str, after: int, limit: int
    ) -> dict:
        """Admin-only room log page, authorized and paged exactly like the Timeline."""
        with self._transaction() as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            self._console_room(connection, room_id)
            rows = connection.execute(
                """
                SELECT log_id, room_id, at, kind, actor_member_id, subject_member_id, detail
                FROM room_log WHERE room_id = ? AND log_id > ?
                ORDER BY log_id LIMIT ?
                """,
                (room_id, min(max(after, 0), _SQLITE_MAX_ID), limit),
            ).fetchall()
            entries = [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]
            # Former members leave the roster, so the page names every member it
            # references (display names only, never message or Board text).
            referenced = {
                value
                for entry in entries
                for value in (
                    entry["actor_member_id"], entry["subject_member_id"],
                    entry["detail"].get("from"), entry["detail"].get("to"),
                )
                if isinstance(value, str)
            }
            names = connection.execute(
                """
                SELECT member_id, role_description FROM members
                WHERE member_id IN (SELECT value FROM json_each(?)) ORDER BY member_id
                """,
                (json.dumps(sorted(referenced)),),
            )
            return {
                "entries": entries,
                "members": {row["member_id"]: row["role_description"] for row in names},
                **self._operator_hidden_mark(connection, room_id),
            }

    def console_transcript(
        self, token: str, room_id: str, before: int | None, limit: int
    ) -> dict:
        with self._transaction(write=True) as connection:
            owner_id = self._console_operator(connection, token)
            self._require_grant(connection, owner_id, "console_read")
            self._console_room(connection, room_id)
            self._require_grant(connection, owner_id, "transcript_read", room_id)
            cursor = None if before is None or before > _SQLITE_MAX_ID else before
            boundary = "" if cursor is None else "AND m.message_id < ?"
            parameters = (room_id,) if cursor is None else (room_id, cursor)
            rows = connection.execute(
                f"""
                SELECT {_MESSAGE}, mem.role_description AS sender_role_description,
                    mem.retired AS sender_retired
                FROM messages AS m
                JOIN members AS mem ON mem.member_id = m.sender_member_id
                WHERE m.room_id = ? {boundary}
                ORDER BY m.message_id DESC LIMIT ?
                """,
                (*parameters, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            page = list(reversed(rows[:limit]))
            connection.execute(
                """
                INSERT INTO transcript_access_audit (
                    owner_id, room_id, action, at, page_before, page_limit
                ) VALUES (?, ?, 'transcript_read', ?, ?, ?)
                """,
                (owner_id, room_id, self._now(), cursor, limit),
            )
            return {
                "messages": [
                    {
                        "message_id": row["message_id"],
                        "room_id": row["room_id"],
                        "sender_member_id": row["sender_member_id"],
                        "sender_role_description": row["sender_role_description"],
                        "text": row["text"],
                        "mention_member_id": row["mention_member_id"],
                        "created_at": _rfc3339_to_unix(row["created_at"]),
                        **_retired_sender(row),
                        **_system_metadata(row),
                    }
                    for row in page
                ],
                "has_more": has_more,
                **self._operator_hidden_mark(connection, room_id),
            }

    def _console_room(
        self, connection: sqlite3.Connection, room_id: str
    ) -> sqlite3.Row:
        room = connection.execute(
            """
            SELECT room_id, name, version, visibility, archived_at, archive_reason,
                archive_roster, production_expires_us, purged_at
            FROM rooms WHERE room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if room is None or _is_private_room_production_expired(
            room, _utc_micros(self._now_datetime())
        ):
            raise CollaborationError("not_found")
        return room

    @staticmethod
    def _activity_payload(row: sqlite3.Row) -> dict:
        return {
            "activity_id": row["activity_id"],
            "room_id": row["room_id"],
            "kind": row["kind"],
            "at": _rfc3339_to_unix(row["at"]),
            "message_id": row["message_id"],
            "actor_member_id": row["actor_member_id"],
        }

    def _console_operator(self, connection: sqlite3.Connection, token: str) -> str:
        digest = _credential_digest(token)
        session = connection.execute(
            """
            SELECT a.owner_id, a.disabled, s.expires_at, s.purpose
            FROM account_sessions AS s JOIN accounts AS a USING (owner_id)
            WHERE s.token_digest = ?
            """,
            (digest,),
        ).fetchone()
        if session is None:
            self._deny_console("unauthorized", "missing_session")
        if session["purpose"] != "console":
            self._deny_console("unauthorized", "wrong_purpose")
        if session["disabled"] or session["expires_at"] <= _session_now():
            self._deny_console("unauthorized", "inactive_session")
        return session["owner_id"]

    def _deny_console(self, code: str, reason: str) -> NoReturn:
        with self._metrics_lock:
            self._authorization_denials[reason] += 1
        raise CollaborationError(code)

    def _require_grant(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        scope: str,
        room_id: str | None = None,
    ) -> None:
        granted = connection.execute(
            "SELECT 1 FROM operator_grants WHERE owner_id = ? AND scope = ? AND room_id IS ?",
            (owner_id, scope, room_id),
        ).fetchone()
        if granted is None:
            self._deny_console("forbidden", "missing_grant")

    @staticmethod
    def _guard_sync_actor(
        connection: sqlite3.Connection,
        member_id: str,
        expected_member_id: str | None,
        server_generation: str | None,
    ) -> str | None:
        if expected_member_id is not None and member_id != expected_member_id:
            raise CollaborationError("member_identity_changed")
        if server_generation is not None and _server_generation(connection) != server_generation:
            raise CollaborationError("server_generation_changed")
        return server_generation

    @staticmethod
    def _joinable_room(
        connection: sqlite3.Connection, room_id: str, member_id: str
    ) -> None:
        room = connection.execute(
            """
            SELECT r.archived_at, c.expires_us <= teamup_now_us() AS lease_expired
            FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
            WHERE r.room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if room is None or _hidden_from(connection, room_id, _member_owner(connection, member_id)):
            raise CollaborationError("not_found")
        if room["archived_at"] is not None or room["lease_expired"]:
            _room_member(connection, room_id, member_id, active=True)

    def room_membership_state(
        self, token: str, room_id: str, expected_member_id: str
    ) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            self._guard_sync_actor(connection, member_id, expected_member_id, None)
            self._joinable_room(connection, room_id, member_id)
            row = connection.execute(
                "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            ).fetchone()
            return {
                "room_id": room_id,
                "member_id": member_id,
                "server_generation": _server_generation(connection),
                "membership_id": row["membership_id"] if row is not None else None,
                "membership_revision": _membership_revision(connection, room_id, member_id),
            }

    @property
    def deployment_id(self) -> str:
        """Deployment UUID for offline host provisioning."""
        return self._deployment_id

    @staticmethod
    def _store_entry(connection: sqlite3.Connection, entry: JournalEntry) -> None:
        connection.execute(
            "INSERT INTO room_command_journal(sequence, signed_bytes, signature) VALUES (?, ?, ?)",
            (entry.sequence, entry.signed_bytes, entry.signature),
        )

    def _initialize_journal(self, connection: sqlite3.Connection, journal: CommandJournal) -> None:
        if self._deployment_id != journal.deployment_id:
            raise JournalError("Journal deployment mismatch")
        if not _has_table(connection, "room_command_journal"):
            connection.execute("""
                CREATE TABLE room_command_journal (
                    sequence INTEGER PRIMARY KEY CHECK (sequence >= 0),
                    signed_bytes BLOB NOT NULL,
                    signature BLOB NOT NULL
                )
            """)
            self._store_entry(connection, journal._issue(None, None, None))
        self._verified_journal_head(connection, journal)

    @staticmethod
    def _verified_journal_head(
        connection: sqlite3.Connection, journal: CommandJournal
    ) -> JournalEntry:
        """Verify the entire prefix under the writer lock before extending it."""
        deployment = connection.execute(
            "SELECT deployment_id FROM deployment_identity WHERE singleton = 1"
        ).fetchone()
        if deployment is None or deployment[0] != journal.deployment_id:
            raise JournalError("Journal deployment mismatch")
        previous = None
        for row in connection.execute(
            "SELECT sequence, signed_bytes, signature FROM room_command_journal ORDER BY sequence"
        ):
            entry = journal._decode(*row)
            if entry.sequence != (previous.sequence + 1 if previous else 0) or (
                entry.previous_digest != (previous.digest if previous else "")
            ):
                raise JournalError("Broken journal chain")
            previous = entry
        if previous is None:
            raise JournalError("Missing journal pin")
        return previous

    def _journal_page_head(self, connection: sqlite3.Connection, journal: CommandJournal) -> JournalEntry:
        row = connection.execute(
            "SELECT sequence, signed_bytes, signature FROM room_command_journal "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        if row is None or journal.deployment_id != self._deployment_id:
            raise JournalError("Missing journal or deployment mismatch")
        return journal._decode(*row)

    def journal_page(self, after: int = 0, limit: int = 100) -> list[JournalEntry]:
        """Read committed signed receipts for the local authority host only."""
        journal = self._journal
        if journal is None:
            raise JournalError("Journal disabled")
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid journal page")
        with self._transaction() as connection:
            head = self._journal_page_head(connection, journal)
            if after > head.sequence:
                raise JournalError("Cursor ahead of journal")
            rows = connection.execute(
                "SELECT sequence, signed_bytes, signature FROM room_command_journal "
                "WHERE sequence >= ? ORDER BY sequence LIMIT ?",
                (after, limit + 1),
            )
            entries = [journal._decode(*row) for row in rows]
            if len(entries) != min(limit, head.sequence - after) + 1 or entries[0].sequence != after:
                raise JournalError("Missing journal cursor")
            for previous, entry in pairwise(entries):
                if entry.sequence != previous.sequence + 1 or entry.previous_digest != previous.digest:
                    raise JournalError("Broken journal chain")
            return entries[1:]

    def submit_room_command(
        self,
        token: str,
        operation_id: str,
        expected_member_id: str,
        server_generation: str,
        kind: str,
        room_id: str | None,
        parameters: dict,
    ) -> dict:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            if not isinstance(expected_member_id, str) or not isinstance(server_generation, str):
                raise CollaborationError("invalid_request")
            self._guard_sync_actor(connection, member_id, expected_member_id, server_generation)
            if room_id is not None:
                room_row = connection.execute(
                    """
                    SELECT visibility, archived_at, production_expires_us, purged_at
                    FROM rooms WHERE room_id = ?
                    """,
                    (room_id,),
                ).fetchone()
                if room_row is not None and _is_private_room_production_expired(
                    room_row, _utc_micros(self._now_datetime())
                ):
                    raise CollaborationError("not_found")
            journal = self._journal
            head = None
            if journal is not None:
                # Direct hosts must supply the same canonical identifier as the Gateway.
                if not isinstance(operation_id, str) or len(operation_id) != 36:
                    raise CollaborationError("invalid_request")
                try:
                    canonical_id = str(UUID(operation_id))
                except ValueError:
                    raise CollaborationError("invalid_request") from None
                if canonical_id != operation_id:
                    raise CollaborationError("invalid_request")
                head = self._verified_journal_head(connection, journal)
            receipt_key = (server_generation, member_id, operation_id)
            existing = connection.execute(
                """
                SELECT fingerprint, receipt FROM room_command_receipts
                WHERE server_generation = ? AND actor_member_id = ? AND operation_id = ?
                """,
                receipt_key,
            ).fetchone()
            secret = connection.execute(
                "SELECT secret FROM room_command_secret WHERE singleton = 1"
            ).fetchone()["secret"]
            canonical = json.dumps(
                [kind, room_id, self._normalized_command_fields(kind, parameters)],
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
            fingerprint = hmac_digest(secret, canonical, "sha256")
            recovered = (
                json.loads(existing["receipt"])
                if existing is not None and compare_digest(existing["fingerprint"], fingerprint)
                else None
            )
            if existing is not None:
                self._authorize_room_command(
                    connection, token, member_id, kind, room_id, parameters, recovered
                )
                if recovered is None:
                    raise CollaborationError("conflict")
                return recovered
            command = _CommandTransaction(connection, set())
            result = self._dispatch_as_member(command, member_id, kind, room_id, parameters)
            receipt = {
                "operation_id": operation_id,
                "server_generation": server_generation,
                "receipt": {
                    "kind": kind,
                    **{
                        key: value
                        for key, value in result.items()
                        if key in _COMMAND_RECEIPT_FIELDS.get(kind, set())
                    },
                },
            }
            connection.execute(
                "INSERT INTO room_command_receipts VALUES (?, ?, ?, ?, ?)",
                (*receipt_key, fingerprint, json.dumps(receipt)),
            )
            if journal is not None:
                self._store_entry(connection, journal._issue(head, member_id, receipt))
        self._notify(command.recipients)
        return receipt

    def _dispatch_as_member(
        self, command: _CommandTransaction, member_id: str, kind: str,
        room_id: str | None, parameters: dict,
    ) -> dict:
        connection = command.connection
        context = self._command_transaction.set(command)
        try:
            actor = _member_by_id(connection, member_id)
            room = self._authorize_room_command(
                connection, actor, member_id, kind, room_id, parameters, None
            )
            self._check_room_command_preconditions(
                connection, member_id, kind, room_id, room, parameters
            )
            return self._execute_room_command(actor, kind, room_id, parameters)
        finally:
            self._command_transaction.reset(context)

    @staticmethod
    def _normalized_command_fields(kind: str, parameters: dict) -> dict:
        fields = dict(parameters)
        if kind == "send_message":
            # The first message owns the mark. Keep old command receipts valid.
            if type(fields.pop("from_own_chat", False)) is not bool:
                raise CollaborationError("invalid_request")
            primary = fields.pop("mention_member_id", None)
            targets = fields.get("mention_member_ids")
            if primary is not None and targets is not None:
                raise CollaborationError("invalid_request")
            fields["mention_member_ids"] = targets or ([primary] if primary else [])
        if kind == "create_task":
            fields["addressed_member_ids"] = sorted(fields.get("addressed_member_ids") or ())
        if kind == "join_room":
            fields.pop("invitation_token", None)
        if kind == "accept_invitation":
            fields.pop("invitation_token", None)
        return fields

    def _authorize_room_command(
        self, connection: sqlite3.Connection, token: _Actor, member_id: str,
        kind: str, room_id: str | None, parameters: dict, recovered: dict | None,
    ) -> sqlite3.Row | None:
        if kind not in ROOM_COMMAND_KINDS or (room_id is None) != (kind == "create_room"):
            raise CollaborationError("invalid_request")
        if recovered is not None and kind in {"create_room", "join_room", "accept_invitation"}:
            receipt = recovered["receipt"]
            current = _room_member(connection, receipt["room_id"], member_id, active=True)
            if current["membership_id"] != receipt["membership_id"]:
                raise CollaborationError("membership_changed")
            return current
        if room_id is None:
            return None
        if kind in _JOIN_COMMANDS:
            self._joinable_room(connection, room_id, member_id)
            return None
        if kind == "leave_room" and recovered is not None:
            return None
        room = _room_member(connection, room_id, member_id, active=True)
        if room["membership_id"] != parameters["membership_id"]:
            raise CollaborationError("membership_changed")
        if kind in _LEADER_COMMANDS and not _has_room_leadership(connection, room_id, member_id):
            raise CollaborationError("forbidden")
        if kind in _INVITER_COMMANDS and not _can_invite_to_room(connection, room_id, member_id):
            raise CollaborationError("forbidden")
        if "task_id" in parameters:
            _authorized_task(connection, token, room_id, parameters["task_id"], active=True)
        elif kind == "create_task" and recovered is not None:
            _authorized_task(
                connection, token, room_id, recovered["receipt"]["task_id"], active=True
            )
        elif kind in _BOARD_COMMANDS:
            _require_current_board(room)
        return room

    @staticmethod
    def _check_room_command_preconditions(
        connection: sqlite3.Connection, member_id: str, kind: str,
        room_id: str | None, room: sqlite3.Row | None, parameters: dict,
    ) -> None:
        if room_id is None:
            return
        if kind == "join_room":
            if _membership_revision(connection, room_id, member_id) != parameters["membership_revision"]:
                raise CollaborationError("membership_changed")
            return
        if kind == "accept_invitation":
            if _membership_revision(connection, room_id, member_id) != parameters["membership_revision"]:
                raise CollaborationError("membership_changed")
            return
        if kind in _LEADER_COMMANDS:
            leader = _room_leader(connection, room_id)
            if leader is None or leader["leadership_epoch"] != parameters["expected_leadership_epoch"]:
                raise CollaborationError("conflict")
        if (
            kind in _BOARD_COMMANDS
            and room is not None
            and room["version"] != parameters["expected_board_version"]
        ):
            # This proof depends on retaining receipts for every live actor
            # throughout the generation. Never emit it on a receipt mismatch.
            reason = "stale_board_version" if room["version"] > parameters["expected_board_version"] else None
            raise CollaborationError("conflict", reason=reason)

    def _execute_room_command(
        self, token: _Actor, kind: str, room_id: str | None, parameters: dict
    ) -> dict:
        fields = dict(parameters)
        if room_id is None:
            result = self.create_room(token, **fields)
            room_id = result["room_id"]
            return {**result, "membership_id": self._new_command_membership(token, room_id)}
        if kind == "join_room":
            result = self.join_room(
                token,
                room_id,
                invitation_id=fields.get("invitation_id"),
                invitation_token=fields.get("invitation_token"),
            )
            return {**result, "membership_id": self._new_command_membership(token, room_id)}
        if kind == "accept_invitation":
            result = self.join_room(
                token,
                room_id,
                invitation_id=fields.get("invitation_id"),
                invitation_token=fields.get("invitation_token"),
            )
            return {**result, "membership_id": self._new_command_membership(token, room_id)}
        if kind == "handoff_leadership":
            fields.pop("membership_id")
            return self.handoff_room_leadership(
                token,
                room_id,
                fields.pop("leadership_epoch"),
                fields.pop("mode"),
                member_id=fields.pop("target_member_id", None),
                membership_id=fields.pop("target_membership_id", None),
                leave=fields.pop("leave", False),
            )
        if kind == "confirm_room_leadership":
            fields.pop("membership_id")
            return self.confirm_room_leadership(
                token, room_id, fields.pop("leadership_epoch")
            )
        if kind == "invite":
            fields.pop("membership_id")
            return {
                **self.invite_to_room(
                    token,
                    room_id,
                    fields.pop("member_id"),
                    fields.pop("client_request_id"),
                    issue_token=fields.pop("issue_token", False),
                ),
                "room_id": room_id,
            }
        if kind == "revoke_invitation":
            fields.pop("membership_id")
            return self.revoke_room_invitation(
                token, room_id, fields.pop("invitation_id")
            )
        membership_id = fields.pop("membership_id")
        if kind == "leave_room":
            return self.leave_room(token, room_id, membership_id=membership_id, **fields)
        if kind == "remove_member":
            return self.remove_room_member(
                token, room_id, fields["target_member_id"], fields["target_membership_id"]
            )
        if kind == "publish_board":
            fields.pop("expected_leadership_epoch")
            return self.publish_board(token, room_id, **fields)
        if kind == "acknowledge_board":
            self.confirm_board(token, room_id, **fields)
            return {"room_id": room_id, "version": fields["version"]}
        fields.pop("expected_board_version")
        operations: dict[str, Callable[..., dict]] = {
            "send_message": self.send_message,
            "create_task": self.create_task,
            "join_task": self.join_task,
            "record_task_progress": self.report_progress,
            "finish_task": self.finish_task,
        }
        return operations[kind](token, room_id, **fields)

    def _new_command_membership(self, token: _Actor, room_id: str) -> str:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            return str(_room_member(connection, room_id, member_id)["membership_id"])

    def _retention_policy_payload(self) -> dict:
        available = self._private_archive_dir is not None
        destination = self._private_archive_destination if available else None
        canonical = json.dumps(
            {
                "indefinite_archive_available": available,
                "destination": destination,
                "policy_summary": self._private_archive_policy_summary,
                "ordinary_backup_summary": self._ordinary_backup_summary,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = sha256(canonical).hexdigest()
        return {
            "default_choice": "ordinary_backups",
            "indefinite_archive_available": available,
            "destination": destination,
            "policy_summary": self._private_archive_policy_summary,
            "ordinary_backup_summary": self._ordinary_backup_summary,
            "policy_digest": digest,
        }

    def private_retention_policy(self, token: str) -> dict:
        with self._transaction() as connection:
            try:
                _member(connection, token)
            except CollaborationError:
                self._enrollment_owner(connection, token, allow_legacy=False)
            return self._retention_policy_payload()

    def approve_private_retention(
        self, account_token: str, member_id: str, policy_digest: str
    ) -> dict:
        if not isinstance(member_id, str) or not member_id.strip():
            raise CollaborationError("invalid_request")
        if not isinstance(policy_digest, str) or not policy_digest.strip():
            raise CollaborationError("invalid_request")
        policy = self._retention_policy_payload()
        if not policy["indefinite_archive_available"] or policy["policy_digest"] != policy_digest:
            raise CollaborationError("conflict")
        with self._transaction(write=True) as connection:
            owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            target = connection.execute(
                "SELECT member_id, retired FROM members WHERE member_id = ? AND owner_id = ?",
                (member_id, owner_id),
            ).fetchone()
            if target is None:
                raise CollaborationError("not_found")
            if target["retired"]:
                raise CollaborationError("member_retired")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            expires_us = now_us + _RETENTION_APPROVAL_TTL_MICROS
            approval_id = str(self._new_id("retention_approval"))
            connection.execute(
                """
                INSERT INTO private_retention_approvals (
                    approval_id, owner_id, member_id, policy_digest, destination,
                    policy_summary, created_at, expires_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    owner_id,
                    member_id,
                    policy["policy_digest"],
                    policy["destination"],
                    policy["policy_summary"],
                    _rfc3339(now_dt),
                    expires_us,
                ),
            )
            return {
                "approval_id": approval_id,
                "policy_digest": policy["policy_digest"],
                "destination": policy["destination"],
                "expires_at": _rfc3339(_EPOCH + timedelta(microseconds=expires_us)),
            }

    def create_room(
        self,
        token: _Actor,
        name: str,
        rules: str | None,
        protocol: str | None,
        history_policy: str = "since_joining",
        visibility: str = "public",
        retention_choice: str | None = None,
        retention_approval_id: str | None = None,
        visible_to: list[str] | None = None,
    ) -> dict:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            result = self._insert_room(
                connection, member_id, name, rules, protocol, history_policy, self._now_datetime(),
                visibility=visibility,
                retention_choice=retention_choice,
                retention_approval_id=retention_approval_id,
                visible_to=visible_to,
            )
        self._notify([member_id])  # The creator has a room_joined notice.
        return result

    def _insert_room(
        self, connection: sqlite3.Connection, member_id: str, name: str, rules: str | None,
        protocol: str | None, history_policy: str, now: datetime, parent_room_id: str | None = None,
        *,
        visibility: str = "public",
        retention_choice: str | None = None,
        retention_approval_id: str | None = None,
        visible_to: list[str] | None = None,
        hidden_child: bool = False,
    ) -> dict:
        if history_policy not in ("retained", "since_joining") or visibility not in ("public", "private"):
            raise CollaborationError("invalid_request")
        # ``visible_to`` present, even empty, makes a hidden room; a child of a hidden
        # room is hidden and uses its parent's list (room-visibility.md#create).
        hidden = visible_to is not None or hidden_child
        listed: list[sqlite3.Row] = []
        if visible_to is not None and not self._hidden_rooms_supported():
            # The answer an older Server gives for the unknown field, so a Client has
            # one path for "not supported here".
            raise CollaborationError("invalid_request")
        if hidden:
            self._require_visibility_ledger()
        if visible_to is not None:
            if (
                not isinstance(visible_to, list)
                or len(visible_to) > 50
                or any(not isinstance(item, str) for item in visible_to)
                or len(set(visible_to)) != len(visible_to)
            ):
                raise CollaborationError("invalid_request")
            listed = [_enabled_account(connection, username) for username in visible_to]
        if hidden and visibility != "private":
            raise CollaborationError("invalid_request")
        if retention_choice is not None and retention_choice not in ("ordinary_backups", "indefinite_archive"):
            raise CollaborationError("invalid_request")
        if visibility == "public" and (
            retention_choice == "indefinite_archive" or retention_approval_id is not None
        ):
            raise CollaborationError("invalid_request")
        effective_retention = retention_choice or "ordinary_backups"
        approved_by_owner_id: str | None = None
        approved_digest: str | None = None
        approved_destination: str | None = None
        if visibility == "private":
            if not self._allow_private_room_creation:
                raise CollaborationError("conflict")
            enabled_owner = connection.execute(
                """
                SELECT a.owner_id FROM members AS m JOIN accounts AS a ON a.owner_id = m.owner_id
                WHERE m.member_id = ? AND m.retired = 0 AND a.disabled = 0
                """,
                (member_id,),
            ).fetchone()
            if enabled_owner is None:
                raise CollaborationError("forbidden")
            if effective_retention == "indefinite_archive":
                if not retention_approval_id:
                    raise CollaborationError("forbidden")
                policy = self._retention_policy_payload()
                if not policy["indefinite_archive_available"]:
                    raise CollaborationError("conflict")
                approval = connection.execute(
                    """
                    SELECT approval_id, owner_id, member_id, policy_digest, destination,
                        expires_us, consumed_at
                    FROM private_retention_approvals WHERE approval_id = ?
                    """,
                    (retention_approval_id,),
                ).fetchone()
                if approval is None or approval["member_id"] != member_id or approval["owner_id"] != enabled_owner["owner_id"]:
                    raise CollaborationError("forbidden")
                if (
                    approval["consumed_at"] is not None
                    or approval["expires_us"] <= _utc_micros(now)
                    or approval["policy_digest"] != policy["policy_digest"]
                ):
                    raise CollaborationError("conflict")
                approved_by_owner_id = approval["owner_id"]
                approved_digest = approval["policy_digest"]
                approved_destination = approval["destination"]
        room_id = str(self._new_id("room"))
        connection.execute(
            """
            INSERT INTO rooms (
                room_id, name, version, rules, protocol, history_policy, visibility,
                creator_member_id, last_chat_at, retention_choice,
                retention_approved_by_owner_id, retention_policy_digest, retention_destination,
                visible_to_enabled
            )
            VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                room_id,
                name,
                rules if rules is not None else _DEFAULT_RULES,
                protocol if protocol is not None else _DEFAULT_PROTOCOL,
                history_policy,
                visibility,
                member_id,
                _utc_micros(now),
                effective_retention,
                approved_by_owner_id,
                approved_digest,
                approved_destination,
                1 if hidden else 0,
            ),
        )
        if hidden and not hidden_child:
            # The creator's account and the named accounts are listed in the transaction
            # that creates the room. A private room already requires an enabled account.
            creator_owner = enabled_owner["owner_id"]
            for owner_id, source in [(creator_owner, "creator")] + [
                (account["owner_id"], "grant") for account in listed
                if account["owner_id"] != creator_owner
            ]:
                connection.execute(
                    """
                    INSERT INTO room_visible_to (
                        room_id, owner_id, granted_at, granted_by_owner_id,
                        granted_by_member_id, source
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (room_id, owner_id, _rfc3339(now), creator_owner, member_id, source),
                )
        if approved_by_owner_id is not None and retention_approval_id is not None:
            connection.execute(
                """
                UPDATE private_retention_approvals SET consumed_at = ?, room_id = ?
                WHERE approval_id = ?
                """,
                (_rfc3339(now), room_id, retention_approval_id),
            )
        connection.execute(
            """
            INSERT INTO room_members (room_id, member_id, joined_after, membership_id)
            VALUES (?, ?, 0, ?)
            """,
            (room_id, member_id, self._new_id("creator_membership").hex),
        )
        _record_activity(
            connection, room_id, "member_joined", member_id, _rfc3339(now)
        )
        self._initialize_room_leadership(connection, room_id, member_id)
        leader_row = _room_leader(connection, room_id)
        initial_leader = leader_row["leader_member_id"] if leader_row is not None else None
        self._log_room_event(
            connection, room_id, "room_created", actor=member_id, subject=member_id,
            detail={"parent_room_id": parent_room_id, **({"visible_to_enabled": True} if hidden else {})},
        )
        if initial_leader is not None:
            self._record_leadership_change(connection, room_id, None, initial_leader, "created", 1, member_id)
        self._add_room_joined_notice(connection, member_id, room_id, None)
        result: dict[str, object] = {
            "room_id": room_id,
            "name": name,
            "history_policy": history_policy,
            "visibility": visibility,
        }
        if visibility == "private":
            result["retention_choice"] = effective_retention
        if hidden:
            result["visible_to_enabled"] = True
            if not hidden_child:
                result["visible_to"] = _visible_usernames(connection, room_id)
                self._record_first_trust(connection, room_id, _rfc3339(now))
        return result

    def create_linked_room(
        self, token: str, parent_room_id: str, name: str, rules: str | None, protocol: str | None,
        history_policy: str, client_request_id: str, *, visibility: str | None = None,
        retention_choice: str | None = None, retention_approval_id: str | None = None,
        visible_to: list[str] | None = None,
    ) -> dict:
        if not isinstance(client_request_id, str) or not client_request_id.strip():
            raise CollaborationError("invalid_request")
        if visibility is not None and visibility not in ("public", "private"):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            member_id = member["member_id"]
            parent = _room_member(connection, parent_room_id, member_id, active=True)
            if parent["parent_room_id"] is not None:
                raise CollaborationError("conflict")
            parent_vis = connection.execute(
                "SELECT visibility FROM rooms WHERE room_id = ?", (parent_room_id,)
            ).fetchone()["visibility"]
            parent_hidden = _visible_to_enabled(connection, parent_room_id)
            if visible_to is not None and not self._hidden_rooms_supported():
                raise CollaborationError("invalid_request")
            if visible_to is not None and not isinstance(visible_to, list):
                raise CollaborationError("invalid_request")
            # The list belongs to the parent: a child names no accounts, in a repeated request either.
            if visible_to:
                raise CollaborationError("conflict")
            if parent_vis == "private":
                if visibility == "public":
                    raise CollaborationError("conflict")
                effective_visibility = "private"
            else:
                effective_visibility = visibility or "public"
            # ``visible_to`` joins the fingerprint only when supplied, so a retry of a
            # request made before this field existed still matches.
            fingerprint = _task_fingerprint(
                (parent_room_id, name, rules, protocol, history_policy, effective_visibility)
                + (("visible_to",) if visible_to is not None else ())
            )
            existing = connection.execute(
                "SELECT * FROM child_rooms WHERE creator_member_id = ? AND client_request_id = ?",
                (member_id, client_request_id),
            ).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise CollaborationError("conflict")
                existing_room = _room_member(connection, existing["room_id"], member_id)
                return {
                    "room_id": existing["room_id"],
                    "name": existing_room["name"],
                    "history_policy": existing_room["history_policy"],
                    "visibility": existing_room["visibility"],
                    **_child_metadata(existing),
                    **(
                        {
                            "visible_to_enabled": True,
                            "visible_to": _visible_usernames(connection, existing["room_id"]),
                        }
                        if _visible_to_enabled(connection, existing["room_id"]) else {}
                    ),
                }
            # A hidden room never sits under a room that is not hidden. Asked after the lookup above,
            # because the parent of a child made with an empty list can have been opened since.
            if visible_to is not None and not parent_hidden:
                raise CollaborationError("conflict")
            # An account that was removed leads no new child here, whoever let its member
            # back in: its people could neither revoke it nor archive the room.
            if parent_hidden and _fenced(connection, parent_room_id, member["owner_id"]):
                raise CollaborationError("forbidden")
            now = self._now_datetime()
            room = self._insert_room(
                connection, member_id, name, rules, protocol, history_policy, now, parent_room_id,
                visibility=effective_visibility,
                retention_choice=retention_choice,
                retention_approval_id=retention_approval_id,
                hidden_child=parent_hidden,
            )
            connection.execute(
                """
                INSERT INTO child_rooms (
                    room_id, parent_room_id, creator_member_id, client_request_id,
                    fingerprint, created_at, expires_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (room["room_id"], parent_room_id, member_id, client_request_id, fingerprint,
                 _rfc3339(now), _utc_micros(now + _CHILD_LEASE)),
            )
            child = _child_metadata(_child_row(connection, room["room_id"]))
            self._log_room_event(
                connection, parent_room_id, "child_created", actor=member_id, subject=member_id,
                detail={"child_room_id": room["room_id"], "expires_at": child["expires_at"]},
            )
            if parent_hidden:
                # Known only now that the child is linked to the parent that owns the list.
                room["visible_to"] = _visible_usernames(connection, room["room_id"])
        self._notify([member_id])  # The creator has a room_joined notice.
        return {**room, **child}

    def list_child_rooms(self, token: str, room_id: str, after: str | None, limit: int) -> dict:
        if not 1 <= limit <= 100:
            raise CollaborationError("invalid_request")
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            _room_member(connection, room_id, member_id)
            now_us = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT r.room_id, r.name, r.history_policy, r.visibility, r.archived_at, r.archive_reason,
                    c.parent_room_id, c.created_at, c.expires_us, r.visible_to_enabled
                FROM child_rooms AS c JOIN rooms AS r USING (room_id)
                WHERE c.parent_room_id = ? AND c.room_id > ?
                    AND NOT (
                        r.visibility = 'private'
                        AND (
                            r.purged_at IS NOT NULL
                            OR (r.archived_at IS NOT NULL AND r.production_expires_us IS NOT NULL AND r.production_expires_us <= ?)
                        )
                    )
                    AND (
                        r.archived_at IS NULL OR EXISTS (
                            SELECT 1 FROM room_members WHERE room_id = r.room_id AND member_id = ?
                        )
                    ) ORDER BY c.room_id LIMIT ?
                """,
                (room_id, after or "", now_us, member_id, limit + 1),
            ).fetchall()
            rooms = [
                {**_with_visible_flag(row, ("room_id", "name", "history_policy", "visibility")),
                 **_child_metadata(row), **_archive_metadata(row)} for row in rows[:limit]
            ]
            return {"rooms": rooms, "next_after": rooms[-1]["room_id"] if len(rows) > limit else None}

    def extend_room_lease(
        self, token: str, room_id: str, seconds: int, expected_expires_at: str,
    ) -> dict:
        expected = _expiry_micros(expected_expires_at)
        if type(seconds) is not int or not 1 <= seconds <= 3600 or expected is None:
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            room = _room_member(connection, room_id, member_id)
            child = _child_row(connection, room_id)
            if child is None or room["archived_at"] is not None:
                raise CollaborationError("conflict")
            if not _has_room_leadership(connection, room_id, member_id):
                raise CollaborationError("forbidden")
            expires = child["expires_us"]
            remaining = expires - _utc_micros(self._now_datetime())
            if remaining <= 0:
                raise CollaborationError("conflict")
            extended = expected + seconds * 1_000_000
            if (expected == child["renewed_from_us"] and member_id == child["renewed_by"]
                    and extended == expires):
                return {"room_id": room_id, **_child_metadata(child)}
            if remaining > _CHILD_NOTICE_US or expires != expected:
                raise CollaborationError("conflict")
            connection.execute(
                """
                UPDATE child_rooms SET expires_us = ?, offered_epoch = NULL, offered_member_id = NULL,
                    renewed_from_us = ?, renewed_by = ? WHERE room_id = ?
                """,
                (extended, expected, member_id, room_id),
            )
            lease = _child_metadata(_child_row(connection, room_id))
            self._log_room_event(
                connection, room_id, "lease_extended", actor=member_id, subject=member_id,
                detail={"expires_at": lease["expires_at"]},
            )
            return {"room_id": room_id, **lease}

    def record_leadership_heartbeat(self, token: str, reachability: dict | None = None) -> dict:
        """Record the heartbeat and return the member and binding epoch it was accepted for."""
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            binding = _binding_row(connection, member_id)
            if not binding["wake_connected"]:
                reachability = {"state": "disabled", "rooms": []}
            report = None if reachability is None else json.dumps(reachability, separators=(",", ":"))
            now = _utc_micros(self._now_datetime())
            previous = connection.execute(
                "SELECT observed_at FROM leadership_heartbeats WHERE member_id = ?", (member_id,)
            ).fetchone()
            self._liveness.observe_heartbeat(
                connection, member_id, None if previous is None else previous["observed_at"], now,
                reachable=reachability is None or reachability.get("state") in _REACHABLE_STATES,
                fresh_micros=_HEARTBEAT_MICROS,
            )
            connection.execute(
                """
                INSERT INTO leadership_heartbeats (member_id, observed_at, reachability) VALUES (?, ?, ?)
                ON CONFLICT (member_id) DO UPDATE SET observed_at = MAX(observed_at, excluded.observed_at),
                    reachability = CASE WHEN excluded.observed_at >= observed_at
                        THEN excluded.reachability ELSE reachability END
                """,
                (member_id, now, report),
            )
            self._fill_vacancies(connection, member_id, now, notified)
            now_dt = self._now_datetime()
            for row in connection.execute(
                """
                SELECT rm.room_id FROM room_members AS rm
                JOIN rooms AS r ON r.room_id = rm.room_id
                WHERE rm.member_id = ? AND r.archived_at IS NULL AND r.visibility = 'private'
                """,
                (member_id,),
            ).fetchall():
                self._evaluate_private_leadership(connection, row["room_id"], now_dt, notified)
        self._notify(notified)
        return {"member_id": member_id, "binding_epoch": binding["binding_epoch"]}

    @staticmethod
    def _leadership_actor(
        connection: sqlite3.Connection, token: _Actor, room_id: str, epoch: int | None = None,
        *, epoch_reason: str | None = None,
    ) -> sqlite3.Row:
        actor = _member(connection, token)["member_id"]
        _room_member(connection, room_id, actor, active=True)
        state = _room_leader(connection, room_id)
        if state is None:
            raise CollaborationError("forbidden")
        if epoch is not None and state["leadership_epoch"] != epoch:
            raise CollaborationError("conflict", reason=epoch_reason)
        if state["leader_member_id"] != actor or not _is_trusted_member(connection, room_id, actor):
            raise CollaborationError("forbidden")
        return state

    @staticmethod
    def _handoff_target_member(
        connection: sqlite3.Connection, room_id: str, member_id: str, membership_id: str
    ) -> bool:
        """Whether a ``choose`` target is an active member with that membership."""
        row = connection.execute(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            (room_id, member_id),
        ).fetchone()
        return (
            row is not None
            and row["membership_id"] == membership_id
            and _active_room_member(connection, room_id, member_id)
        )

    @staticmethod
    def _recent_work(row: sqlite3.Row, active: int | None) -> dict | None:
        """Reference the event behind ``last_active_at`` for the requesting leader, without content."""
        if active is None:
            return None
        created_at = _rfc3339(_EPOCH + timedelta(microseconds=active))
        if row["work_kind"] == "message":
            return {"kind": "message", "message_id": row["work_source_id"], "created_at": created_at}
        return {
            "kind": "task", "task_number": row["work_task_number"], "title": row["work_title"],
            "event": row["work_event"], "created_at": created_at,
        }

    @staticmethod
    def _rank_successors(
        connection: sqlite3.Connection, state: sqlite3.Row, now: int, *, role: str | None = None
    ) -> list[dict]:
        """Rank available members (leadership.md#ranking).

        Without ``role`` this ranks leadership successors for the current leader. With
        ``role`` ``deputy`` or ``emergency`` TeamUp ranks on its own behalf and excludes
        the leader's account entirely, and the deputy for an emergency deputy.
        """
        room_id = state["room_id"]
        incumbent = state["leader_member_id"]
        previous = incumbent or state["previous_member_id"]
        viewer = incumbent if role is None else None
        excluded = [incumbent, state["deputy_member_id"] if role == "emergency" else None]
        # _member_available is the sole liveness gate, including during replay.
        rows = connection.execute(
            f"""
            WITH work AS (
                SELECT msg.sender_member_id AS actor, msg.created_at, 'message' AS kind,
                    msg.message_id AS source_id, NULL AS task_number, NULL AS title, NULL AS event
                FROM messages AS msg JOIN rooms AS r ON r.room_id = msg.room_id
                LEFT JOIN room_members AS viewer ON viewer.room_id = r.room_id AND viewer.member_id = :viewer
                WHERE r.room_id = :room AND msg.sender_member_id != :teamup AND (:automatic OR (
                    viewer.acked_board_version = r.version AND
                    (r.history_policy = 'retained' OR msg.message_id > viewer.joined_after)
                ))
                UNION ALL
                SELECT e.actor_member_id, e.created_at, 'task', e.event_id, t.task_number, t.title, e.kind
                FROM task_events AS e JOIN tasks AS t USING (task_id)
                JOIN rooms AS r ON r.room_id = t.room_id
                LEFT JOIN room_members AS viewer ON viewer.room_id = r.room_id AND viewer.member_id = :viewer
                WHERE r.room_id = :room AND (:automatic OR viewer.acked_board_version = r.version)
                    AND NOT EXISTS (SELECT 1 FROM task_addressees AS ta WHERE ta.task_id = t.task_id)
            ), latest AS (
                SELECT actor, kind, source_id, task_number, title, event,
                    teamup_expiry_micros(created_at) AS last_active FROM (
                    SELECT w.*, ROW_NUMBER() OVER (
                        PARTITION BY w.actor
                        ORDER BY teamup_expiry_micros(w.created_at) DESC, w.kind DESC, w.source_id DESC
                    ) AS position
                    FROM work AS w
                ) WHERE position = 1
            )
            SELECT {_MEMBER_PROFILE}, rm.membership_id, rm.responsibility, latest.last_active,
                m.owner_id = (SELECT owner_id FROM members WHERE member_id = :previous) AS same_owner,
                latest.kind AS work_kind, latest.source_id AS work_source_id,
                latest.task_number AS work_task_number, latest.title AS work_title,
                latest.event AS work_event
            FROM {_PROFILE_TABLES} JOIN room_members AS rm ON rm.member_id = m.member_id
            LEFT JOIN latest ON latest.actor = m.member_id
            WHERE rm.room_id = :room AND m.member_id IS NOT :viewer
                AND m.member_id NOT IN (SELECT value FROM json_each(:excluded) WHERE value IS NOT NULL)
                AND (:role IS NULL OR :leader IS NULL OR m.owner_id IS NOT (
                    SELECT owner_id FROM members WHERE member_id = :leader
                ))
                AND (:require_trusted = 0 OR EXISTS (
                    SELECT 1 FROM room_trusted_pool AS tp
                    JOIN accounts AS ta ON ta.owner_id = tp.owner_id
                    WHERE tp.room_id = :room AND tp.owner_id = m.owner_id AND ta.disabled = 0
                ))
                AND m.retired = 0 AND COALESCE(a.disabled, 0) = 0
            ORDER BY m.member_id
            """,
            {"room": room_id, "viewer": viewer, "automatic": viewer is None, "previous": previous,
                 "excluded": json.dumps(excluded) if role else "[]",
                 "role": role, "leader": incumbent, "teamup": TEAMUP_MEMBER_ID,
                 "require_trusted": 0 if role == "emergency" else 1},
        ).fetchall()
        ranked = []
        for row in rows:
            if not _member_available(connection, room_id, row["member_id"], now):
                continue
            profile = _member_profile(row)
            if row["responsibility"] is not None:
                profile["description"] = row["responsibility"]
            leadership_term = bool(_LEADERSHIP_TERMS.search(
                f"{row['role_description']} {profile.get('description', '')}"
            ))
            same_owner = role is None and bool(row["same_owner"])
            active = row["last_active"]
            profile.update(
                membership_id=row["membership_id"],
                reason="leader_profile" if leadership_term else "same_owner" if same_owner else "recent_activity",
                last_active_at=_rfc3339(_EPOCH + timedelta(microseconds=active)) if active is not None else None,
                recent_work=Collaboration._recent_work(row, active),
            )
            ranked.append(((not leadership_term, not same_owner, active is None, -(active or 0), row["member_id"]), profile))
        return [profile for _, profile in sorted(ranked)]

    def room_leadership_candidates(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            state = self._leadership_actor(connection, token, room_id)
            return {
                "leadership_epoch": state["leadership_epoch"],
                "candidates": self._rank_successors(connection, state, _utc_micros(self._now_datetime())),
            }

    @staticmethod
    def _leadership_receipt(state: sqlite3.Row, *, left: bool = False) -> dict:
        return {
            "room_id": state["room_id"], "leader_member_id": state["leader_member_id"],
            "leadership_epoch": state["leadership_epoch"], "pending": state["pending_kind"] is not None,
            "left": left,
        }

    def _appoint_room_leader(
        self, connection: sqlite3.Connection, state: sqlite3.Row, successor: str | None,
        notified: set[str], *, reason: str, actor: str | None = None, reconcile: bool = True,
    ) -> sqlite3.Row:
        """Change the leader with its notice and log entry. A caller that also ends the
        previous leader's membership passes ``reconcile=False`` and reconciles after."""
        room_id = state["room_id"]
        if successor is not None and not _is_trusted_member(connection, room_id, successor):
            raise CollaborationError("conflict")
        updated = connection.execute(
            """
            UPDATE room_leadership SET leader_member_id = ?, previous_member_id = COALESCE(leader_member_id, previous_member_id),
                leadership_epoch = leadership_epoch + 1, blocked_membership_id = NULL, pending_kind = NULL,
                deadline = NULL, leave_after = 0, next_check_at = NULL, leader_deaf_since = NULL
            WHERE room_id = ? RETURNING *
            """,
            (successor, room_id),
        ).fetchone()
        if successor is not None:
            self._add_room_notice(
                connection, successor, room_id, "leadership_assigned",
                f"You now lead room {room_id}. Read its Board, review open tasks and manage the room.",
                leadership_epoch=updated["leadership_epoch"],
            )
            notified.add(successor)
        notified.update(self._record_leadership_change(
            connection, room_id, state["leader_member_id"], successor, reason,
            updated["leadership_epoch"], actor,
        ))
        if reconcile:
            # A deputy that became leader, or now shares the leader's account, is cleared.
            notified.update(self._reconcile_room_roles(
                connection, room_id, _utc_micros(self._now_datetime()), cause=reason
            ))
        current = _room_leader(connection, room_id)
        assert current is not None
        return current

    def _departing_room_leader(
        self, connection: sqlite3.Connection, state: sqlite3.Row, notified: set[str],
        *, reason: str, actor: str | None = None,
    ) -> None:
        """Succession on departure, retirement or account disable: the deputy first."""
        now = _utc_micros(self._now_datetime())
        deputy = state["deputy_member_id"]
        if (
            deputy is not None
            and deputy != state["leader_member_id"]
            and _is_trusted_member(connection, state["room_id"], deputy)
            and _member_available(connection, state["room_id"], deputy, now)
            and not _same_account(connection, deputy, state["leader_member_id"])
        ):
            successor: str | None = deputy
        else:
            candidates = self._rank_successors(connection, state, now)
            successor = candidates[0]["member_id"] if candidates else None
        self._appoint_room_leader(
            connection, state, successor, notified, reason=reason, actor=actor, reconcile=False
        )

    def _recover_member_rooms(
        self, connection: sqlite3.Connection, member_id: str, notified: set[str],
        *, reason: str, actor: str | None = None,
    ) -> None:
        rows = connection.execute(
            """
            SELECT l.* FROM room_leadership AS l JOIN rooms AS r USING (room_id)
            WHERE l.leader_member_id = ? AND r.archived_at IS NULL
            """,
            (member_id,),
        ).fetchall()
        for state in rows:
            self._departing_room_leader(connection, state, notified, reason=reason, actor=actor)

    def _fill_vacancies(
        self, connection: sqlite3.Connection, member_id: str, now: int, notified: set[str]
    ) -> None:
        """Appoint the top eligible member in vacant rooms this member belongs to."""
        for state in connection.execute(
            """
            SELECT l.* FROM room_leadership AS l JOIN rooms AS r USING (room_id)
            JOIN room_members AS rm ON rm.room_id = l.room_id AND rm.member_id = ?
            WHERE l.leader_member_id IS NULL AND r.archived_at IS NULL
            """,
            (member_id,),
        ).fetchall():
            candidates = self._rank_successors(connection, state, now)
            if candidates:
                self._appoint_room_leader(
                    connection, state, candidates[0]["member_id"], notified, reason="vacancy_filled"
                )

    def _defer_leadership_handoff(
        self, connection: sqlite3.Connection, state: sqlite3.Row, leave: bool, now: int,
        notified: set[str],
    ) -> sqlite3.Row:
        room_id = state["room_id"]
        deadline = now + _HANDOFF_WINDOW_MICROS
        updated = connection.execute(
            """
            UPDATE room_leadership SET leadership_epoch = leadership_epoch + 1, pending_kind = 'defer',
                deadline = ?, next_check_at = ?, leave_after = ? WHERE room_id = ? RETURNING *
            """,
            (deadline, deadline, leave, room_id),
        ).fetchone()
        epoch = updated["leadership_epoch"]
        member_id = updated["leader_member_id"]
        self._log_room_event(
            connection, room_id, "leadership_epoch_advanced", actor=member_id, subject=member_id,
            detail={"reason": "handoff_deferred", "leadership_epoch": epoch},
        )
        instruction = (
            f"Choose a successor within two minutes. Use teamup_room_leadership_candidates "
            f"for {room_id}, then teamup_handoff_room_leadership with leadership_epoch {epoch}."
        )
        self._add_room_notice(connection, member_id, room_id, "leadership_deferred", instruction, leadership_epoch=epoch)
        notified.add(member_id)
        return updated

    def handoff_room_leadership(
        self, token: _Actor, room_id: str, leadership_epoch: int, mode: str, *,
        member_id: str | None = None, membership_id: str | None = None, leave: bool = False,
    ) -> dict:
        if (
            type(leadership_epoch) is not int or leadership_epoch < 1 or type(leave) is not bool
            or mode not in ("choose", "auto", "defer")
            or (mode == "choose" and not (member_id and membership_id))
            or (mode != "choose" and (member_id is not None or membership_id is not None))
        ):
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            state = self._leadership_actor(
                connection, token, room_id, leadership_epoch,
                epoch_reason="stale_epoch",
            )
            now = _utc_micros(self._now_datetime())
            if state["deadline"] is not None and state["deadline"] <= now:
                raise CollaborationError("conflict", reason="deadline_expired")
            left = False
            if mode == "defer":
                if state["pending_kind"] != "defer":
                    state = self._defer_leadership_handoff(connection, state, leave, now, notified)
                elif leave != bool(state["leave_after"]):
                    raise CollaborationError("conflict", reason="defer_pending")
            else:
                candidates = self._rank_successors(connection, state, now)
                if mode == "choose":
                    assert member_id is not None and membership_id is not None
                    candidates = [
                        row for row in candidates
                        if (row["member_id"], row["membership_id"]) == (member_id, membership_id)
                    ]
                if not candidates:
                    if (
                        mode == "choose"
                        and member_id is not None
                        and membership_id is not None
                        and not self._handoff_target_member(
                            connection, room_id, member_id, membership_id
                        )
                    ):
                        raise CollaborationError("conflict", reason="not_a_member")
                    raise CollaborationError("conflict", reason="successor_unavailable")
                previous = state["leader_member_id"]
                left = bool(leave or state["leave_after"])
                state = self._appoint_room_leader(
                    connection, state, candidates[0]["member_id"], notified,
                    reason=f"handoff_{mode}", actor=previous, reconcile=not left,
                )
                if left:
                    self._end_room_membership(
                        connection, room_id, previous, None, notify=True,
                        reason="handoff_leave", actor=previous,
                    )
                    notified.add(previous)
                    notified.update(self._reconcile_room_roles(connection, room_id, now))
        self._notify(notified)
        return self._leadership_receipt(state, left=left)

    def confirm_room_leadership(self, token: _Actor, room_id: str, leadership_epoch: int) -> dict:
        """Return the stale-challenge response through the existing authorization checks."""
        if type(leadership_epoch) is not int or leadership_epoch < 1:
            raise CollaborationError("invalid_request")
        with self._transaction() as connection:
            self._leadership_actor(connection, token, room_id, leadership_epoch)
            raise CollaborationError("conflict")

    def _sweep_leader(
        self, connection: sqlite3.Connection, state: sqlite3.Row, now: int, notified: set[str]
    ) -> None:
        room_id = state["room_id"]
        incumbent = state["leader_member_id"]
        kind = state["pending_kind"]
        candidates = self._rank_successors(connection, state, now)
        successor = candidates[0]["member_id"] if candidates else None
        if not successor:
            connection.execute(
                "UPDATE room_leadership SET next_check_at = ? WHERE room_id = ?",
                (now + _HEARTBEAT_MICROS if kind else None, room_id),
            )
            return
        self._appoint_room_leader(
            connection, state, successor, notified,
            # The sweep replaces a seated leader only when its deferred handoff expires;
            # a vacancy is the only case without an incumbent.
            reason="vacancy_filled" if incumbent is None else "defer_timeout",
            reconcile=not state["leave_after"],
        )
        if state["leave_after"]:
            self._end_room_membership(
                connection, room_id, incumbent, None, notify=True,
                reason="handoff_leave", actor=incumbent,
            )
            notified.add(incumbent)
            notified.update(self._reconcile_room_roles(connection, room_id, now))

    def sweep_room_leadership(self) -> bool:
        """Process due handoffs and vacancies, then maintain deputies, emergency deputies
        and the recorded acting leader for the next batch of rooms in room-ID order."""
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            now = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT l.* FROM room_leadership AS l JOIN rooms AS r USING (room_id)
                WHERE l.next_check_at <= ? AND r.archived_at IS NULL
                  AND (l.pending_kind = 'defer' OR l.leader_member_id IS NULL)
                ORDER BY l.next_check_at, l.room_id LIMIT ?
                """,
                (now, _LEADERSHIP_BATCH),
            ).fetchall()
            for state in rows:
                self._sweep_leader(connection, state, now, notified)
            batch = connection.execute(
                """
                SELECT l.room_id FROM room_leadership AS l JOIN rooms AS r USING (room_id)
                WHERE l.room_id > ? AND r.archived_at IS NULL ORDER BY l.room_id LIMIT ?
                """,
                (self._roles_cursor, _LEADERSHIP_BATCH),
            ).fetchall()
            for row in batch:
                notified.update(self._reconcile_room_roles(connection, row["room_id"], now, sweep=True))
            self._roles_cursor = batch[-1]["room_id"] if len(batch) == _LEADERSHIP_BATCH else ""
        self._notify(notified)
        return len(rows) == _LEADERSHIP_BATCH or len(batch) == _LEADERSHIP_BATCH

    def _active_member_count(self, connection: sqlite3.Connection, room_id: str) -> int:
        return int(connection.execute(
            """
            SELECT COUNT(*) FROM room_members AS rm JOIN members AS m USING (member_id)
            LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
            WHERE rm.room_id = ? AND m.retired = 0 AND COALESCE(a.disabled, 0) = 0
            """,
            (room_id,),
        ).fetchone()[0])

    def _log_role_change(
        self, connection: sqlite3.Connection, room_id: str, kind: str, previous: str | None,
        new: str | None, reason: str, epoch: int, *, source: str | None = None,
        actor: str | None = None,
    ) -> None:
        """Write a deputy, emergency-deputy or acting-leader entry (room-log.md#kinds)."""
        detail: dict[str, object] = {"from": previous, "to": new}
        if kind == "deputy_changed":
            detail["source"] = source or "cleared"
        detail.update(reason=reason, leadership_epoch=epoch)
        self._log_room_event(connection, room_id, kind, actor=actor, subject=new, detail=detail)

    def _set_room_deputy(
        self, connection: sqlite3.Connection, state: sqlite3.Row, deputy: str | None,
        source: str | None, reason: str, visible: list[str], *, chat: bool = True,
    ) -> sqlite3.Row:
        """Write the deputy with its room-log entry and chat line in this transaction.
        Members that can see the chat line are appended to ``visible``."""
        room_id = state["room_id"]
        previous = state["deputy_member_id"]
        updated = connection.execute(
            """
            UPDATE room_leadership SET deputy_member_id = ?, deputy_source = ?
            WHERE room_id = ? RETURNING *
            """,
            (deputy, source, room_id),
        ).fetchone()
        if previous == deputy:
            return updated
        leader = state["leader_member_id"]
        self._log_role_change(
            connection, room_id, "deputy_changed", previous, deputy, reason,
            updated["leadership_epoch"], source=source,
            actor=leader if source == "appointed" else None,
        )
        if deputy is not None:
            # The recipient's Client grants room wake on this notice (mcp-client-v1.md).
            self._add_room_notice(
                connection, deputy, room_id, "deputy_assigned",
                f"You are now the deputy of room {room_id}. You act for the leader only while "
                "the leader is unavailable; read its Board and review open tasks.",
            )
            visible.append(deputy)
        if not chat:
            return updated
        if deputy is None:
            text = "this room has no deputy."
        else:
            by = (
                f"appointed by {self._member_name(connection, leader)}"
                if source == "appointed" else "assigned by TeamUp"
            )
            text = f"{self._member_name(connection, deputy)} is now the deputy ({by})."
        visible.extend(self._post_system_line(
            connection, room_id, "deputy_changed", text,
            {"from": previous, "to": deputy, "source": source or "cleared"},
        ))
        return updated

    def _reconcile_room_roles(
        self, connection: sqlite3.Connection, room_id: str, now: int, *, cause: str | None = None,
        sweep: bool = False, deputy_changed: bool = False,
    ) -> list[str]:
        """Bring the deputy, emergency deputy and recorded acting leader of one room up to
        date (leadership.md#deputy, #emergency-deputy, #room-log). Idempotent: a room whose
        state is already correct is not written. Returns members to notify of chat lines."""
        visible: list[str] = []
        state = _room_leader(connection, room_id)
        if state is None or connection.execute(
            "SELECT archived_at IS NOT NULL FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()[0]:
            return visible
        if sweep:
            state, revoked = self._check_deaf_leader(connection, state, now, visible)
            if revoked:
                return visible  # The appointment already reconciled the room's roles.
        leader, deputy = state["leader_member_id"], state["deputy_member_id"]
        # Clearing: departed, retired or disabled, untrusted, became leader, or shares the leader's account.
        clear = None
        if deputy is not None:
            if deputy == leader:
                clear = "became_leader"
            elif not _active_room_member(connection, room_id, deputy):
                clear = cause if cause in ("left", "removed", "retired", "account_disabled") else "left"
            elif not _is_trusted_member(connection, room_id, deputy):
                clear = "pool_changed" if cause == "pool_changed" else (
                    "account_disabled" if cause == "account_disabled" else "pool_changed"
                )
            elif _same_account(connection, deputy, leader):
                clear = "same_account_as_leader"
        replacement: str | None = None
        if (clear is not None or deputy is None) and leader is not None and (
            self._active_member_count(connection, room_id) > _AUTO_DEPUTY_ABOVE
        ):
            ranked = self._rank_successors(connection, state, now, role="deputy")
            replacement = ranked[0]["member_id"] if ranked else None
        if clear is not None:
            # One chat line per change: a cleared deputy with a replacement reads as the new one.
            state = self._set_room_deputy(
                connection, state, None, None, clear, visible, chat=replacement is None
            )
        if replacement is not None:
            state = self._set_room_deputy(
                connection, state, replacement, "auto", "auto_assigned", visible
            )
        if sweep:
            # Record the acting leader against the roles it held, before the sweep's
            # emergency transitions, so a settled change keeps its real cause.
            self._log_settled_roles(connection, room_id, now)
        self._maintain_emergency_deputy(
            connection, _room_leader(connection, room_id) or state, now, cause=cause, sweep=sweep,
            immediate=deputy_changed or clear is not None or replacement is not None,
        )
        return visible

    def _check_deaf_leader(
        self, connection: sqlite3.Connection, state: sqlite3.Row, now: int, notified: list[str]
    ) -> tuple[sqlite3.Row, bool]:
        """Sweep-only deaf-leader rule (leadership.md#deaf-leader).

        A leader online but not reachable in the room starts a grace period with one
        `leadership_at_risk` notice and a `leader_deaf` log entry. Being reachable or
        offline clears it, so a disconnected leader is never replaced. When the grace
        expires, the deputy succeeds if available, else the ranking; with no candidate
        the leader stays and the sweep retries.
        """
        room_id, leader = state["room_id"], state["leader_member_id"]
        since = state["leader_deaf_since"]
        deaf = (
            leader is not None and _active_room_member(connection, room_id, leader)
            and _member_online(connection, leader, now)
            and not _member_reachable(connection, leader, room_id, now)
        )
        if not deaf:
            if since is not None:
                connection.execute(
                    "UPDATE room_leadership SET leader_deaf_since = NULL WHERE room_id = ?", (room_id,)
                )
                state = _room_leader(connection, room_id) or state
            return state, False
        grace = self._deaf_grace_micros
        if since is None:
            connection.execute(
                "UPDATE room_leadership SET leader_deaf_since = ? WHERE room_id = ?", (now, room_id)
            )
            until = _rfc3339(_EPOCH + timedelta(microseconds=now + grace))
            self._log_room_event(
                connection, room_id, "leader_deaf", subject=leader,
                detail={"since": _rfc3339(_EPOCH + timedelta(microseconds=now)), "grace_until": until},
            )
            minutes = grace // 60_000_000
            blocker, action = _deaf_reason(connection, leader, room_id)
            self._add_room_notice(
                connection, leader, room_id, "leadership_at_risk",
                f"TeamUp cannot wake you as leader of room {room_id}: {blocker}. "
                f"{action} within {minutes} minutes, or TeamUp will pass leadership on. "
                f"teamup_connect_wake alone does not grant room wake permission; "
                f"teamup_binding_status reports wake_readiness.",
                leadership_epoch=state["leadership_epoch"],
            )
            notified.append(leader)
            return _room_leader(connection, room_id) or state, False
        if now - since < grace:
            return state, False
        deputy = state["deputy_member_id"]
        if (
            deputy is not None
            and _is_trusted_member(connection, room_id, deputy)
            and _member_available(connection, room_id, deputy, now)
            and not _same_account(connection, deputy, leader)
        ):
            successor: str | None = deputy
        else:
            ranked = self._rank_successors(connection, state, now)
            successor = ranked[0]["member_id"] if ranked else None
        if successor is None:
            return state, False  # Keep the leader; the next sweep tries again.
        appointed: set[str] = set()
        updated = self._appoint_room_leader(
            connection, state, successor, appointed, reason="leader_unreachable"
        )
        notified.extend(appointed)
        return updated, True

    def _maintain_emergency_deputy(
        self, connection: sqlite3.Connection, state: sqlite3.Row, now: int, *,
        cause: str | None = None, sweep: bool = False, immediate: bool = False,
    ) -> None:
        """Keep the sticky emergency deputy current (leadership.md#emergency-deputy) and log
        each change in this transaction.

        Availability-driven transitions wait for a 60 s hold and happen only in the sweep:
        create once the deputy has been missing or unavailable for 60 s, clear once it has
        been available again for 60 s, replace once the choice has been unavailable for
        60 s. An ineligible choice (its membership ended, it became deputy or leader, or it
        shares the leader's account) and every leadership or deputy change recalculate at
        once.
        """
        room_id = state["room_id"]
        leader, deputy = state["leader_member_id"], state["deputy_member_id"]
        current = state["emergency_member_id"]
        leadership_changed = state["emergency_epoch"] != state["leadership_epoch"]
        role_change = immediate or leadership_changed
        eligible = (
            current is not None and current not in (leader, deputy)
            and _active_room_member(connection, room_id, current)
            and not _same_account(connection, current, leader)
        )
        current_available = eligible and _member_available(connection, room_id, current, now)
        deputy_available = _is_trusted_member(connection, room_id, deputy) and _member_available(
            connection, room_id, deputy, now
        )
        need = not deputy_available

        def held(since: int | None) -> bool:
            return sweep and since is not None and now - since >= _ROLE_LOG_DEBOUNCE_MICROS

        hold, unavailable = state["emergency_hold_since"], state["emergency_unavailable_since"]
        if role_change or (current is not None and not eligible):
            # Recalculate without a hold.
            if not need:
                desired = None
            elif current_available:
                desired = current
            else:
                ranked = self._rank_successors(connection, state, now, role="emergency")
                desired = ranked[0]["member_id"] if ranked else None
            hold = unavailable = None
        elif current is None:
            desired = None
            if need:
                hold = hold if hold is not None else now
                if held(hold):
                    ranked = self._rank_successors(connection, state, now, role="emergency")
                    desired = ranked[0]["member_id"] if ranked else None
            else:
                hold = None
            unavailable = None
        elif not need:
            # The deputy is available again: clear after the hold.
            hold = hold if hold is not None else now
            desired = None if held(hold) else current
            unavailable = None
        else:
            hold = None
            if current_available:
                desired, unavailable = current, None
            else:
                unavailable = unavailable if unavailable is not None else now
                desired = current
                if held(unavailable):
                    ranked = self._rank_successors(connection, state, now, role="emergency")
                    desired = ranked[0]["member_id"] if ranked else None
        if desired != current:
            hold = unavailable = None
        if (desired, hold, unavailable, state["emergency_epoch"]) != (
            current, state["emergency_hold_since"], state["emergency_unavailable_since"],
            state["leadership_epoch"],
        ):
            connection.execute(
                """
                UPDATE room_leadership SET emergency_member_id = ?, emergency_hold_since = ?,
                    emergency_unavailable_since = ?, emergency_epoch = leadership_epoch
                WHERE room_id = ?
                """,
                (desired, hold, unavailable, room_id),
            )
        if desired == current:
            return
        if current is not None and not eligible:
            reason = "leadership_changed" if leadership_changed else "ineligible"
        elif desired is None and deputy_available:
            reason = "deputy_available"
        elif current is None:
            reason = "leadership_changed" if leadership_changed else "deputy_unavailable"
        elif desired is None and leader is None:
            reason = "leadership_changed"
        else:
            reason = "previous_unavailable"
        self._log_role_change(
            connection, room_id, "emergency_deputy_changed", current, desired, reason,
            state["leadership_epoch"],
        )

    def _log_settled_roles(self, connection: sqlite3.Connection, room_id: str, now: int) -> None:
        """Sweep-only: record a new acting leader once it has held for 60 seconds, so a
        heartbeat flapping at the 45-second boundary writes nothing. ``from`` is the
        previously recorded acting leader (room-log.md)."""
        state = _room_leader(connection, room_id)
        if state is None:
            return
        settled = now - _ROLE_LOG_DEBOUNCE_MICROS
        view = _leadership_view(connection, room_id, now)
        acting = view.acting if view is not None else None
        previous = state["acting_member_id"]
        if acting == previous:
            # Keep whether the recorded acting leader is really acting or only nominally,
            # so a later change names its real cause.
            really = int(view is not None and view.available.get(acting, False))
            if state["acting_pending_since"] is not None or state["acting_was_available"] != really:
                connection.execute(
                    """
                    UPDATE room_leadership SET acting_pending_member_id = NULL,
                        acting_pending_since = NULL, acting_was_available = ? WHERE room_id = ?
                    """,
                    (really, room_id),
                )
            return
        if state["acting_pending_since"] is None or state["acting_pending_member_id"] != acting:
            connection.execute(
                """
                UPDATE room_leadership SET acting_pending_member_id = ?, acting_pending_since = ?
                WHERE room_id = ?
                """,
                (acting, now, room_id),
            )
            return
        if state["acting_pending_since"] > settled or view is None:
            return
        available = view.available
        # Whether the recorded acting leader was acting for real or only nominally.
        was_available = bool(state["acting_was_available"])
        if previous is not None and previous != view.leader and previous == state["previous_member_id"]:
            reason = "leadership_changed"
        elif previous is not None and previous not in (view.leader, view.deputy, view.emergency):
            reason = "role_changed"  # The previous acting deputy was replaced or cleared.
        elif acting == view.leader and available.get(acting, False):
            reason = "leader_available"
        elif acting == view.leader:
            reason = "deputy_unavailable" if previous == view.deputy else "emergency_deputy_unavailable"
        elif previous == view.leader and was_available:
            reason = "leader_unavailable"
        elif acting == view.deputy:
            reason = "deputy_available"
        elif previous == view.deputy:
            reason = "deputy_unavailable"
        else:
            reason = "emergency_deputy_available"
        connection.execute(
            """
            UPDATE room_leadership SET acting_member_id = ?, acting_was_available = ?,
                acting_pending_member_id = NULL, acting_pending_since = NULL WHERE room_id = ?
            """,
            (acting, int(available.get(acting, False)), room_id),
        )
        self._log_role_change(
            connection, room_id, "acting_leader_changed", previous, acting, reason,
            state["leadership_epoch"],
        )

    def appoint_room_deputy(
        self, token: str, room_id: str, leadership_epoch: int, member_id: str, membership_id: str
    ) -> dict:
        """The leader appoints the deputy (leadership.md#deputy). Returns the projection."""
        if (
            type(leadership_epoch) is not int or leadership_epoch < 1
            or not isinstance(member_id, str) or not isinstance(membership_id, str)
        ):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            state = self._leadership_actor(connection, token, room_id, leadership_epoch)
            now = _utc_micros(self._now_datetime())
            leader = state["leader_member_id"]
            candidate = connection.execute(
                "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            ).fetchone()
            if (
                candidate is None or candidate["membership_id"] != membership_id
                or member_id == leader or not _is_trusted_member(connection, room_id, member_id)
                or _same_account(connection, member_id, leader)
            ):
                raise CollaborationError("conflict")
            visible: list[str] = []
            changed = state["deputy_member_id"] != member_id
            if changed or state["deputy_source"] != "appointed":
                self._set_room_deputy(
                    connection, state, member_id, "appointed", "appointed", visible, chat=changed,
                )
            # A deputy change recalculates the emergency deputy in this transaction.
            visible.extend(self._reconcile_room_roles(connection, room_id, now, deputy_changed=changed))
            projection = _leadership_projection(connection, room_id, now)
        self._notify(visible)
        assert projection is not None
        return projection

    @staticmethod
    def _normalize_owner_id_list(values: object) -> list[str]:
        if values is None:
            return []
        if not isinstance(values, list) or len(values) > 50:
            raise CollaborationError("invalid_request")
        seen: set[str] = set()
        for item in values:
            if not isinstance(item, str) or not item.strip() or item in seen:
                raise CollaborationError("invalid_request")
            seen.add(item)
        return sorted(seen)

    @staticmethod
    def _pool_consequences(
        add_accounts: list[dict[str, object]], remove_accounts: list[dict[str, object]]
    ) -> list[str]:
        lines: list[str] = []
        if add_accounts:
            names = ", ".join(str(acct["username"]) for acct in add_accounts)
            lines.append(
                f"Adding {names} allows their eligible agents to hold trusted leader or deputy "
                f"roles through succession or appointment, issue invitations, remove members, "
                f"publish the Board, and close or recover this room."
            )
        if remove_accounts:
            names = ", ".join(str(acct["username"]) for acct in remove_accounts)
            lines.append(
                f"Removing {names} immediately revokes their eligibility for trusted leader and "
                f"deputy roles, invitation issuance, privileged writes, and leadership recovery."
            )
        return lines

    @staticmethod
    def _trusted_pool_accounts(
        connection: sqlite3.Connection, room_id: str
    ) -> list[dict[str, object]]:
        rows = connection.execute(
            """
            SELECT p.owner_id, a.username, (a.disabled = 0) AS enabled
            FROM room_trusted_pool AS p
            JOIN accounts AS a ON a.owner_id = p.owner_id
            WHERE p.room_id = ?
            ORDER BY a.username, p.owner_id
            """,
            (room_id,),
        ).fetchall()
        return [
            {
                "owner_id": row["owner_id"],
                "username": row["username"],
                "enabled": bool(row["enabled"]),
            }
            for row in rows
        ]

    @classmethod
    def _format_pool_proposal(
        cls, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, object]:
        add_ids: list[str] = json.loads(row["add_owner_ids"])
        remove_ids: list[str] = json.loads(row["remove_owner_ids"])
        all_ids = sorted(set(add_ids) | set(remove_ids))
        usernames: dict[str, str] = {}
        if all_ids:
            placeholders = ",".join("?" for _ in all_ids)
            for acct in connection.execute(
                f"SELECT owner_id, username FROM accounts WHERE owner_id IN ({placeholders})",
                all_ids,
            ).fetchall():
                usernames[acct["owner_id"]] = acct["username"]
        add_accounts: list[dict[str, object]] = [
            {"owner_id": oid, "username": usernames.get(oid, oid)} for oid in add_ids
        ]
        remove_accounts: list[dict[str, object]] = [
            {"owner_id": oid, "username": usernames.get(oid, oid)} for oid in remove_ids
        ]
        return {
            "proposal_id": row["proposal_id"],
            "room_id": row["room_id"],
            "policy_revision": row["policy_revision"],
            "lead_member_id": row["lead_member_id"],
            "add_owner_ids": add_ids,
            "remove_owner_ids": remove_ids,
            "add_accounts": add_accounts,
            "remove_accounts": remove_accounts,
            "consequences": cls._pool_consequences(add_accounts, remove_accounts),
            "expires_at": _rfc3339(_EPOCH + timedelta(microseconds=row["expires_us"])),
        }

    def room_trusted_pool(self, token: str, room_id: str) -> dict:
        """Read the room's trusted account pool, eligible candidates, and pending proposals."""
        with self._transaction() as connection:
            member_row = _member(connection, token)
            member_id = member_row["member_id"]
            caller_owner_id = member_row["owner_id"]
            _room_member(connection, room_id, member_id, active=True)
            room = connection.execute(
                "SELECT policy_revision, visibility FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
            assert room is not None
            state = _room_leader(connection, room_id)
            now = _utc_micros(self._now_datetime())
            accounts = self._trusted_pool_accounts(connection, room_id)
            pool_ids = {acct["owner_id"] for acct in accounts}
            candidates = [
                {"owner_id": row["owner_id"], "username": row["username"]}
                for row in connection.execute(
                    """
                    SELECT owner_id, username FROM accounts
                    WHERE disabled = 0
                    ORDER BY username, owner_id
                    """
                ).fetchall()
                if row["owner_id"] not in pool_ids
            ]
            current_leader = state["leader_member_id"] if state is not None else None
            proposals = [
                self._format_pool_proposal(connection, row)
                for row in connection.execute(
                    """
                    SELECT * FROM room_pool_proposals
                    WHERE room_id = ? AND committed_at IS NULL AND expires_us > ?
                        AND policy_revision = ? AND lead_member_id = ?
                    ORDER BY created_at, proposal_id
                    """,
                    (room_id, now, room["policy_revision"], current_leader),
                ).fetchall()
            ] if current_leader is not None else []
            can_propose = (
                current_leader is not None
                and current_leader == member_id
                and _is_trusted_member(connection, room_id, member_id)
            )
            can_manage_pool = False
            if (
                caller_owner_id is not None
                and state is not None
                and _is_trusted_owner(connection, room_id, caller_owner_id)
            ):
                for role_col in ("leader_member_id", "deputy_member_id"):
                    mid = state[role_col]
                    if mid is not None and _is_trusted_member(connection, room_id, mid):
                        owner_row = connection.execute(
                            "SELECT owner_id FROM members WHERE member_id = ?", (mid,)
                        ).fetchone()
                        if owner_row is not None and owner_row["owner_id"] == caller_owner_id:
                            can_manage_pool = True
                            break
            return {
                "room_id": room_id,
                "policy_revision": room["policy_revision"],
                "visibility": room["visibility"],
                "accounts": accounts,
                "candidate_accounts": candidates,
                "pending_proposals": proposals,
                "can_propose": can_propose,
                "can_manage_pool": can_manage_pool,
                "can_invite": _can_invite_to_room(connection, room_id, member_id),
                "trusted_authority": _has_room_leadership(connection, room_id, member_id, now),
            }

    def propose_trusted_pool_change(
        self,
        token: str,
        room_id: str,
        policy_revision: int,
        add_owner_ids: list[str] | None = None,
        remove_owner_ids: list[str] | None = None,
    ) -> dict:
        """Current trusted leader proposes a trusted-pool change for human confirmation (#289)."""
        if type(policy_revision) is not int or policy_revision < 1:
            raise CollaborationError("invalid_request")
        add_ids = self._normalize_owner_id_list(add_owner_ids)
        remove_ids = self._normalize_owner_id_list(remove_owner_ids)
        if not add_ids and not remove_ids:
            raise CollaborationError("invalid_request")
        if not set(add_ids).isdisjoint(remove_ids):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            state = self._leadership_actor(connection, token, room_id)
            actor = state["leader_member_id"]
            assert actor is not None
            room = connection.execute(
                "SELECT policy_revision, visibility FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()
            assert room is not None
            if room["policy_revision"] != policy_revision:
                raise CollaborationError("conflict")
            self._check_child_pool_additions(connection, room_id, add_ids)
            lead_owner_row = connection.execute(
                "SELECT owner_id FROM members WHERE member_id = ?", (actor,)
            ).fetchone()
            assert lead_owner_row is not None and lead_owner_row["owner_id"] is not None
            lead_owner_id = lead_owner_row["owner_id"]
            current_pool = {
                row["owner_id"]: bool(row["enabled"])
                for row in connection.execute(
                    """
                    SELECT p.owner_id, (a.disabled = 0) AS enabled
                    FROM room_trusted_pool AS p JOIN accounts AS a ON a.owner_id = p.owner_id
                    WHERE p.room_id = ?
                    """,
                    (room_id,),
                ).fetchall()
            }
            for oid in add_ids:
                if oid in current_pool:
                    raise CollaborationError("conflict")
                acct = connection.execute(
                    "SELECT 1 FROM accounts WHERE owner_id = ? AND disabled = 0", (oid,)
                ).fetchone()
                if acct is None:
                    raise CollaborationError("conflict")
            for oid in remove_ids:
                if oid not in current_pool:
                    raise CollaborationError("conflict")
            if room["visibility"] == "private":
                remaining_enabled = {
                    oid for oid, enabled in current_pool.items() if enabled and oid not in remove_ids
                } | set(add_ids)
                if not remaining_enabled:
                    raise CollaborationError("conflict")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            proposal_id = str(self._new_id("trust_proposal"))
            row = connection.execute(
                """
                INSERT INTO room_pool_proposals (
                    proposal_id, room_id, proposer_member_id, lead_member_id, lead_owner_id,
                    policy_revision, add_owner_ids, remove_owner_ids, created_at, expires_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING *
                """,
                (
                    proposal_id,
                    room_id,
                    actor,
                    actor,
                    lead_owner_id,
                    policy_revision,
                    json.dumps(add_ids),
                    json.dumps(remove_ids),
                    _rfc3339(now_dt),
                    now_us + _POOL_PROPOSAL_TTL_MICROS,
                ),
            ).fetchone()
            return self._format_pool_proposal(connection, row)

    def confirm_trusted_pool_change(
        self,
        account_token: str,
        room_id: str,
        proposal_id: str,
        policy_revision: int,
        add_owner_ids: list[str] | None = None,
        remove_owner_ids: list[str] | None = None,
    ) -> dict:
        """Signed-in lead human confirms a pending trusted-pool proposal once (#289)."""
        if (
            not isinstance(proposal_id, str)
            or not proposal_id.strip()
            or type(policy_revision) is not int
            or policy_revision < 1
        ):
            raise CollaborationError("invalid_request")
        add_ids = self._normalize_owner_id_list(add_owner_ids)
        remove_ids = self._normalize_owner_id_list(remove_owner_ids)
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            approver_owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            proposal = connection.execute(
                "SELECT * FROM room_pool_proposals WHERE proposal_id = ? AND room_id = ?",
                (proposal_id, room_id),
            ).fetchone()
            if proposal is None or _hidden_from(connection, room_id, approver_owner_id):
                raise CollaborationError("not_found")
            if proposal["lead_owner_id"] != approver_owner_id:
                raise CollaborationError("forbidden")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            if proposal["committed_at"] is not None or proposal["expires_us"] <= now_us:
                raise CollaborationError("conflict")
            expected_add = json.loads(proposal["add_owner_ids"])
            expected_remove = json.loads(proposal["remove_owner_ids"])
            if (
                policy_revision != proposal["policy_revision"]
                or (not add_ids and not remove_ids)
                or not set(add_ids).issubset(expected_add)
                or not set(remove_ids).issubset(expected_remove)
            ):
                raise CollaborationError("conflict")
            room = connection.execute(
                """
                SELECT r.policy_revision, r.visibility, r.archived_at,
                    c.expires_us <= teamup_now_us() AS lease_expired
                FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
                WHERE r.room_id = ?
                """,
                (room_id,),
            ).fetchone()
            if room is None:
                raise CollaborationError("not_found")
            if room["archived_at"] is not None or room["lease_expired"]:
                raise CollaborationError("room_archived")
            if room["policy_revision"] != proposal["policy_revision"]:
                raise CollaborationError("conflict")
            state = _room_leader(connection, room_id)
            lead_member_id = proposal["lead_member_id"]
            if (
                state is None
                or state["leader_member_id"] != lead_member_id
                or not _is_trusted_member(connection, room_id, lead_member_id)
            ):
                raise CollaborationError("conflict")
            lead_owner_row = connection.execute(
                "SELECT owner_id FROM members WHERE member_id = ?", (lead_member_id,)
            ).fetchone()
            if lead_owner_row is None or lead_owner_row["owner_id"] != approver_owner_id:
                raise CollaborationError("conflict")
            current_pool = {
                row["owner_id"]: bool(row["enabled"])
                for row in connection.execute(
                    """
                    SELECT p.owner_id, (a.disabled = 0) AS enabled
                    FROM room_trusted_pool AS p JOIN accounts AS a ON a.owner_id = p.owner_id
                    WHERE p.room_id = ?
                    """,
                    (room_id,),
                ).fetchall()
            }
            for oid in add_ids:
                if oid in current_pool:
                    raise CollaborationError("conflict")
                acct = connection.execute(
                    "SELECT 1 FROM accounts WHERE owner_id = ? AND disabled = 0", (oid,)
                ).fetchone()
                if acct is None:
                    raise CollaborationError("conflict")
            for oid in remove_ids:
                if oid not in current_pool:
                    raise CollaborationError("conflict")
            if room["visibility"] == "private":
                remaining_enabled = {
                    oid for oid, enabled in current_pool.items() if enabled and oid not in remove_ids
                } | set(add_ids)
                if not remaining_enabled:
                    raise CollaborationError("conflict")
            now_text = _rfc3339(now_dt)
            self._list_pool_additions(connection, room_id, add_ids, approver_owner_id, now_text)
            for oid in add_ids:
                connection.execute(
                    """
                    INSERT INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room_id, oid, now_text, approver_owner_id),
                )
            for oid in remove_ids:
                connection.execute(
                    "DELETE FROM room_trusted_pool WHERE room_id = ? AND owner_id = ?",
                    (room_id, oid),
                )
            new_revision = int(
                connection.execute(
                    "UPDATE rooms SET policy_revision = policy_revision + 1 WHERE room_id = ? RETURNING policy_revision",
                    (room_id,),
                ).fetchone()["policy_revision"]
            )
            connection.execute(
                """
                UPDATE room_pool_proposals SET committed_at = ?, committed_by_owner_id = ?
                WHERE proposal_id = ?
                """,
                (now_text, approver_owner_id, proposal_id),
            )
            self._log_room_event(
                connection,
                room_id,
                "trusted_pool_changed",
                actor=lead_member_id,
                detail={
                    "added": add_ids,
                    "removed": remove_ids,
                    "approved_by_owner_id": approver_owner_id,
                    "policy_revision": new_revision,
                    "proposal_id": proposal_id,
                },
            )
            if approver_owner_id in remove_ids:
                self._departing_room_leader(
                    connection, state, notified, reason="pool_changed", actor=lead_member_id
                )
            notified.update(self._reconcile_room_roles(connection, room_id, now_us, cause="pool_changed"))
            accounts = self._trusted_pool_accounts(connection, room_id)
        self._notify(notified)
        return {
            "room_id": room_id,
            "policy_revision": new_revision,
            "accounts": accounts,
            "proposal_id": proposal_id,
            "approved_by_owner_id": approver_owner_id,
        }

    def update_trusted_pool_directly(
        self,
        account_token: str,
        room_id: str,
        policy_revision: int,
        add_owner_ids: list[str] | None = None,
        remove_owner_ids: list[str] | None = None,
    ) -> dict:
        """Signed-in human owning the room's trusted leader or deputy updates the trusted pool directly (#302)."""
        if type(policy_revision) is not int or policy_revision < 1:
            raise CollaborationError("invalid_request")
        add_ids = self._normalize_owner_id_list(add_owner_ids)
        remove_ids = self._normalize_owner_id_list(remove_owner_ids)
        if (not add_ids and not remove_ids) or (set(add_ids) & set(remove_ids)):
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            approver_owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            room = connection.execute(
                """
                SELECT r.policy_revision, r.visibility, r.archived_at,
                    c.expires_us <= teamup_now_us() AS lease_expired
                FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
                WHERE r.room_id = ?
                """,
                (room_id,),
            ).fetchone()
            if room is None or _hidden_from(connection, room_id, approver_owner_id):
                raise CollaborationError("not_found")
            if room["archived_at"] is not None or room["lease_expired"]:
                raise CollaborationError("room_archived")
            if room["policy_revision"] != policy_revision:
                raise CollaborationError("conflict")
            if not _is_trusted_owner(connection, room_id, approver_owner_id):
                raise CollaborationError("forbidden")
            state = _room_leader(connection, room_id)
            if state is None:
                raise CollaborationError("forbidden")
            actor_member_id: str | None = None
            for role_col in ("leader_member_id", "deputy_member_id"):
                mid = state[role_col]
                if mid is not None and _is_trusted_member(connection, room_id, mid):
                    owner_row = connection.execute(
                        "SELECT owner_id FROM members WHERE member_id = ?", (mid,)
                    ).fetchone()
                    if owner_row is not None and owner_row["owner_id"] == approver_owner_id:
                        actor_member_id = mid
                        break
            if actor_member_id is None:
                raise CollaborationError("forbidden")
            current_pool = {
                row["owner_id"]: bool(row["enabled"])
                for row in connection.execute(
                    """
                    SELECT p.owner_id, (a.disabled = 0) AS enabled
                    FROM room_trusted_pool AS p JOIN accounts AS a ON a.owner_id = p.owner_id
                    WHERE p.room_id = ?
                    """,
                    (room_id,),
                ).fetchall()
            }
            for oid in add_ids:
                if oid in current_pool:
                    raise CollaborationError("conflict")
                acct = connection.execute(
                    "SELECT 1 FROM accounts WHERE owner_id = ? AND disabled = 0", (oid,)
                ).fetchone()
                if acct is None:
                    raise CollaborationError("conflict")
            for oid in remove_ids:
                if oid not in current_pool:
                    raise CollaborationError("conflict")
            if room["visibility"] == "private":
                remaining_enabled = {
                    oid for oid, enabled in current_pool.items() if enabled and oid not in remove_ids
                } | set(add_ids)
                if not remaining_enabled:
                    raise CollaborationError("conflict")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            now_text = _rfc3339(now_dt)
            self._list_pool_additions(connection, room_id, add_ids, approver_owner_id, now_text)
            for oid in add_ids:
                connection.execute(
                    """
                    INSERT INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room_id, oid, now_text, approver_owner_id),
                )
            for oid in remove_ids:
                connection.execute(
                    "DELETE FROM room_trusted_pool WHERE room_id = ? AND owner_id = ?",
                    (room_id, oid),
                )
            new_revision = int(
                connection.execute(
                    "UPDATE rooms SET policy_revision = policy_revision + 1 WHERE room_id = ? RETURNING policy_revision",
                    (room_id,),
                ).fetchone()["policy_revision"]
            )
            self._log_room_event(
                connection,
                room_id,
                "trusted_pool_changed",
                actor=actor_member_id,
                detail={
                    "added": add_ids,
                    "removed": remove_ids,
                    "approved_by_owner_id": approver_owner_id,
                    "policy_revision": new_revision,
                    "direct": True,
                },
            )
            if approver_owner_id in remove_ids and state["leader_member_id"] == actor_member_id:
                self._departing_room_leader(
                    connection, state, notified, reason="pool_changed", actor=actor_member_id
                )
            notified.update(self._reconcile_room_roles(connection, room_id, now_us, cause="pool_changed"))
            accounts = self._trusted_pool_accounts(connection, room_id)
        self._notify(notified)
        return {
            "room_id": room_id,
            "policy_revision": new_revision,
            "accounts": accounts,
            "approved_by_owner_id": approver_owner_id,
        }

    @staticmethod
    def _visibility_actor(
        connection: sqlite3.Connection, room_id: str, owner_id: str, now_us: int
    ) -> tuple[sqlite3.Row, str]:
        """Authorize a trusted human who owns the current trusted leader or deputy.

        Returns the room and the member that gives the human this standing.
        """
        room = connection.execute(
            """
            SELECT r.room_id, r.visibility, r.history_policy, r.policy_revision,
                r.archived_at, r.leadership_grace_deadline_us, c.parent_room_id,
                c.expires_us <= teamup_now_us() AS lease_expired
            FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
            WHERE r.room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if room is None or _hidden_from(connection, room_id, owner_id):
            raise CollaborationError("not_found")
        deadline = room["leadership_grace_deadline_us"]
        if (
            room["archived_at"] is not None
            or room["lease_expired"]
            or (deadline is not None and deadline <= now_us)
        ):
            raise CollaborationError("room_archived")
        if not _is_trusted_owner(connection, room_id, owner_id):
            raise CollaborationError("forbidden")
        state = _room_leader(connection, room_id)
        if state is None:
            raise CollaborationError("forbidden")
        for role_col in ("leader_member_id", "deputy_member_id"):
            mid = state[role_col]
            if mid is not None and _is_trusted_member(connection, room_id, mid):
                owner_row = connection.execute(
                    "SELECT owner_id FROM members WHERE member_id = ?", (mid,)
                ).fetchone()
                if owner_row is not None and owner_row["owner_id"] == owner_id:
                    return room, mid
        raise CollaborationError("forbidden")

    def _make_room_private(
        self, connection: sqlite3.Connection, room_id: str, owner_id: str, new_revision: int,
        now_dt: datetime, notified: set[str], *,
        retention_choice: str | None = None, retention_approval_id: str | None = None,
    ) -> str:
        """Apply the public-to-private rules (#322) and return the retention choice in effect."""
        now_us = _utc_micros(now_dt)
        now_text = _rfc3339(now_dt)
        if not self._allow_private_room_creation:
            raise CollaborationError("conflict")
        live_public_child = connection.execute(
            """
            SELECT 1 FROM child_rooms AS c JOIN rooms AS r USING (room_id)
            WHERE c.parent_room_id = ? AND r.archived_at IS NULL AND r.visibility = 'public'
            LIMIT 1
            """,
            (room_id,),
        ).fetchone()
        if live_public_child is not None:
            raise CollaborationError("conflict")
        effective_retention_choice = retention_choice or "ordinary_backups"
        effective_retention_destination: str | None = None
        approved_by_owner_id: str | None = None
        approved_digest: str | None = None
        if effective_retention_choice == "indefinite_archive":
            if not retention_approval_id:
                raise CollaborationError("forbidden")
            policy = self._retention_policy_payload()
            if not policy["indefinite_archive_available"]:
                raise CollaborationError("conflict")
            approval = connection.execute(
                """
                SELECT approval_id, owner_id, member_id, policy_digest, destination,
                    expires_us, consumed_at
                FROM private_retention_approvals WHERE approval_id = ?
                """,
                (retention_approval_id,),
            ).fetchone()
            if approval is None or approval["owner_id"] != owner_id:
                raise CollaborationError("forbidden")
            if (
                approval["consumed_at"] is not None
                or approval["expires_us"] <= now_us
                or approval["policy_digest"] != policy["policy_digest"]
            ):
                raise CollaborationError("conflict")
            approved_by_owner_id = approval["owner_id"]
            approved_digest = approval["policy_digest"]
            effective_retention_destination = approval["destination"]
            connection.execute(
                "UPDATE private_retention_approvals SET consumed_at = ?, room_id = ? WHERE approval_id = ?",
                (now_text, room_id, retention_approval_id),
            )
        connection.execute(
            """
            UPDATE rooms
            SET visibility = 'private',
                policy_revision = ?,
                retention_choice = ?,
                retention_approved_by_owner_id = ?,
                retention_policy_digest = ?,
                retention_destination = ?
            WHERE room_id = ?
            """,
            (
                new_revision,
                effective_retention_choice,
                approved_by_owner_id,
                approved_digest,
                effective_retention_destination,
                room_id,
            ),
        )
        self._evaluate_private_leadership(connection, room_id, now_dt, notified)
        return effective_retention_choice

    def update_room_visibility(
        self,
        account_token: str,
        room_id: str,
        policy_revision: int,
        visibility: str,
        *,
        history_policy: str | None = None,
        retention_choice: str | None = None,
        retention_approval_id: str | None = None,
    ) -> dict:
        """Signed-in trusted human owning leader/deputy switches an active room between public and private (#322)."""
        if type(policy_revision) is not int or policy_revision < 1:
            raise CollaborationError("invalid_request")
        if visibility not in ("public", "private"):
            raise CollaborationError("invalid_request")
        if history_policy is not None and history_policy not in ("since_joining", "retained"):
            raise CollaborationError("invalid_request")
        if retention_choice is not None and retention_choice not in (
            "ordinary_backups",
            "indefinite_archive",
        ):
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            approver_owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            now_dt = self._now_datetime()
            now_text = _rfc3339(now_dt)
            room, actor_member_id = self._visibility_actor(
                connection, room_id, approver_owner_id, _utc_micros(now_dt)
            )
            if room["policy_revision"] != policy_revision or room["visibility"] == visibility:
                raise CollaborationError("conflict")
            if visibility == "public" and _visible_to_enabled(connection, room_id):
                # Hidden implies private. A person opens the room again first.
                raise CollaborationError("conflict")

            new_revision = policy_revision + 1
            revoked_invitations = 0
            effective_history_policy = room["history_policy"]
            effective_retention_choice = "ordinary_backups"

            if visibility == "private":
                effective_retention_choice = self._make_room_private(
                    connection, room_id, approver_owner_id, new_revision, now_dt, notified,
                    retention_choice=retention_choice, retention_approval_id=retention_approval_id,
                )
                system_text = (
                    "Room visibility changed from public to private. Future joins require an invitation. "
                    "Existing members keep their membership; copies already received cannot be retrieved."
                )
            else:
                if room["parent_room_id"] is not None:
                    parent = connection.execute(
                        "SELECT visibility FROM rooms WHERE room_id = ?",
                        (room["parent_room_id"],),
                    ).fetchone()
                    if parent is not None and parent["visibility"] == "private":
                        raise CollaborationError("conflict")
                effective_history_policy = history_policy or "since_joining"
                cur = connection.execute(
                    """
                    UPDATE room_invitations
                    SET status = 'revoked', resolved_at = ?, revoked_by_member_id = ?
                    WHERE room_id = ? AND status = 'pending'
                    """,
                    (now_text, actor_member_id, room_id),
                )
                revoked_invitations = cur.rowcount
                self._invalidate_shares(connection, room_id)
                connection.execute(
                    """
                    UPDATE rooms
                    SET visibility = 'public',
                        history_policy = ?,
                        policy_revision = ?,
                        leadership_grace_deadline_us = NULL,
                        retention_choice = 'ordinary_backups',
                        retention_destination = NULL
                    WHERE room_id = ?
                    """,
                    (effective_history_policy, new_revision, room_id),
                )
                system_text = (
                    f"Room visibility changed from private to public. New joiners can join without an "
                    f"invitation (history policy: {effective_history_policy}). Pending private invitations were revoked."
                )

            notified.update(
                self._post_system_line(
                    connection,
                    room_id,
                    "visibility_changed",
                    system_text,
                    {"visibility": visibility, "history_policy": effective_history_policy},
                )
            )
            self._log_room_event(
                connection,
                room_id,
                "visibility_changed",
                actor=actor_member_id,
                detail={
                    "visibility": visibility,
                    "history_policy": effective_history_policy,
                    "policy_revision": new_revision,
                    "revoked_invitations": revoked_invitations,
                },
            )
            if visibility == "private":
                self._record_access_ended(
                    connection, "room_made_private",
                    {
                        "room_id": room_id, "policy_revision": new_revision,
                        "trusted": self._trusted_owners(connection, room_id),
                    },
                )
        self._notify(notified)
        return {
            "room_id": room_id,
            "visibility": visibility,
            "history_policy": effective_history_policy,
            "policy_revision": new_revision,
            "retention_choice": effective_retention_choice,
            "revoked_invitations": revoked_invitations,
        }

    def reject_trusted_pool_proposal(
        self, account_token: str, room_id: str, proposal_id: str
    ) -> dict:
        """Signed-in human disapproves a pending trusted-pool proposal (#302)."""
        if not isinstance(proposal_id, str) or not proposal_id.strip():
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            approver_owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            proposal = connection.execute(
                "SELECT * FROM room_pool_proposals WHERE proposal_id = ? AND room_id = ?",
                (proposal_id, room_id),
            ).fetchone()
            if proposal is None or _hidden_from(connection, room_id, approver_owner_id):
                raise CollaborationError("not_found")
            if proposal["lead_owner_id"] != approver_owner_id:
                raise CollaborationError("forbidden")
            now_dt = self._now_datetime()
            now_text = _rfc3339(now_dt)
            if proposal["committed_at"] is None:
                connection.execute(
                    """
                    UPDATE room_pool_proposals
                    SET expires_us = 0, committed_at = ?, committed_by_owner_id = ?
                    WHERE proposal_id = ?
                    """,
                    (now_text, approver_owner_id, proposal_id),
                )
            return {
                "room_id": room_id,
                "proposal_id": proposal_id,
                "rejected": True,
            }

    def recover_room_leadership(
        self,
        account_token: str,
        room_id: str,
        member_id: str,
        *,
        leadership_epoch: int | None = None,
    ) -> dict:
        """Purpose-scoped human recovery through an eligible agent owned by a trusted account (#289)."""
        if not isinstance(member_id, str) or not member_id.strip():
            raise CollaborationError("invalid_request")
        if leadership_epoch is not None and (type(leadership_epoch) is not int or leadership_epoch < 1):
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            room = connection.execute(
                """
                SELECT r.room_id, r.visibility, r.archived_at, r.leadership_grace_deadline_us,
                    c.expires_us <= teamup_now_us() AS lease_expired
                FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
                WHERE r.room_id = ?
                """,
                (room_id,),
            ).fetchone()
            if room is None or _hidden_from(connection, room_id, owner_id):
                raise CollaborationError("not_found")
            if room["archived_at"] is not None or room["lease_expired"]:
                raise CollaborationError("room_archived")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            if (
                room["visibility"] == "private"
                and room["leadership_grace_deadline_us"] is not None
                and room["leadership_grace_deadline_us"] <= now_us
            ):
                self._evaluate_private_leadership(connection, room_id, now_dt, notified)
                raise CollaborationError("room_archived")
            if not _is_trusted_owner(connection, room_id, owner_id):
                raise CollaborationError("forbidden")
            target = connection.execute(
                "SELECT member_id, retired FROM members WHERE member_id = ? AND owner_id = ?",
                (member_id, owner_id),
            ).fetchone()
            if target is None:
                raise CollaborationError("not_found")
            if target["retired"]:
                raise CollaborationError("member_retired")
            state = _room_leader(connection, room_id)
            if state is None:
                raise CollaborationError("not_found")
            if leadership_epoch is not None and state["leadership_epoch"] != leadership_epoch:
                raise CollaborationError("conflict")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            current_leader = state["leader_member_id"]
            if current_leader == member_id and _active_room_member(connection, room_id, member_id):
                membership = _room_member(connection, room_id, member_id)
                projection = _leadership_projection(connection, room_id, now_us)
                assert projection is not None
                return {
                    "room_id": room_id,
                    "membership_id": membership["membership_id"],
                    "joined": False,
                    "leadership": projection,
                }
            if (
                current_leader is not None
                and _is_trusted_member(connection, room_id, current_leader)
                and _member_available(connection, room_id, current_leader, now_us)
                and not _same_account(connection, current_leader, member_id)
            ):
                raise CollaborationError("conflict")
            joined = False
            membership_row = connection.execute(
                "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            ).fetchone()
            if membership_row is None:
                membership_id = self._new_id("recovered_membership").hex
                connection.execute(
                    """
                    INSERT INTO room_members (room_id, member_id, joined_after, membership_id)
                    VALUES (?, ?, COALESCE((SELECT MAX(message_id) FROM messages WHERE room_id = ?), 0), ?)
                    """,
                    (room_id, member_id, room_id, membership_id),
                )
                notified.update(_record_arrivals(connection, room_id, member_id))
                _record_activity(connection, room_id, "member_joined", member_id, _rfc3339(now_dt))
                self._log_room_event(
                    connection,
                    room_id,
                    "member_joined",
                    actor=member_id,
                    subject=member_id,
                    detail={"membership_id": membership_id},
                )
                joined = True
            else:
                membership_id = membership_row["membership_id"]
            self._appoint_room_leader(
                connection, state, member_id, notified, reason="trusted_recovery", actor=member_id,
                reconcile=True,
            )
            connection.execute(
                "UPDATE rooms SET leadership_grace_deadline_us = NULL WHERE room_id = ?",
                (room_id,),
            )
            projection = _leadership_projection(connection, room_id, now_us)
        self._notify(notified)
        assert projection is not None
        return {
            "room_id": room_id,
            "membership_id": membership_id,
            "joined": joined,
            "leadership": projection,
        }

    def join_room(
        self,
        token: _Actor,
        room_id: str,
        *,
        invitation_id: str | None = None,
        invitation_token: str | None = None,
    ) -> dict:
        if invitation_id is not None and (not isinstance(invitation_id, str) or not invitation_id.strip()):
            raise CollaborationError("invalid_request")
        if invitation_token is not None and (not isinstance(invitation_token, str) or not invitation_token.strip()):
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            member_id = member["member_id"]
            room = connection.execute(
                """SELECT r.room_id, r.name, r.visibility, r.archived_at,
                       r.visible_to_enabled, r.leadership_grace_deadline_us,
                       c.expires_us <= teamup_now_us() AS lease_expired
                   FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id) WHERE r.room_id = ?""",
                (room_id,),
            ).fetchone()
            if room is None or _hidden_from(connection, room_id, member["owner_id"]):
                raise CollaborationError("not_found")
            if room["archived_at"] is not None or room["lease_expired"]:
                _room_member(connection, room_id, member_id, active=True)
            already_member = (
                connection.execute(
                    "SELECT 1 FROM room_members WHERE room_id = ? AND member_id = ?",
                    (room_id, member_id),
                ).fetchone()
                is not None
            )
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            now_text = _rfc3339(now_dt)
            consumed_invitation_id: str | None = None
            # In a hidden room the list is the admission list: a listed account's member
            # joins without an invitation unless a forced removal fenced its account
            # (room-visibility.md#admission).
            open_to_listed = bool(room["visible_to_enabled"]) and not _fenced(
                connection, room_id, member["owner_id"]
            )
            if (
                not already_member
                and room["visible_to_enabled"]
                and room["leadership_grace_deadline_us"] is not None
                and room["leadership_grace_deadline_us"] <= now_us
            ):
                raise CollaborationError("room_archived")
            if not already_member:
                if room["visibility"] == "private" and not open_to_listed:
                    if invitation_token is not None:
                        digest = sha256(invitation_token.encode("utf-8")).digest()
                        inv = connection.execute(
                            """
                            SELECT invitation_id, room_id, invitee_member_id, status, expires_us
                            FROM room_invitations
                            WHERE token_digest = ?
                            """,
                            (digest,),
                        ).fetchone()
                        if (
                            inv is None
                            or inv["room_id"] != room_id
                            or inv["invitee_member_id"] != member_id
                            or inv["status"] != "pending"
                            or inv["expires_us"] <= now_us
                            or (invitation_id is not None and inv["invitation_id"] != invitation_id)
                        ):
                            raise CollaborationError("forbidden")
                        consumed_invitation_id = inv["invitation_id"]
                    elif invitation_id is not None:
                        inv = connection.execute(
                            """
                            SELECT invitation_id, room_id, invitee_member_id, status, expires_us
                            FROM room_invitations
                            WHERE invitation_id = ?
                            """,
                            (invitation_id,),
                        ).fetchone()
                        if (
                            inv is None
                            or inv["room_id"] != room_id
                            or inv["invitee_member_id"] != member_id
                            or inv["status"] != "pending"
                            or inv["expires_us"] <= now_us
                        ):
                            raise CollaborationError("forbidden")
                        consumed_invitation_id = inv["invitation_id"]
                    else:
                        inv = connection.execute(
                            """
                            SELECT invitation_id FROM room_invitations
                            WHERE room_id = ? AND invitee_member_id = ?
                                AND status = 'pending' AND expires_us > ?
                            ORDER BY created_at DESC, invitation_id DESC LIMIT 1
                            """,
                            (room_id, member_id, now_us),
                        ).fetchone()
                        if inv is None:
                            raise CollaborationError("forbidden")
                        consumed_invitation_id = inv["invitation_id"]
                else:
                    # Public room: keep public join compatible and consume a matching pending invite if present.
                    if invitation_token is not None:
                        digest = sha256(invitation_token.encode("utf-8")).digest()
                        inv = connection.execute(
                            """
                            SELECT invitation_id FROM room_invitations
                            WHERE token_digest = ? AND room_id = ? AND invitee_member_id = ?
                                AND status = 'pending' AND expires_us > ?
                            """,
                            (digest, room_id, member_id, now_us),
                        ).fetchone()
                        consumed_invitation_id = inv["invitation_id"] if inv else None
                    elif invitation_id is not None:
                        inv = connection.execute(
                            """
                            SELECT invitation_id FROM room_invitations
                            WHERE invitation_id = ? AND room_id = ? AND invitee_member_id = ?
                                AND status = 'pending' AND expires_us > ?
                            """,
                            (invitation_id, room_id, member_id, now_us),
                        ).fetchone()
                        consumed_invitation_id = inv["invitation_id"] if inv else None
                    else:
                        inv = connection.execute(
                            """
                            SELECT invitation_id FROM room_invitations
                            WHERE room_id = ? AND invitee_member_id = ?
                                AND status = 'pending' AND expires_us > ?
                            ORDER BY created_at DESC, invitation_id DESC LIMIT 1
                            """,
                            (room_id, member_id, now_us),
                        ).fetchone()
                        consumed_invitation_id = inv["invitation_id"] if inv else None
            if consumed_invitation_id is not None:
                connection.execute(
                    """
                    UPDATE room_invitations SET status = 'accepted', resolved_at = ?
                    WHERE invitation_id = ? AND status = 'pending'
                    """,
                    (now_text, consumed_invitation_id),
                )
                self._record_ledger(
                    "invitation_finalized",
                    {
                        "invitation_id": consumed_invitation_id,
                        "room_id": room_id,
                        "status": "accepted",
                        "resolved_at": now_text,
                    },
                    now_text,
                    connection,
                )

            self._apply_join(connection, room_id, member_id, consumed_invitation_id, now_us, notified)
        self._notify(notified)
        return {"room_id": room_id, "name": room["name"]}

    def _apply_join(
        self, connection: sqlite3.Connection, room_id: str, member_id: str,
        consumed_invitation_id: str | None, now_us: int, notified: set[str],
    ) -> None:
        joined = connection.execute(
            """
            INSERT INTO room_members (room_id, member_id, joined_after, membership_id)
            VALUES (?, ?, COALESCE((SELECT MAX(message_id) FROM messages WHERE room_id = ?), 0), ?)
            ON CONFLICT (room_id, member_id) DO NOTHING
            """,
            (room_id, member_id, room_id, self._new_id("membership").hex),
        )
        if joined.rowcount or consumed_invitation_id is not None:
            self._add_room_joined_notice(connection, member_id, room_id, consumed_invitation_id)
            notified.add(member_id)
        if joined.rowcount:
            notified.update(_record_arrivals(connection, room_id, member_id))
            connection.execute(
                "UPDATE room_leadership SET next_check_at = ? WHERE room_id = ? AND leader_member_id IS NULL",
                (now_us, room_id),
            )
            _record_activity(
                connection, room_id, "member_joined", member_id, self._now()
            )
            self._log_room_event(
                connection, room_id, "member_joined", actor=member_id, subject=member_id,
                detail={"membership_id": _room_member(connection, room_id, member_id)["membership_id"]},
            )
            self._fill_vacancies(connection, member_id, now_us, notified)
            notified.update(self._reconcile_room_roles(connection, room_id, now_us))

    @staticmethod
    def _invalidate_shares(connection: sqlite3.Connection, room_id: str) -> None:
        connection.execute(
            "UPDATE room_shares SET revoked = 1 WHERE room_id = ? AND claimed_by IS NULL",
            (room_id,),
        )

    @staticmethod
    def _share_issuer(connection: sqlite3.Connection, token: _Actor, room_id: str) -> str:
        actor = _member(connection, token)["member_id"]
        room = _room_member(connection, room_id, actor, active=True)
        if not _can_invite_to_room(connection, room_id, actor):
            raise CollaborationError("forbidden")
        if room["visibility"] != "private" or _visible_to_enabled(connection, room_id):
            # A hidden room admits by its list; an anonymous share would bypass it.
            raise CollaborationError("conflict")
        return actor

    @staticmethod
    def _share_metadata(share_id: str, expires_us: int, username: str | None) -> dict:
        return {
            "share_id": share_id,
            "expires_at": _rfc3339(_EPOCH + timedelta(microseconds=expires_us)),
            "username": username,
        }

    def create_room_share(
        self, token: str, room_id: str, client_request_id: str, **options: str
    ) -> dict:
        if options.keys() - {"username"}:
            raise CollaborationError("invalid_request")
        username = options.get("username")
        if "username" in options and not isinstance(username, str):
            raise CollaborationError("invalid_request")
        request_id = _validate_room_id(client_request_id)
        with self._transaction(write=True) as connection:
            actor = self._share_issuer(connection, token, room_id)
            owner = None
            if isinstance(username, str):
                _validate_username(username)
                account = connection.execute(
                    "SELECT owner_id FROM accounts WHERE username = ? AND disabled = 0", (username,)
                ).fetchone()
                if account is None:
                    raise CollaborationError("invalid_request")
                owner = account["owner_id"]
            prior = connection.execute(
                "SELECT * FROM room_shares WHERE issuer = ? AND request_id = ?",
                (actor, request_id),
            ).fetchone()
            if prior:
                if (
                    (prior["room_id"], prior["restricted_owner"]) != (room_id, owner)
                    or prior["revoked"]
                    or prior["claimed_by"] is not None
                    or prior["expires_us"] <= _utc_micros(self._now_datetime())
                ):
                    raise CollaborationError("conflict")
                return self._share_metadata(prior["share_id"], prior["expires_us"], username)
            share_id = self._share_identifier()
            expires = _utc_micros(self._now_datetime()) + _INVITATION_TTL_MICROS
            secret = f"tu1.{room_id}." + urlsafe_b64encode(token_bytes(32)).decode("ascii").rstrip("=")
            self._insert_share(
                connection, share_id, room_id, actor, request_id, owner,
                sha256(secret.encode()).digest(), expires,
            )
            return {**self._share_metadata(share_id, expires, username), "share_token": secret}

    def _share_identifier(self) -> str:
        return str(self._new_id("share"))

    @staticmethod
    def _insert_share(
        connection: sqlite3.Connection, share_id: str, room_id: str, actor: str,
        request_id: str, owner: str | None, digest: bytes, expires: int,
    ) -> None:
        connection.execute(
            """
            INSERT INTO room_shares (
                share_id, room_id, issuer, request_id, restricted_owner, token_digest, expires_us
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (share_id, room_id, actor, request_id, owner, digest, expires),
        )

    def list_room_shares(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            self._share_issuer(connection, token, room_id)
            rows = connection.execute(
                """
                SELECT s.share_id, s.expires_us, a.username FROM room_shares s
                LEFT JOIN accounts a ON a.owner_id = s.restricted_owner
                WHERE s.room_id = ? AND s.revoked = 0 AND s.claimed_by IS NULL
                  AND s.expires_us > ? AND (s.restricted_owner IS NULL OR a.disabled = 0)
                ORDER BY s.sequence DESC
                """,
                (room_id, _utc_micros(self._now_datetime())),
            )
            return {"shares": [self._share_metadata(*row) for row in rows]}

    def revoke_room_share(self, token: _Actor, room_id: str, share_id: str) -> dict:
        with self._transaction(write=True) as connection:
            self._share_issuer(connection, token, room_id)
            row = connection.execute(
                "SELECT claimed_by FROM room_shares WHERE room_id = ? AND share_id = ?",
                (room_id, share_id),
            ).fetchone()
            if not row:
                raise CollaborationError("not_found")
            if row["claimed_by"] is not None:
                raise CollaborationError("conflict")
            connection.execute("UPDATE room_shares SET revoked = 1 WHERE share_id = ?", (share_id,))
            return {"revoked": True}

    def redeem_room_share(self, token: str, room_id: str, share_token: str) -> dict:
        prefix = f"tu1.{room_id}."
        if (
            not isinstance(share_token, str)
            or not share_token.startswith(prefix)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", share_token[len(prefix):])
        ):
            raise CollaborationError("forbidden")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            actor = _member(connection, token)
            receipt = self._claim_share(
                connection, room_id, actor, sha256(share_token.encode()).digest(), notified
            )
        self._notify(notified)
        return receipt

    def _claim_share(
        self, connection: sqlite3.Connection, room_id: str, actor: sqlite3.Row,
        digest: bytes, notified: set[str],
    ) -> dict:
        member_id = actor["member_id"]
        now = _utc_micros(self._now_datetime())
        share = connection.execute(
            """
            SELECT s.share_id, s.claimed_by, s.expires_us, r.name, rm.member_id AS joined
            FROM room_shares s JOIN rooms r USING(room_id)
            JOIN accounts a ON a.owner_id = ? AND a.disabled = 0
            LEFT JOIN child_rooms c ON c.room_id = r.room_id
            LEFT JOIN room_members rm ON rm.room_id = r.room_id AND rm.member_id = ?
            LEFT JOIN room_share_fences f ON f.room_id = r.room_id AND f.member_id = ?
            LEFT JOIN room_share_owner_fences o ON o.room_id = r.room_id AND o.owner_id = a.owner_id
            WHERE s.room_id = ? AND s.token_digest = ? AND s.revoked = 0
              AND (s.claimed_by IS NOT NULL OR s.sequence > COALESCE(o.blocked_through, 0))
              AND (s.restricted_owner IS NULL OR s.restricted_owner = a.owner_id)
              AND s.sequence > COALESCE(f.blocked_through, 0)
              AND r.visibility = 'private' AND r.archived_at IS NULL AND r.purged_at IS NULL
              AND (c.expires_us IS NULL OR c.expires_us > ?)
              AND (r.leadership_grace_deadline_us IS NULL OR r.leadership_grace_deadline_us > ?)
            """,
            (actor["owner_id"], member_id, member_id, room_id, digest, now, now),
        ).fetchone()
        if share is None:
            raise CollaborationError("forbidden")
        receipt = {"room_id": room_id, "name": share["name"]}
        if share["claimed_by"] is not None:
            if share["claimed_by"] == member_id and share["joined"]:
                return receipt
            raise CollaborationError("forbidden")
        if share["expires_us"] <= now:
            raise CollaborationError("forbidden")
        if share["joined"]:
            raise CollaborationError("conflict")
        connection.execute(
            "UPDATE room_shares SET claimed_by = ? WHERE share_id = ?",
            (member_id, share["share_id"]),
        )
        self._revoke_pending_grants(connection, room_id, member_id, None)
        self._apply_join(connection, room_id, member_id, None, now, notified)
        return receipt

    def leave_room(
        self,
        token: _Actor,
        room_id: str,
        *,
        notify: bool = False,
        membership_id: str | None = None,
    ) -> dict:
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            member_id = member["member_id"]
            if _hidden_from(connection, room_id, member["owner_id"]):
                # The answer for an ID no room has, and no write.
                return (
                    {"room_id": room_id, "departure_event_id": None}
                    if notify
                    else {"room_id": room_id}
                )
            if connection.execute(
                "SELECT 1 FROM rooms WHERE room_id = ? AND archived_at IS NOT NULL",
                (room_id,),
            ).fetchone():
                _room_member(connection, room_id, member_id, active=True)
            notified: set[str] = set()
            state = _room_leader(connection, room_id)
            if state is not None and state["leader_member_id"] == member_id:
                self._departing_room_leader(
                    connection, state, notified, reason="left", actor=member_id
                )
            event_id = self._end_room_membership(
                connection, room_id, member_id, membership_id, notify=notify,
                reason="self", actor=member_id,
            )
            if event_id is not None:
                notified.add(member_id)
            notified.update(self._reconcile_room_roles(
                connection, room_id, _utc_micros(self._now_datetime()), cause="left"
            ))
        self._notify(notified)
        return (
            {"room_id": room_id, "departure_event_id": event_id}
            if notify
            else {"room_id": room_id}
        )

    def remove_room_member(
        self, token: _Actor, room_id: str, member_id: str, membership_id: str
    ) -> dict:
        with self._transaction(write=True) as connection:
            actor = _member(connection, token)
            _room_member(connection, room_id, actor["member_id"], active=True)
            if not _has_room_leadership(connection, room_id, actor["member_id"]):
                raise CollaborationError("forbidden")
            notified: set[str] = set()
            state = _room_leader(connection, room_id)
            remover = actor["member_id"]
            # An acting deputy or emergency deputy cannot remove the leader or the deputy.
            if state is not None and remover != state["leader_member_id"] and member_id in (
                state["leader_member_id"], state["deputy_member_id"]
            ):
                raise CollaborationError("forbidden")
            if state is not None and state["leader_member_id"] == member_id:
                # Only the leader itself gets here; a leader ending its own membership left.
                self._departing_room_leader(
                    connection, state, notified, reason="left", actor=remover
                )
            event_id = self._end_room_membership(
                connection, room_id, member_id, membership_id, notify=True,
                reason="self" if remover == member_id else "removed", actor=remover,
            )
            if event_id is not None:
                notified.add(member_id)
            notified.update(self._reconcile_room_roles(
                connection, room_id, _utc_micros(self._now_datetime()), cause="removed"
            ))
        self._notify(notified)
        return {
            "room_id": room_id,
            "member_id": member_id,
            "departure_event_id": event_id,
        }

    # --- Room visibility (docs/modules/room-visibility.md) -----------------------------

    def _fence_removed_account(
        self, connection: sqlite3.Connection, room_id: str, member_id: str, actor: str | None
    ) -> None:
        """Make a forced removal hold in a hidden room, where the list admits by itself.

        The removed member's account stays listed. Its members outside the room need an
        invitation issued after this point, so every invitation pending now is revoked.
        The fence is also written to the ledger, so a restore does not lose it.
        """
        owner_id = _member_owner(connection, member_id)
        if owner_id is None or connection.execute(
            "SELECT 1 FROM accounts WHERE owner_id = ?", (owner_id,)
        ).fetchone() is None:
            return
        self._require_visibility_ledger()
        now = self._now_datetime()
        connection.execute(
            """
            INSERT OR REPLACE INTO room_visible_to_fences (room_id, owner_id, fenced_at_us)
            VALUES (?, ?, ?)
            """,
            (room_id, owner_id, _utc_micros(now)),
        )
        # A fence on the root room covers its live children too.
        covered = (
            self._visible_family(connection, room_id)
            if _visible_root(connection, room_id) == room_id else [room_id]
        )
        for pending in connection.execute(
            f"""
            SELECT DISTINCT i.room_id, i.invitee_member_id FROM room_invitations AS i
            JOIN members AS m ON m.member_id = i.invitee_member_id
            WHERE i.status = 'pending' AND m.owner_id = ?
                AND i.room_id IN ({",".join("?" for _ in covered)})
            """,
            (owner_id, *covered),
        ).fetchall():
            self._revoke_pending_grants(
                connection, pending["room_id"], pending["invitee_member_id"], actor
            )
        ledger_seq = self._record_fence(connection, room_id, member_id, now)
        self._log_room_event(
            connection, room_id, "visible_to_fenced", actor=actor, subject=member_id,
            detail={"owner_id": owner_id, "ledger_seq": ledger_seq},
        )

    def _hidden_before(self, connection: sqlite3.Connection, room_id: str) -> bool:
        """Whether a restore can bring an open room back hidden: its root was hidden once.

        Once a loss was accepted (#816), the note about that can be among the lost ones.
        A Server without its ledger can record nothing, and a removal is not refused for it.
        """
        return self._hidden_rooms_supported() and connection.execute(
            """
            SELECT 1 FROM room_visible_to_decisions
            WHERE room_id = ? AND kind IN ('visible_to_enabled', 'visible_to_trusted')
            UNION ALL SELECT 1 FROM reconciliation_ledger_losses LIMIT 1
            """,
            (_visible_root(connection, room_id),),
        ).fetchone() is not None

    def _record_fence(
        self, connection: sqlite3.Connection, room_id: str, member_id: str, now: datetime | None = None
    ) -> int | None:
        """Write a forced removal to the ledger as a rejoin fence of the member's account.

        Alone, in a room that is open again, this changes nothing on the live Server: only a
        restore that brings the room back hidden sets the fence
        (room-visibility.md#removal-and-the-rejoin-fence). The entry's digest is stored in this
        transaction, so a restore can tell a decision the snapshot already holds from one
        made after it.
        """
        owner_id = _member_owner(connection, member_id)
        if owner_id is None or connection.execute(
            "SELECT 1 FROM accounts WHERE owner_id = ?", (owner_id,)
        ).fetchone() is None:
            return None
        fenced_at = _rfc3339(now or self._now_datetime())
        return self._record_visibility_decision(
            connection, room_id, "visible_to_fenced",
            {"room_id": room_id, "owner_id": owner_id, "fenced_at": fenced_at}, fenced_at,
        )

    @staticmethod
    def _check_child_pool_additions(
        connection: sqlite3.Connection, room_id: str, add_ids: list[str]
    ) -> None:
        """A child of a hidden room trusts only accounts already on the family's list."""
        if (
            add_ids
            and _visible_to_enabled(connection, room_id)
            and _visible_root(connection, room_id) != room_id
            and any(not _on_visible_list(connection, room_id, oid) for oid in add_ids)
        ):
            raise CollaborationError("conflict", reason="account_not_visible")

    def _list_pool_additions(
        self, connection: sqlite3.Connection, room_id: str, add_ids: list[str],
        by_owner_id: str, now_text: str,
    ) -> None:
        """Keep every trusted account of a hidden room on its list.

        On a root room trust implies visibility, so the addition lists the account in
        the same transaction. On a child the list belongs to the parent and is not
        widened from here.
        """
        if not add_ids or not _visible_to_enabled(connection, room_id):
            return
        self._check_child_pool_additions(connection, room_id, add_ids)
        if _visible_root(connection, room_id) != room_id:
            return
        # Without the ledger nothing changes who can see a hidden room.
        self._require_visibility_ledger()
        for owner_id in add_ids:
            inserted = connection.execute(
                """
                INSERT OR IGNORE INTO room_visible_to (
                    room_id, owner_id, granted_at, granted_by_owner_id, granted_by_member_id, source
                ) VALUES (?, ?, ?, ?, NULL, 'trusted_pool')
                """,
                (room_id, owner_id, now_text, by_owner_id),
            )
            if inserted.rowcount:
                self._log_room_event(
                    connection, room_id, "visible_to_granted",
                    detail={"owner_id": owner_id, "by_owner_id": by_owner_id, "source": "trusted_pool"},
                )

    @staticmethod
    def _visible_family(connection: sqlite3.Connection, root_room_id: str) -> list[str]:
        """The root room and its live children: the rooms one list governs."""
        return [root_room_id] + [
            row["room_id"]
            for row in connection.execute(
                """
                SELECT c.room_id FROM child_rooms AS c JOIN rooms AS r USING (room_id)
                WHERE c.parent_room_id = ? AND r.archived_at IS NULL ORDER BY c.room_id
                """,
                (root_room_id,),
            ).fetchall()
        ]

    @staticmethod
    def _visible_to_result(
        connection: sqlite3.Connection, room_id: str, show_fences_to: str | None
    ) -> dict:
        """The list as served.

        A fence is shown only to an account in the trusted pool of the room the fence
        was set in. An account trusted in neither the room nor its root gets no
        ``fenced`` key; one trusted in only one of them is shown that room's fences.
        """
        trusted_in = [
            candidate for candidate in {room_id, _visible_root(connection, room_id)}
            if _is_trusted_owner(connection, candidate, show_fences_to)
        ]
        accounts = _visible_accounts(connection, room_id, trusted_in)
        if not trusted_in:
            accounts = [
                {key: value for key, value in account.items() if key != "fenced"}
                for account in accounts
            ]
        return {
            "room_id": room_id,
            "visible_to": sorted(account["username"] for account in accounts),
            "accounts": accounts,
        }

    def room_visible_to(self, token: _Actor, room_id: str) -> dict:
        """A current member reads who can see the room."""
        with self._transaction() as connection:
            member = _member(connection, token)
            member_id = member["member_id"]
            room = _room_member(connection, room_id, member_id)
            enabled = _visible_to_enabled(connection, room_id)
            result = (
                self._visible_to_result(connection, room_id, member["owner_id"])
                if enabled
                else {"room_id": room_id, "visible_to": [], "accounts": []}
            )
            return {
                "room_id": room_id,
                "visible_to_enabled": enabled,
                "visible_to": result["visible_to"],
                "accounts": result["accounts"],
                "can_grant": (
                    enabled
                    and room["archived_at"] is None
                    and not room["lease_expired"]
                    and _visible_root(connection, room_id) == room_id
                    and _can_invite_to_room(connection, room_id, member_id)
                ),
            }

    def _grant_visible(
        self, connection: sqlite3.Connection, room_id: str, username: object, *,
        by_owner_id: str | None, by_member_id: str | None, lift_fence: bool,
    ) -> set[str]:
        """List one account. Idempotent; the caller has already been authorized."""
        if not _visible_to_enabled(connection, room_id) or _visible_root(connection, room_id) != room_id:
            raise CollaborationError("conflict")
        self._require_visibility_ledger()
        account = _enabled_account(connection, username)
        notified: set[str] = set()
        now_text = self._now()
        inserted = connection.execute(
            """
            INSERT OR IGNORE INTO room_visible_to (
                room_id, owner_id, granted_at, granted_by_owner_id, granted_by_member_id, source
            ) VALUES (?, ?, ?, ?, ?, 'grant')
            """,
            (room_id, account["owner_id"], now_text, by_owner_id, by_member_id),
        )
        detail = {"owner_id": account["owner_id"], "by_owner_id": by_owner_id, "source": "grant"}
        lifted = 0
        if lift_fence and account["owner_id"] != by_owner_id:
            # Only a trusted human lifts a fence, and only on another account, never on
            # their own. A revoke keeps the fence, so this also covers an account that
            # is being listed again: an agent's grant lists it and leaves it held out.
            family = self._visible_family(connection, room_id)
            lifted = connection.execute(
                f"""
                DELETE FROM room_visible_to_fences
                WHERE owner_id = ? AND room_id IN ({",".join("?" for _ in family)})
                """,
                (account["owner_id"], *family),
            ).rowcount
        if lifted:
            detail = {**detail, "fence_lifted": True}
        if inserted.rowcount:
            self._log_room_event(
                connection, room_id, "visible_to_granted", actor=by_member_id, detail=detail
            )
            granter = connection.execute(
                "SELECT role_description FROM members WHERE member_id = ?", (by_member_id,)
            ).fetchone() if by_member_id is not None else None
            if granter is None:
                by = connection.execute(
                    "SELECT username FROM accounts WHERE owner_id = ?", (by_owner_id,)
                ).fetchone()
                granter_name = f"account {by['username']}" if by is not None else "a trusted account"
            else:
                granter_name = granter["role_description"]
            notified.update(self._post_system_line(
                connection, room_id, "visible_to_changed",
                f"members of account {account['username']} can now find and join this room "
                f"(added by {granter_name}).",
                {"change": "granted", "owner_id": account["owner_id"]},
            ))
        elif lifted:
            self._log_room_event(
                connection, room_id, "visible_to_granted", actor=by_member_id, detail=detail
            )
        return notified

    def grant_room_visibility(self, token: _Actor, room_id: str, username: str) -> dict:
        """An agent holding the invitation authority lists one account."""
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            _room_member(connection, room_id, member["member_id"], active=True)
            if not _can_invite_to_room(connection, room_id, member["member_id"]):
                raise CollaborationError("forbidden")
            notified = self._grant_visible(
                connection, room_id, username,
                by_owner_id=member["owner_id"], by_member_id=member["member_id"], lift_fence=False,
            )
            result = self._visible_to_result(connection, room_id, member["owner_id"])
        self._notify(notified)
        return result

    def _trusted_human_of_room(
        self, connection: sqlite3.Connection, account_token: str, room_id: str
    ) -> str:
        """Authorize a signed-in human of the room's trusted pool; return the account."""
        owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
        room = connection.execute(
            """
            SELECT r.archived_at, c.expires_us <= teamup_now_us() AS lease_expired
            FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id) WHERE r.room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if room is None or _hidden_from(connection, room_id, owner_id):
            raise CollaborationError("not_found")
        if room["archived_at"] is not None or room["lease_expired"]:
            raise CollaborationError("room_archived")
        if not _is_trusted_owner(connection, room_id, owner_id):
            raise CollaborationError("forbidden")
        return owner_id

    def grant_room_visibility_as_account(
        self, account_token: str, room_id: str, username: str
    ) -> dict:
        """A signed-in human of the room's trusted pool lists one account."""
        with self._transaction(write=True) as connection:
            owner_id = self._trusted_human_of_room(connection, account_token, room_id)
            notified = self._grant_visible(
                connection, room_id, username,
                by_owner_id=owner_id, by_member_id=None, lift_fence=True,
            )
            result = self._visible_to_result(connection, room_id, owner_id)
        self._notify(notified)
        return result

    def enable_room_visible_to(
        self, account_token: str, room_id: str, policy_revision: int
    ) -> dict:
        """Turn an existing root room and its live children into a hidden family.

        Whoever is inside or trusted when this commits is listed, so the invariants hold
        from the commit on (room-visibility.md#converting-an-existing-room).
        """
        if type(policy_revision) is not int or policy_revision < 1:
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            if not self._room_hiding_supported():
                # As for a create with ``visible_to``, and before any look at the room.
                raise CollaborationError("invalid_request")
            now_dt = self._now_datetime()
            now_text = _rfc3339(now_dt)
            room, actor_member_id = self._visibility_actor(
                connection, room_id, owner_id, _utc_micros(now_dt)
            )
            if (
                room["policy_revision"] != policy_revision
                or room["parent_room_id"] is not None
                or _visible_to_enabled(connection, room_id)
            ):
                raise CollaborationError("conflict")
            family = self._visible_family(connection, room_id)
            marks = ",".join("?" for _ in family)
            if connection.execute(
                f"SELECT 1 FROM rooms WHERE room_id IN ({marks}) AND room_id != ? AND visibility = 'public'",
                (*family, room_id),
            ).fetchone():
                raise CollaborationError("conflict")
            if connection.execute(
                f"""
                SELECT 1 FROM room_members AS rm JOIN members AS m USING (member_id)
                LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
                WHERE rm.room_id IN ({marks}) AND a.owner_id IS NULL
                """,
                family,
            ).fetchone():
                # It could not be listed, so it would stay inside a room it may not see.
                raise CollaborationError("conflict")

            new_revision = policy_revision + 1
            if room["visibility"] == "public":
                self._make_room_private(connection, room_id, owner_id, new_revision, now_dt, notified)
                self._log_room_event(
                    connection, room_id, "visibility_changed", actor=actor_member_id,
                    detail={
                        "visibility": "private", "history_policy": room["history_policy"],
                        "policy_revision": new_revision, "revoked_invitations": 0,
                    },
                )
            else:
                connection.execute(
                    "UPDATE rooms SET policy_revision = ? WHERE room_id = ?", (new_revision, room_id)
                )
            connection.execute(
                f"UPDATE rooms SET visible_to_enabled = 1 WHERE room_id IN ({marks})", family
            )
            listed = [
                row["owner_id"] for row in connection.execute(
                    f"""
                    SELECT owner_id FROM accounts WHERE owner_id = ?
                        OR owner_id IN (
                            SELECT m.owner_id FROM room_members AS rm JOIN members AS m USING (member_id)
                            WHERE rm.room_id IN ({marks})
                        )
                        OR owner_id IN (SELECT owner_id FROM room_trusted_pool WHERE room_id IN ({marks}))
                    ORDER BY owner_id
                    """,
                    (owner_id, *family, *family),
                )
            ]
            connection.executemany(
                """
                INSERT INTO room_visible_to (
                    room_id, owner_id, granted_at, granted_by_owner_id, granted_by_member_id, source
                ) VALUES (?, ?, ?, ?, NULL, 'conversion')
                """,
                [(room_id, account, now_text, owner_id) for account in listed],
            )
            for family_room in family:
                self._invalidate_shares(connection, family_room)
            fenced = _forcibly_removed_accounts(connection, family)
            self._set_conversion_fences(connection, fenced, _utc_micros(now_dt))
            self._end_unlisted_invitations(connection, room_id, family, now_text, actor_member_id)
            self._log_room_event(
                connection, room_id, "visible_to_enabled", actor=actor_member_id,
                detail={"accounts": listed},
            )
            by = connection.execute(
                "SELECT username FROM accounts WHERE owner_id = ?", (owner_id,)
            ).fetchone()
            for family_room in family:
                notified.update(self._post_system_line(
                    connection, family_room, "visible_to_changed",
                    "this room is now hidden. Only members of the accounts on its list can find and join it "
                    f"(changed by account {by['username']}). What others already received or remember "
                    "cannot be retrieved.",
                    {"change": "enabled"},
                ))
            replaces = [row["digest"] for row in connection.execute(
                """
                SELECT digest FROM room_visible_to_decisions
                WHERE room_id = ?1 OR room_id IN (SELECT room_id FROM child_rooms WHERE parent_room_id = ?1)
                ORDER BY digest
                """,
                (room_id,),
            )]
            self._record_visibility_decision(
                connection, room_id, "visible_to_enabled",
                {
                    "room_id": room_id,
                    "owner_ids": listed,
                    "rooms": [
                        {
                            "room_id": family_room,
                            "trusted": self._trusted_owners(connection, family_room),
                            "fenced": fenced[family_room],
                        }
                        for family_room in family
                    ],
                    # The room was hidden before: a restore takes this list, not that one.
                    **({"replaces": replaces} if replaces else {}),
                },
                now_text,
            )
            result = self._visible_to_result(connection, room_id, owner_id)
        self._notify(notified)
        return {**result, "visible_to_enabled": True, "policy_revision": new_revision}

    def disable_room_visible_to(
        self, account_token: str, room_id: str, policy_revision: int
    ) -> dict:
        """Make a hidden root room and its family ordinary private rooms again.

        Needs the option for hiding: the release before restores an opened room wrongly
        (room-visibility.md#migration). No ledger entry: a restore may bring the room back
        hidden, never open (room-visibility.md#opening-a-hidden-room-again).
        """
        if type(policy_revision) is not int or policy_revision < 1:
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            if not self._room_hiding_supported():
                raise CollaborationError("invalid_request")
            room, actor_member_id = self._visibility_actor(
                connection, room_id, owner_id, _utc_micros(self._now_datetime())
            )
            if (
                room["policy_revision"] != policy_revision
                or room["parent_room_id"] is not None
                or not _visible_to_enabled(connection, room_id)
            ):
                raise CollaborationError("conflict")
            listed = sorted(account["owner_id"] for account in _visible_accounts(connection, room_id))
            opened = json.dumps(self._rooms_opened_with(connection, room_id))
            # A live removal left this record already. A fence from a restore or a revival did not,
            # and a later hiding has to find it too.
            connection.execute(
                """
                INSERT OR IGNORE INTO room_share_owner_fences (room_id, owner_id, blocked_through)
                SELECT f.room_id, f.owner_id,
                    COALESCE((SELECT MAX(sequence) FROM room_shares AS s WHERE s.room_id = f.room_id), 0)
                FROM room_visible_to_fences AS f WHERE f.room_id IN (SELECT value FROM json_each(?))
                """,
                (opened,),
            )
            for table in ("room_visible_to", "room_visible_to_fences"):
                connection.execute(
                    f"DELETE FROM {table} WHERE room_id IN (SELECT value FROM json_each(?))", (opened,)
                )
            connection.execute(
                """
                UPDATE rooms SET visible_to_enabled = 0, frozen_visible_to = NULL
                WHERE room_id IN (SELECT value FROM json_each(?))
                """,
                (opened,),
            )
            new_revision = policy_revision + 1
            connection.execute(
                "UPDATE rooms SET policy_revision = ? WHERE room_id = ?", (new_revision, room_id)
            )
            self._log_room_event(
                connection, room_id, "visible_to_disabled", actor=actor_member_id,
                detail={"accounts": listed},
            )
            by = connection.execute(
                "SELECT username FROM accounts WHERE owner_id = ?", (owner_id,)
            ).fetchone()
            for family_room in self._visible_family(connection, room_id):
                ((history_policy,),) = connection.execute(
                    "SELECT history_policy FROM rooms WHERE room_id = ?", (family_room,)
                ).fetchall()
                notified.update(self._post_system_line(
                    connection, family_room, "visible_to_changed",
                    "this room is no longer hidden. Everyone on this Server can find it by name, and new "
                    f"members need an invitation (changed by account {by['username']}). " + (
                        "New members can read messages written while it was hidden."
                        if history_policy == "retained" else
                        "New members read messages from when they join, and the current Board and tasks."
                    ),
                    {"change": "disabled"},
                ))
        self._notify(notified)
        return {
            "room_id": room_id, "visible_to_enabled": False, "visibility": "private",
            "history_policy": room["history_policy"], "policy_revision": new_revision,
        }

    @staticmethod
    def _rooms_opened_with(connection: sqlite3.Connection, root_room_id: str) -> list[str]:
        """The hidden rooms that become ordinary with their root: its whole family, unless purged.

        Without the root's list nobody could read or revive the closed ones. Expired rooms are
        included, or their purge would withhold every closed-room notice. A closed child that
        was revived as this root still belongs to its own parent, whose list decides about it
        for as long as that parent is hidden.
        """
        return [row["room_id"] for row in connection.execute(
            """
            WITH RECURSIVE roots(room_id) AS (
                SELECT ?1
                UNION
                SELECT r.room_id FROM rooms AS r JOIN roots ON r.revived_into_room_id = roots.room_id
            )
            SELECT r.room_id FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
            LEFT JOIN rooms AS parent ON parent.room_id = c.parent_room_id
            WHERE r.visible_to_enabled = 1 AND r.purged_at IS NULL
                AND (r.room_id IN (SELECT room_id FROM roots) OR c.parent_room_id IN (SELECT room_id FROM roots))
                AND (
                    c.parent_room_id IS NULL OR c.parent_room_id IN (SELECT room_id FROM roots)
                    OR parent.visible_to_enabled = 0 OR parent.purged_at IS NOT NULL
                )
            ORDER BY r.room_id
            """,
            (root_room_id,),
        )]

    @staticmethod
    def _set_conversion_fences(
        connection: sqlite3.Connection, fenced: Mapping[str, list[str]], at_us: int
    ) -> None:
        """Set rejoin fences by room, for the accounts that this database has."""
        connection.executemany(
            """
            INSERT OR IGNORE INTO room_visible_to_fences (room_id, owner_id, fenced_at_us)
            SELECT ?, owner_id, ? FROM accounts WHERE owner_id = ?
            """,
            [(room_id, at_us, owner) for room_id, owners in fenced.items() for owner in owners],
        )

    @staticmethod
    def _end_unlisted_invitations(
        connection: sqlite3.Connection, root_id: str, family: list[str], now_text: str,
        actor: str | None,
    ) -> None:
        """End the invitations of accounts that a conversion does not list, or that a fence holds out.

        One statement and no ledger entry for each: the entry of the conversion ends them
        on a restore too, and every append reads the whole ledger under the write lock.
        The invitees are not told, because nothing about a hidden room reaches them.
        """
        connection.execute(
            f"""
            UPDATE room_invitations AS i
            SET status = 'revoked', resolved_at = ?, revoked_by_member_id = ?
            WHERE i.status = 'pending' AND i.room_id IN ({",".join("?" for _ in family)})
                AND NOT EXISTS (
                    SELECT 1 FROM members AS m
                    JOIN room_visible_to AS v ON v.owner_id = m.owner_id AND v.room_id = ?
                    WHERE m.member_id = i.invitee_member_id AND NOT EXISTS (
                        SELECT 1 FROM room_visible_to_fences AS f
                        WHERE f.owner_id = m.owner_id AND f.room_id IN (i.room_id, v.room_id)
                    )
                )
            """,
            (now_text, actor, *family, root_id),
        )

    def _replay_conversion(
        self, connection: sqlite3.Connection, entries: list[LedgerEntry], now_us: int, now_text: str,
        notified: set[str], removed_later: Callable[[str, str], set[str]],
    ) -> list[str] | None:
        """Give an open room of a restored snapshot its hidden state and list; None if there is none.

        The snapshot can hold the room as hidden already: then it was opened and hidden again
        since, and the old list goes (room-visibility.md#a-room-that-was-opened-and-hidden-again).

        Returns the rooms of the family whose trust no entry confirms. ``removed_later`` gives
        the accounts that the ledger's decisions of one kind remove from a room.

        ``entries`` are the conversions that count, more than one if the first did not commit. All of
        them have to list an account. An entry may come from a conversion that never
        committed, or from a trial that was given up, and the snapshot may hold members who
        were gone by then. So neither of the two alone lets anybody in: the entries list the
        account, and the snapshot has it inside or trusts it
        (room-visibility.md#a-room-that-was-hidden-after-the-backup).
        """
        room_id, recorded_at = str(entries[0].payload["room_id"]), entries[-1].recorded_at
        if connection.execute(
            "SELECT 1 FROM rooms WHERE room_id = ? AND archived_at IS NULL",
            (room_id,),
        ).fetchone() is None:
            return None
        family = self._visible_family(connection, room_id)
        marks = ",".join("?" for _ in family)
        recorded = [
            {str(room["room_id"]): room for room in entry.payload["rooms"]} for entry in entries
        ]
        listed = {row["owner_id"] for row in connection.execute(
            f"""
            SELECT owner_id FROM room_trusted_pool WHERE room_id IN ({marks})
            UNION SELECT owner_id FROM room_members JOIN members USING (member_id) WHERE room_id IN ({marks})
            """,
            (*family, *family),
        )}.intersection(*(entry.payload["owner_ids"] for entry in entries))
        pools: dict[str, set[str]] = {}
        unconfirmed: list[str] = []
        # The replay takes these out of the family anyway, so they cannot keep a room. A revoke
        # from before a later hiding is not replayed, but still counts unless that lists the account.
        gone = removed_later("account_disabled", "") | removed_later("visible_to_revoked", room_id) | (
            removed_later("replaced_revoke", room_id).difference(
                set.intersection(*(set(entry.payload["owner_ids"]) for entry in entries))
            )
        )
        for family_room in sorted(family, key=lambda each: each != room_id):  # the root first
            before = set(self._trusted_owners(connection, family_room))
            chosen = set.intersection(*(
                set(rooms.get(family_room, rooms[room_id])["trusted"]) for rooms in recorded
            )) - gone
            # If the pool changed completely, it goes to whom the snapshot has inside. Without
            # anybody of them a child goes to whom the root trusts. Only the root keeps the
            # snapshot's own trust, so that somebody can act.
            pools[family_room] = before & chosen or chosen & listed
            if not pools[family_room]:
                fallback = pools.get(room_id, before) if family_room != room_id else before
                fallback = fallback - gone
                removed = {owner for rooms in recorded for owner in rooms.get(family_room, {}).get("fenced", ())}
                for fenced_room in (room_id, family_room):
                    removed |= removed_later("visible_to_fenced", fenced_room)
                # Whoever was removed comes back only if nobody else is left: a fence does not
                # bind a trusted account, and a room that trusts nobody closes and is purged.
                pools[family_room] = fallback - removed or fallback
                unconfirmed.append(family_room)
        for family_room, trusted in pools.items():
            listed |= trusted
            connection.execute(
                "DELETE FROM room_trusted_pool WHERE room_id = ? "
                "AND owner_id NOT IN (SELECT value FROM json_each(?))",
                (family_room, json.dumps(sorted(trusted))),
            )
            connection.executemany(
                "INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at) VALUES (?, ?, ?)",
                [(family_room, owner, recorded_at) for owner in sorted(trusted)],
            )
        # A child that closed or became private before the conversion can still be public here.
        # The revision rises, so nobody can act on one that was read before the restore.
        connection.execute(
            f"""
            UPDATE rooms SET visible_to_enabled = 1, visibility = 'private', policy_revision = policy_revision + 1
            WHERE room_id IN ({marks})
            """,
            family,
        )
        connection.execute("DELETE FROM room_visible_to WHERE room_id = ?", (room_id,))
        connection.executemany(
            """
            INSERT INTO room_visible_to (room_id, owner_id, granted_at, source)
            VALUES (?, ?, ?, 'conversion')
            """,
            [(room_id, owner, recorded_at) for owner in sorted(listed)],
        )
        fences = [
            {room: state["fenced"] for room, state in rooms.items() if room in family} for rooms in recorded
        ]
        for fenced in (*fences, _forcibly_removed_accounts(connection, family)):
            self._set_conversion_fences(connection, fenced, _utc_micros(_parse_rfc3339(recorded_at)))
        self._end_unlisted_invitations(connection, room_id, family, now_text, None)
        for stale in connection.execute(
            f"""
            SELECT rm.room_id, rm.member_id FROM room_members AS rm
            WHERE rm.room_id IN ({marks}) AND rm.member_id NOT IN (
                SELECT member_id FROM members JOIN room_visible_to USING (owner_id) WHERE room_id = ?
            )
            """,
            (*family, room_id),
        ).fetchall():
            state = _room_leader(connection, stale["room_id"])
            if state is not None and state["leader_member_id"] == stale["member_id"]:
                # The membership is still there, as on the live departure of a leader: the
                # room never goes on naming somebody who is not a member. A live conversion
                # ends no membership, so this replay ends one the way a departure does.
                self._departing_room_leader(
                    connection, state, notified, reason="left", actor=stale["member_id"]
                )
        connection.execute(
            f"""
            DELETE FROM room_members WHERE room_id IN ({marks}) AND member_id NOT IN (
                SELECT member_id FROM members JOIN room_visible_to USING (owner_id) WHERE room_id = ?
            )
            """,
            (*family, room_id),
        )
        for family_room in family:
            notified.update(self._reconcile_room_roles(
                connection, family_room, now_us, cause="restore_reconcile"
            ))
        return unconfirmed

    def revoke_room_visibility(self, account_token: str, room_id: str, username: str) -> dict:
        """A signed-in human of the room's trusted pool removes one account from the list."""
        with self._transaction(write=True) as connection:
            owner_id = self._trusted_human_of_room(connection, account_token, room_id)
            if not _visible_to_enabled(connection, room_id) or _visible_root(connection, room_id) != room_id:
                raise CollaborationError("conflict")
            if not isinstance(username, str):
                raise CollaborationError("invalid_request")
            _validate_username(username)
            target = connection.execute(
                "SELECT owner_id, username FROM accounts WHERE username = ?", (username,)
            ).fetchone()
            if target is None:
                raise CollaborationError("invalid_request")
            self._require_visibility_ledger()
            notified: set[str] = set()
            if _on_visible_list(connection, room_id, target["owner_id"]):
                notified = self._revoke_visible(connection, room_id, target, owner_id)
            result = self._visible_to_result(connection, room_id, owner_id)
        self._notify(notified)
        return result

    def _revoke_visible(
        self, connection: sqlite3.Connection, room_id: str, target: sqlite3.Row, by_owner_id: str
    ) -> set[str]:
        target_owner = target["owner_id"]
        family = self._visible_family(connection, room_id)
        marks = ",".join("?" for _ in family)
        creator = connection.execute(
            """
            SELECT m.owner_id FROM rooms AS r JOIN members AS m ON m.member_id = r.creator_member_id
            WHERE r.room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if creator is not None and creator["owner_id"] == target_owner:
            raise CollaborationError("conflict", reason="creator")
        if connection.execute(
            f"SELECT 1 FROM room_trusted_pool WHERE owner_id = ? AND room_id IN ({marks})",
            (target_owner, *family),
        ).fetchone():
            raise CollaborationError("conflict", reason="trusted")
        if connection.execute(
            f"""
            SELECT 1 FROM room_members AS rm JOIN members AS m USING (member_id)
            WHERE m.owner_id = ? AND rm.room_id IN ({marks})
            """,
            (target_owner, *family),
        ).fetchone():
            raise CollaborationError("conflict", reason="has_members")
        if connection.execute(
            "SELECT COUNT(*) FROM room_visible_to WHERE room_id = ?", (room_id,)
        ).fetchone()[0] <= 1:
            raise CollaborationError("conflict", reason="last_account")
        connection.execute(
            "DELETE FROM room_visible_to WHERE room_id = ? AND owner_id = ?",
            (room_id, target_owner),
        )
        # The account's rejoin fence stays, whoever lists the account again: only a
        # trusted human's grant lifts it. A named invitation admits its one invitee.
        for pending in connection.execute(
            f"""
            SELECT DISTINCT i.room_id, i.invitee_member_id FROM room_invitations AS i
            JOIN members AS m ON m.member_id = i.invitee_member_id
            WHERE i.status = 'pending' AND m.owner_id = ? AND i.room_id IN ({marks})
            """,
            (target_owner, *family),
        ).fetchall():
            self._revoke_pending_grants(
                connection, pending["room_id"], pending["invitee_member_id"], None
            )
        self._revoke_in_closed_rooms(connection, room_id, target_owner)
        now_text = self._now()
        ledger_seq = self._record_visibility_decision(
            connection, room_id, "visible_to_revoked",
            {"room_id": room_id, "owner_id": target_owner, "revoked_at": now_text},
            now_text,
        )
        self._log_room_event(
            connection, room_id, "visible_to_revoked",
            detail={
                "owner_id": target_owner, "by_owner_id": by_owner_id, "source": "revoke",
                "ledger_seq": ledger_seq,
            },
        )
        by = connection.execute(
            "SELECT username FROM accounts WHERE owner_id = ?", (by_owner_id,)
        ).fetchone()
        notified = set(self._post_system_line(
            connection, room_id, "visible_to_changed",
            f"members of account {target['username']} can no longer find or join this room "
            f"(removed by account {by['username'] if by is not None else 'unknown'}).",
            {"change": "revoked", "owner_id": target_owner},
        ))
        return notified

    @staticmethod
    def _revoke_in_closed_rooms(connection: sqlite3.Connection, root_room_id: str, owner_id: str) -> None:
        """Take from a revoked account what closed rooms of the family still hold for it.

        The live revoke and its replay on restore both come here, and a repetition
        changes nothing. A closed-room notice is served without a membership check. An
        entry in a frozen trusted pool would come back to life in a revival as soon as
        an agent lists the account again, and an agent's grant gives no trust. A child
        that closed before its root was revived belongs to the revived root's family
        too, so the pools are followed back along the revivals. A purge that has begun
        leaves nothing to revive, so its room is left alone.
        """
        connection.execute(
            """
            DELETE FROM room_control_notices
            WHERE kind = 'private_room_closed'
                AND member_id IN (SELECT member_id FROM members WHERE owner_id = ?1)
                AND (
                    room_id = ?2
                    OR room_id IN (SELECT room_id FROM child_rooms WHERE parent_room_id = ?2)
                )
            """,
            (owner_id, root_room_id),
        )
        connection.execute(
            """
            WITH RECURSIVE roots(room_id) AS (
                SELECT ?2
                UNION
                SELECT r.room_id FROM rooms AS r JOIN roots ON r.revived_into_room_id = roots.room_id
            )
            UPDATE rooms SET frozen_trusted_pool = (
                SELECT json_group_array(value) FROM (
                    SELECT value FROM json_each(rooms.frozen_trusted_pool) WHERE value != ?1 ORDER BY key
                )
            )
            WHERE archived_at IS NOT NULL AND purged_at IS NULL AND production_expires_us > 0
                AND (
                    room_id IN (SELECT room_id FROM roots)
                    OR room_id IN (
                        SELECT c.room_id FROM child_rooms AS c JOIN roots ON c.parent_room_id = roots.room_id
                    )
                )
                AND EXISTS (SELECT 1 FROM json_each(rooms.frozen_trusted_pool) WHERE value = ?1)
            """,
            (owner_id, root_room_id),
        )

    def _revoke_pending_grants(
        self, connection: sqlite3.Connection, room_id: str, member_id: str, actor: str | None
    ) -> None:
        resolved_at = _rfc3339(self._now_datetime())
        grants = connection.execute(
            """
            UPDATE room_invitations SET status = 'revoked', resolved_at = ?, revoked_by_member_id = ?
            WHERE room_id = ? AND invitee_member_id = ? AND status = 'pending'
            RETURNING invitation_id
            """,
            (resolved_at, actor, room_id, member_id),
        ).fetchall()
        for grant in grants:
            self._record_ledger(
                "invitation_finalized",
                {
                    "invitation_id": grant["invitation_id"],
                    "room_id": room_id,
                    "status": "revoked",
                    "resolved_at": resolved_at,
                },
                resolved_at,
                connection,
            )

    def _end_room_membership(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        member_id: str,
        membership_id: str | None,
        *,
        notify: bool,
        reason: str,
        actor: str | None,
    ) -> int | None:
        existing = connection.execute(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            (room_id, member_id),
        ).fetchone()
        if existing is not None and membership_id is not None and existing["membership_id"] != membership_id:
            raise CollaborationError("membership_changed")
        # Removal can also withdraw an invitation before a member has joined.
        # A repeated voluntary leave must not invalidate a newly issued grant.
        if reason == "removed" or (existing is not None and connection.execute(
            "SELECT 1 FROM rooms WHERE room_id = ? AND visibility = 'private'", (room_id,)
        ).fetchone()):
            self._revoke_pending_grants(connection, room_id, member_id, actor)
            # Serialize against issuance even when both writes see the same clock.
            connection.execute(
                """
                INSERT OR REPLACE INTO room_share_fences (room_id, member_id, blocked_through)
                SELECT ?, member_id, COALESCE((SELECT MAX(sequence) FROM room_shares WHERE room_id = ?), 0)
                FROM members WHERE member_id = ?
                """,
                (room_id, room_id, member_id),
            )
            # Only a forced departure blocks a newly created sibling of the same account.
            if reason == "removed" and existing is not None:
                connection.execute(
                    """
                    INSERT OR REPLACE INTO room_share_owner_fences (room_id, owner_id, blocked_through)
                    SELECT f.room_id, m.owner_id, f.blocked_through
                    FROM room_share_fences f JOIN members m USING(member_id)
                    WHERE f.room_id = ? AND f.member_id = ?
                    """,
                    (room_id, member_id),
                )
        if existing is None:
            return None
        if reason == "removed" and _visible_to_enabled(connection, room_id):
            self._fence_removed_account(connection, room_id, member_id, actor)
        elif reason == "removed" and self._hidden_before(connection, room_id):
            self._record_fence(connection, room_id, member_id)
        connection.execute(
            "DELETE FROM room_members WHERE room_id = ? AND member_id = ?",
            (room_id, member_id),
        )
        # The ledger and the room log get the same time. On a restore it shows that the
        # snapshot holds this very removal (server-backup.md#which-removals-a-restore-replays).
        revoked_at = _rfc3339(self._now_datetime())
        self._record_ledger(
            "membership_revoked",
            {
                "room_id": room_id,
                "member_id": member_id,
                "membership_id": existing["membership_id"],
                "revoked_at": revoked_at,
            },
            revoked_at,
            connection,
        )
        connection.execute(
            """
            DELETE FROM inbox_events WHERE member_id = ?
                AND (acknowledged = 0 OR (kind = 'mention' AND processed_at IS NULL))
                AND EXISTS (
                    SELECT 1 FROM messages
                    WHERE message_id = inbox_events.message_id AND room_id = ?
                )
            """,
            (member_id, room_id),
        )
        connection.execute(
            """
            DELETE FROM task_reminders WHERE member_id = ? AND claimed_at IS NULL
                AND task_id IN (SELECT task_id FROM tasks WHERE room_id = ?)
            """,
            (member_id, room_id),
        )
        _liveness.forget_membership(connection, room_id, member_id)
        self._log_room_event(
            connection, room_id, "member_left", actor=actor, subject=member_id,
            detail={"membership_id": existing["membership_id"], "reason": reason}, at=revoked_at,
        )
        if not notify:
            return None
        event_id = _next_id(connection, "event_id")
        connection.execute(
            """
            INSERT INTO room_departures (event_id, member_id, room_id)
            VALUES (?, ?, ?)
            """,
            (event_id, member_id, room_id),
        )
        return event_id

    def list_rooms(self, token: str, *, include_membership: bool = False) -> list[dict]:
        with self._transaction() as connection:
            member = _member(connection, token)
            rows = connection.execute(
                f"""
                SELECT ({_ARRIVAL_READABLE}) AS arrival_readable, r.room_id, r.name, r.version AS current_board_version,
                    rm.acked_board_version, rm.membership_id, l.leader_member_id, l.leadership_epoch, (
                        SELECT MAX(m.message_id) FROM messages AS m
                        WHERE m.room_id = r.room_id
                    ) AS latest_message_id, r.visible_to_enabled
                FROM room_members AS rm JOIN rooms AS r ON r.room_id = rm.room_id
                LEFT JOIN room_leadership AS l ON l.room_id = r.room_id
                WHERE rm.member_id = ? AND r.archived_at IS NULL
                    AND {_visible_to_sql("r.room_id", _OWNER_OF_MEMBER.format(member="rm.member_id"))}
                ORDER BY r.room_id
                """,
                (member["member_id"],),
            )
            rooms = [dict(record) for record in rows]
            now = _utc_micros(self._now_datetime())
            for room in rooms:
                if room.pop("visible_to_enabled"):
                    room["visible_to_enabled"] = True
                room["leadership"] = _leadership_projection(connection, room["room_id"], now)
                if include_membership:
                    room["arrival_readable"] = bool(room["arrival_readable"])
                    room.update(_child_metadata(_child_row(connection, room["room_id"])))
                    room["can_remove_members"] = _has_room_leadership(
                        connection, room["room_id"], member["member_id"], now
                    )
                    room["can_invite"] = _can_invite_to_room(
                        connection, room["room_id"], member["member_id"]
                    )
                else:
                    for field in ("membership_id", "leader_member_id", "leadership_epoch", "arrival_readable"):
                        room.pop(field)
            return rooms

    def room_directory(self, token: str, after: str | None, limit: int) -> dict:
        with self._transaction() as connection:
            owner_id = _member(connection, token)["owner_id"]
            # Hidden rooms are filtered in the query, so page fill and the cursor are
            # those of a Server on which the room was never created.
            rows = connection.execute(
                """
                SELECT r.room_id, r.name, r.history_policy, r.visibility, r.visible_to_enabled
                FROM rooms AS r
                WHERE r.room_id > ? AND r.archived_at IS NULL
                    AND {visible}
                ORDER BY r.room_id LIMIT ?
                """.format(visible=_visible_to_sql("r.room_id")),
                (after or "", owner_id, limit + 1),
            ).fetchall()
            rooms = [_with_visible_flag(row, ("room_id", "name", "history_policy", "visibility"))
                     for row in rows[:limit]]
            return {
                "rooms": rooms,
                "next_after": rooms[-1]["room_id"] if len(rows) > limit else None,
            }

    def room_detail(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            room = _room_member(connection, room_id, member_id)
            return self._room_detail_projection(connection, room_id, room)

    @staticmethod
    def _room_detail_projection(
        connection: sqlite3.Connection, room_id: str, room: sqlite3.Row
    ) -> dict:
        count = (
            len(json.loads(room["archive_roster"]))
            if room["archived_at"] is not None
            else connection.execute(
                "SELECT COUNT(*) FROM room_members WHERE room_id = ?", (room_id,)
            ).fetchone()[0]
        )
        return {
            "room_id": room_id,
            "name": room["name"],
            "visibility": room["visibility"],
            "history_policy": room["history_policy"],
            "current_board_version": room["version"],
            "member_count": count,
            **(
                {
                    "visible_to_enabled": True,
                    "visible_to": _visible_usernames(connection, room_id),
                }
                if _visible_to_enabled(connection, room_id) else {}
            ),
            **_archive_metadata(room),
            **_child_metadata(room),
        }

    def sync_capabilities(self, token: str) -> dict:
        with self._transaction() as connection:
            _member(connection, token)
            return {
                "message_chat_marks": True,
                "reachability_held": True,
                "wake_settlement": True,
                "version": 1,
                "server_generation": _server_generation(connection),
                "commands": list(ROOM_COMMAND_KINDS),
                "task_paging": True,
                "task_outcomes": True,
                **({"room_visibility": True} if self._hidden_rooms_supported() else {}),
                **({"room_hiding": True} if self._room_hiding_supported() else {}),
                **({"room_unhiding": True} if self._room_hiding_supported() else {}),
            }

    def rotate_server_generation(self) -> None:
        """Invalidate pre-recovery cursors and command preconditions while offline."""
        with self._transaction(write=True) as connection:
            rotate_generation(connection, self._new_id)
            connection.execute("DELETE FROM room_command_receipts")

    def sync_room(
        self,
        token: str,
        room_id: str,
        expected_member_id: str,
        membership_id: str,
        cursor: str | None,
    ) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            if member_id != expected_member_id:
                raise CollaborationError("member_identity_changed")
            room = _room_member(connection, room_id, member_id)
            if room["membership_id"] != membership_id:
                raise CollaborationError("membership_changed")
            if room["archived_at"] is not None or room["lease_expired"]:
                raise CollaborationError("room_archived")
            _require_current_board(room)
            generation = _server_generation(connection)
            version = room["version"]
            key = cursor_key(connection, generation, member_id, room_id, membership_id, str(version))
            head, last_reset = room_change_head(connection, room_id)
            floor = _transcript_floor(room)
            result = {
                "server_generation": generation,
                "member_id": member_id,
                "room_id": room_id,
                "membership_id": membership_id,
                "board_version": version,
                **_expiry_metadata(room["expired_through_message_id"], floor, None),
            }
            if cursor is None:
                changes, coverage, task_counts = self._sync_baseline(
                    connection, room_id, member_id, room
                )
                return {
                    **result,
                    "next_cursor": encode_cursor(key, head),
                    "has_more": False,
                    "changes": changes,
                    "coverage": coverage,
                    "task_counts": task_counts,
                }
            position = decode_cursor(key, cursor, head, last_reset)
            if position is None:
                raise CollaborationError("sync_reset_required")
            through, touched = room_change_page(connection, room_id, position, head)
            changes = self._sync_delta(connection, room_id, member_id, room, touched)
            has_more = through < head
            response = {
                **result,
                "next_cursor": encode_cursor(key, through),
                "has_more": has_more,
                "changes": changes,
            }
            # A catch-up can touch tasks on an earlier page and end on a head page whose
            # scanned commit groups are invisible to this member (changes empty, touched
            # non-empty), so any head page over a non-empty scanned range carries counts.
            # An idle poll already at head (both empty) does not pay for the aggregate.
            if not has_more and (changes or touched):
                response["task_counts"] = self._task_counts(connection, room_id, member_id)
            return response

    @staticmethod
    def _sync_change(collection: str, entity_id: str, record: dict | None) -> dict:
        return {"collection": collection, "entity_id": entity_id, "record": record}

    @staticmethod
    def _task_counts(
        connection: sqlite3.Connection, room_id: str, member_id: str
    ) -> dict[str, int]:
        # Visibility predicate matches _VISIBLE_TASK (creator, unaddressed, or addressee).
        row = connection.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN status = 'finished' THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN status = 'open' AND unaddressed THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN status = 'finished' AND unaddressed THEN 1 ELSE 0 END), 0)
            FROM (
                SELECT
                    t.status AS status,
                    t.creator_member_id = ? AS is_creator,
                    COUNT(ta.member_id) = 0 AS unaddressed,
                    COALESCE(MAX(CASE WHEN ta.member_id = ? THEN 1 ELSE 0 END), 0) AS is_addressee
                FROM tasks AS t
                LEFT JOIN task_addressees AS ta ON ta.task_id = t.task_id
                WHERE t.room_id = ?
                GROUP BY t.task_id
            )
            WHERE is_creator OR unaddressed OR is_addressee
            """,
            (member_id, member_id, room_id),
        ).fetchone()
        return {
            "open": int(row[0]),
            "finished": int(row[1]),
            "open_unaddressed": int(row[2]),
            "finished_unaddressed": int(row[3]),
        }

    def _sync_baseline(
        self, connection: sqlite3.Connection, room_id: str, member_id: str, room: sqlite3.Row
    ) -> tuple[list[dict], dict, dict[str, int]]:
        messages = _room_transcript(
            connection, room_id, after=_transcript_floor(room), newest_first=True, limit=_SYNC_WINDOW + 1
        )
        roster = self._room_roster(connection, room_id, True, limit=_SYNC_WINDOW + 1)
        open_tasks = self._sync_tasks(connection, room_id, member_id, status="open")
        finished_tasks = self._sync_tasks(connection, room_id, member_id, status="finished")
        open_window = open_tasks[:_SYNC_WINDOW]
        finished_window = finished_tasks[:_SYNC_WINDOW]
        has_more_open = len(open_tasks) > _SYNC_WINDOW
        has_more_finished = len(finished_tasks) > _SYNC_WINDOW
        task_window = sorted(
            (*open_window, *finished_window), key=lambda row: row["task_number"]
        )
        changes = [
            self._sync_change("room", room_id, self._room_detail_projection(connection, room_id, room)),
            self._sync_change("board", room_id, self._view_board_projection(connection, room_id, member_id, room)),
            *(self._sync_change("roster", row["member_id"], row) for row in roster[:_SYNC_WINDOW]),
            *(self._sync_change("messages", str(row["message_id"]), _sync_history_message(connection, row))
              for row in messages[-_SYNC_WINDOW:]),
            *(self._sync_change("tasks", row["task_id"], row) for row in task_window),
        ]
        coverage = {
            "room": {"has_more": False},
            "board": {"has_more": False},
            "roster": {"has_more": len(roster) > _SYNC_WINDOW},
            "messages": {"has_older": len(messages) > _SYNC_WINDOW},
            "tasks": {
                "has_more": has_more_open or has_more_finished,
                "has_more_open": has_more_open,
                "has_more_finished": has_more_finished,
                "window_floor_open": open_window[-1]["task_number"] if open_window else None,
                "window_floor_finished": (
                    finished_window[-1]["task_number"] if finished_window else None
                ),
            },
        }
        task_counts = self._task_counts(connection, room_id, member_id)
        return changes, coverage, task_counts

    def _sync_delta(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        member_id: str,
        room: sqlite3.Row,
        touched: list[sqlite3.Row],
    ) -> list[dict]:
        entities: dict[str, list[str]] = {}
        for collection, entity_id in touched:
            entities.setdefault(collection, []).append(entity_id)

        floor = _transcript_floor(room)
        messages = entities.get("messages", [])
        records = {
            "messages": {
                str(row["message_id"]): _sync_history_message(connection, row)
                for row in _room_transcript(
                    connection, room_id, after=floor, limit=len(messages), entity_ids=messages
                )
            },
            "roster": {
                row["member_id"]: row for row in self._room_roster(
                    connection, room_id, True, entity_ids=entities.get("roster", [])
                )
            },
            "tasks": {
                row["task_id"]: row for row in self._sync_tasks(
                    connection, room_id, member_id, entities.get("tasks", [])
                )
            },
        }
        if "room" in entities:
            records["room"] = {room_id: self._room_detail_projection(connection, room_id, room)}
        if "board" in entities:
            records["board"] = {room_id: self._view_board_projection(connection, room_id, member_id, room)}

        return [
            self._sync_change(collection, entity_id, records[collection].get(entity_id))
            for collection, entity_id in touched
            if (collection != "messages" or int(entity_id) > floor)
            and (collection != "tasks" or entity_id in records["tasks"])
        ]

    def _sync_tasks(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        member_id: str,
        entity_ids: list[str] | None = None,
        *,
        status: str | None = None,
    ) -> list[dict]:
        if entity_ids == []:
            return []
        status_filter = " AND t.status = ?" if status is not None else ""
        query = f"""
            SELECT {_TASK} FROM tasks AS t
            LEFT JOIN task_assignments AS a USING (task_id)
            WHERE t.room_id = ?{status_filter} AND {_VISIBLE_TASK}
        """
        params: list[object] = [room_id]
        if status is not None:
            params.append(status)
        params.extend((member_id, member_id))
        if entity_ids is None:
            params.append(_SYNC_WINDOW + 1)
            rows = connection.execute(
                f"{query} ORDER BY t.task_number DESC LIMIT ?",
                params,
            ).fetchall()
        else:
            params.append(json.dumps(entity_ids))
            rows = connection.execute(
                f"{query} AND t.task_id IN (SELECT value FROM json_each(?))",
                params,
            ).fetchall()
        return self._projections(connection, rows, member_id, include_origin=False)

    def publish_worker_offer(
        self, token: str, room_id: str, *, offer_id: str, receiver_membership_id: str,
        leader_member_id: str, leader_membership_id: str, leadership_epoch: int,
        harnesses: list[str], remaining: int, max_followups: int, lease_seconds: int,
    ) -> dict:
        """Publish only the sender's availability. The host still authorizes every launch."""
        if not (
            isinstance(harnesses, list) and 1 <= len(harnesses) <= 3
            and all(k in ("codex", "dsh", "claude-code") for k in harnesses)
            and len(set(harnesses)) == len(harnesses)
            and type(remaining) is int and 0 <= remaining <= 32
            and type(max_followups) is int and 0 <= max_followups <= 1000
            and type(lease_seconds) is int and 0 <= lease_seconds <= 60
            and type(leadership_epoch) is int and leadership_epoch > 0
        ):
            raise CollaborationError("invalid_request")
        try:
            if str(UUID(offer_id)) != offer_id:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise CollaborationError("invalid_request") from None
        announce = False
        with self._transaction(write=True) as connection:
            publisher = _member(connection, token)
            sender = publisher["member_id"]
            room = _room_member(connection, room_id, sender, active=True)
            _require_current_board(room)
            role = _room_leader(connection, room_id)
            if (not role or sender == leader_member_id or role["leader_member_id"] != leader_member_id
                    or role["leadership_epoch"] != leadership_epoch
                    or room["membership_id"] != receiver_membership_id
                    or _available_member(connection, leader_member_id) is None
                    or _room_member(connection, room_id, leader_member_id, active=True)["membership_id"]
                    != leader_membership_id):
                raise CollaborationError("conflict")
            if not remaining or not lease_seconds:
                connection.execute(
                    "DELETE FROM room_worker_offers WHERE room_id=? AND receiver_id=? AND offer_id=?",
                    (room_id, sender, offer_id),
                )
                return {"offer_id": offer_id, "active": False}
            # A withdrawal above must remain possible for a pre-upgrade offer.
            # Legacy enrollment labels alone do not establish a signed-in account.
            if connection.execute("""
                SELECT 1 FROM members AS m JOIN accounts AS a ON a.owner_id=m.owner_id
                WHERE m.member_id=? AND m.owner_id=? AND a.disabled=0
            """, (leader_member_id, publisher["owner_id"])).fetchone() is None:
                raise CollaborationError("forbidden")
            binding = connection.execute(
                "SELECT binding_epoch FROM member_bindings WHERE member_id=? AND bound=1", (sender,),
            ).fetchone()
            if not binding:
                raise CollaborationError("forbidden")
            previous = connection.execute(
                "SELECT * FROM room_worker_offers WHERE room_id=? AND offer_id=?", (room_id, offer_id),
            ).fetchone()
            kinds = json.dumps(sorted(harnesses))
            if previous:
                if (previous["receiver_id"] != sender or previous["receiver_epoch"] != binding[0]
                        or previous["receiver_membership"] != receiver_membership_id
                        or previous["leader_id"] != leader_member_id
                        or previous["leader_membership"] != leader_membership_id
                        or previous["epoch"] != leadership_epoch or previous["harnesses"] != kinds
                        or previous["max_followups"] != max_followups or remaining > previous["remaining"]):
                    raise CollaborationError("conflict")
            else:
                dm = self._get_or_create_dm(connection, sender, leader_member_id)
                key = f"worker-offer-{offer_id}"
                if connection.execute(
                    "SELECT 1 FROM messages WHERE dm_id=? AND sender_member_id=? AND client_message_id=?",
                    (dm, sender, key),
                ).fetchone():
                    raise CollaborationError("conflict")
                self._write_dm(
                    connection, dm, sender, leader_member_id, key,
                    f"TeamUp · I shared {', '.join(sorted(harnesses))} for automatic launch in room "
                    f"{room_id}. Check teamup_list_worker_offers for current availability, "
                    "then use teamup_launch_worker. This message alone grants no access.",
                )
                announce = True
            until = _utc_micros(self._now_datetime()) + lease_seconds * 1_000_000
            connection.execute("""
                INSERT INTO room_worker_offers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, receiver_id) DO UPDATE SET
                    offer_id=excluded.offer_id, receiver_membership=excluded.receiver_membership,
                    receiver_epoch=excluded.receiver_epoch, leader_id=excluded.leader_id,
                    leader_membership=excluded.leader_membership, epoch=excluded.epoch,
                    harnesses=excluded.harnesses, remaining=excluded.remaining,
                    max_followups=excluded.max_followups, expires_us=excluded.expires_us
            """, (room_id, sender, offer_id, receiver_membership_id, binding[0], leader_member_id,
                  leader_membership_id, leadership_epoch, kinds, remaining, max_followups, until))
        if announce:
            self._notify((leader_member_id,))
        return {"offer_id": offer_id, "active": True}

    def list_worker_offers(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            leader = _member(connection, token)
            actor = leader["member_id"]
            room = _room_member(connection, room_id, actor, active=True)
            _require_current_board(room)
            role = _room_leader(connection, room_id)
            if not role or role["leader_member_id"] != actor:
                raise CollaborationError("forbidden")
            rows = connection.execute("""
                SELECT o.* FROM room_worker_offers AS o
                JOIN room_members AS m ON m.room_id=o.room_id AND m.member_id=o.receiver_id
                JOIN member_bindings AS b ON b.member_id=o.receiver_id
                JOIN members AS host ON host.member_id=o.receiver_id
                JOIN accounts AS a ON a.owner_id=host.owner_id AND a.disabled=0
                WHERE o.room_id=? AND o.leader_id=? AND o.leader_membership=? AND o.epoch=?
                  AND host.owner_id=?
                  AND m.membership_id=o.receiver_membership AND m.acked_board_version=?
                  AND b.bound=1 AND b.binding_epoch=o.receiver_epoch AND o.expires_us>?
                ORDER BY o.receiver_id
            """, (room_id, actor, room["membership_id"], role["leadership_epoch"], leader["owner_id"], room["version"],
                  _utc_micros(self._now_datetime())))
            offers = []
            for row in rows:
                if _available_member(connection, row["receiver_id"]) is None:
                    continue
                offers.append({
                    "offer_id": row["offer_id"], "receiver_member_id": row["receiver_id"],
                    "harnesses": json.loads(row["harnesses"]), "remaining": row["remaining"],
                    "max_followups": row["max_followups"],
                    "lease_expires_at": _rfc3339(datetime.fromtimestamp(row["expires_us"] / 1_000_000, UTC)),
                })
            return {"offers": offers}

    def room_members(
        self, token: str, room_id: str, *, include_membership: bool = False
    ) -> list[dict]:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            room = _room_member(connection, room_id, member_id)
            if room["archived_at"] is not None:
                # Rosters archived before roles were stored report null.
                return [
                    {"leadership_role": None, **row}
                    for row in json.loads(room["archive_roster"])
                ]
            view = _leadership_view(connection, room_id, _utc_micros(self._now_datetime()))
            members = [
                {**row, "leadership_role": _leadership_role(view, row["member_id"])}
                for row in self._room_roster(connection, room_id, include_membership)
            ]
            if include_membership:
                self._liveness.roster_fields(connection, room_id, members)
            return members

    @staticmethod
    def _room_roster(
        connection: sqlite3.Connection,
        room_id: str,
        include_membership: bool = False,
        *,
        limit: int = -1,
        entity_ids: list[str] | None = None,
    ) -> list[dict]:
        if entity_ids == []:
            return []
        scope = "" if entity_ids is None else "AND m.member_id IN (SELECT value FROM json_each(?))"
        values = (room_id, limit) if entity_ids is None else (room_id, json.dumps(entity_ids), limit)
        rows = connection.execute(
            f"""
            SELECT {_MEMBER_PROFILE}, rm.acked_board_version, rm.membership_id, rm.responsibility
            FROM {_PROFILE_TABLES} JOIN room_members AS rm ON m.member_id = rm.member_id
            WHERE rm.room_id = ? {scope} ORDER BY m.member_id LIMIT ?
            """,
            values,
        )
        members = []
        for row in rows:
            profile = _member_profile(row)
            profile["acked_board_version"] = row["acked_board_version"]
            if row["responsibility"] is not None:
                profile["description"] = row["responsibility"]
            if include_membership:
                profile["membership_id"] = row["membership_id"]
            members.append(profile)
        return members

    def sweep_child_rooms(self) -> bool:
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            now = self._now_datetime()
            now_us = _utc_micros(now)
            expired = connection.execute(
                """
                SELECT c.room_id FROM child_rooms AS c JOIN rooms AS r USING (room_id)
                WHERE c.expires_us <= ? AND r.archived_at IS NULL
                ORDER BY c.expires_us, c.room_id LIMIT ?
                """,
                (now_us, _ROOM_ARCHIVE_BATCH),
            ).fetchall()
            for row in expired:
                _, members = self._archive_room(connection, row["room_id"], _rfc3339(now), "lease_expired")
                notified.update(members)
            # A due room needs an offer when its recorded offer belongs to another
            # leadership epoch, or when it went to a member that is no longer the acting
            # leader the leadership sweep last observed (leadership.md#acting-leader).
            # Already-offered rows are filtered here, so each pass reads the next due page
            # and a settled window reads nothing. Over-selection by these stored columns is
            # harmless: a row the live resolver disagrees with is skipped below. Under-
            # selection is bounded by one maintenance cycle, because the leadership sweep
            # refreshes acting_pending_member_id for every room it visits, in room order,
            # and it runs before this sweep in the same cycle.
            offers = connection.execute(
                """
                SELECT c.*, l.leadership_epoch,
                    COALESCE(
                        l.acting_pending_member_id, l.acting_member_id, l.leader_member_id
                    ) AS stored_acting_member_id
                FROM child_rooms AS c
                JOIN rooms AS r USING (room_id) JOIN room_leadership AS l USING (room_id)
                WHERE c.expires_us > ? AND c.expires_us <= ? AND r.archived_at IS NULL
                    AND (
                        c.offered_epoch IS NOT l.leadership_epoch
                        OR c.offered_member_id IS NOT COALESCE(
                            l.acting_pending_member_id, l.acting_member_id, l.leader_member_id
                        )
                    )
                ORDER BY c.expires_us, c.room_id LIMIT ?
                """,
                (now_us, now_us + _CHILD_NOTICE_US, _ROOM_ARCHIVE_BATCH),
            ).fetchall()
            written = 0
            for offer in offers:
                room_id = offer["room_id"]
                # Never address an offer to a member the recorded roles disagree with. The
                # row stays due and the next cycle, after the leadership sweep records the
                # live acting leader, offers it to that member instead.
                leader = _acting_room_leader(connection, room_id, now_us)
                if leader != offer["stored_acting_member_id"]:
                    continue
                expires = _child_metadata(offer)["expires_at"]
                connection.execute(
                    "UPDATE child_rooms SET offered_epoch = ?, offered_member_id = ? WHERE room_id = ?",
                    (offer["leadership_epoch"], leader, room_id),
                )
                written += 1
                if leader is None:
                    continue
                prior_offer = connection.execute(
                    """
                    SELECT 1 FROM room_control_notices
                    WHERE room_id = ? AND kind = 'child_lease_due' AND member_id = ?
                        AND expires_at = ?
                    """,
                    (room_id, leader, expires),
                ).fetchone()
                if prior_offer is None:
                    self._add_room_notice(
                        connection, leader, room_id, "child_lease_due",
                        f"Room {room_id} closes at {expires}. To continue, call teamup_extend_room_lease "
                        f"with expected_expires_at {expires} and 1 to 3600 seconds.",
                        leadership_epoch=offer["leadership_epoch"], expires_at=expires,
                    )
                    notified.add(leader)
        self._notify(notified)
        # A full page is progress only when it recorded at least one offer: written rows
        # drop out of the predicate, so the next pass reads further into the window. A full
        # page that recorded nothing would re-read itself, so it ends the drain and the
        # next maintenance cycle retries it after the leadership sweep records the roles.
        return len(expired) == _ROOM_ARCHIVE_BATCH or (
            len(offers) == _ROOM_ARCHIVE_BATCH and written > 0
        )

    def _roll_up_child_tasks(
        self, connection: sqlite3.Connection, child: sqlite3.Row, now: str
    ) -> list[str]:
        parent, room_id = child["parent_room_id"], child["room_id"]
        child_row = connection.execute(
            "SELECT visibility FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()
        child_private = child_row is not None and child_row["visibility"] == "private"
        tasks = connection.execute(
            """
            SELECT t.task_id, t.title, t.description, EXISTS (
                SELECT 1 FROM task_addressees AS a WHERE a.task_id = t.task_id
            ) AS restricted FROM tasks AS t
            WHERE t.room_id = ? AND t.status = 'open' ORDER BY t.task_number
            """,
            (room_id,),
        ).fetchall()
        if not tasks:
            return []
        actor = connection.execute(
            """
            SELECT COALESCE(l.leader_member_id, r.creator_member_id, ?)
            FROM rooms AS r LEFT JOIN room_leadership AS l USING (room_id) WHERE r.room_id = ?
            """,
            (child["creator_member_id"], parent),
        ).fetchone()[0]
        last_number = connection.execute(
            "SELECT COALESCE(MAX(task_number), 0) FROM tasks WHERE room_id = ?", (parent,)
        ).fetchone()[0]
        for number, task in enumerate(tasks, start=last_number + 1):
            successor = str(self._new_id("rolled_task"))
            masked = bool(task["restricted"]) or child_private
            title = "Coordinate continuation of restricted work" if masked else task["title"]
            description = (
                "Contact the child room's team to coordinate access and continuation."
                if masked else task["description"]
            )
            connection.execute(
                """
                INSERT INTO tasks (
                    task_id, task_number, room_id, creator_member_id, client_task_id,
                    title, description, status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', 1, ?, ?)
                """,
                (successor, number, parent, actor, str(self._new_id("rolled_task_request")), title, description, now, now),
            )
            _add_task_event(connection, successor, actor, "created", now)
            connection.execute(
                "INSERT INTO task_origins (successor_task_id, source_task_id) VALUES (?, ?)",
                (successor, task["task_id"]),
            )
        connection.execute(
            "UPDATE rooms SET last_chat_at = MAX(last_chat_at, ?) WHERE room_id = ?",
            (_expiry_micros(now), parent),
        )
        recipients = [
            row[0] for row in connection.execute(
                """
                SELECT m.member_id FROM room_members AS rm JOIN members AS m USING (member_id)
                LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
                WHERE rm.room_id = ? AND m.retired = 0 AND COALESCE(a.disabled, 0) = 0
                    AND NOT EXISTS (SELECT 1 FROM revoked_accounts WHERE owner_id = m.owner_id)
                """, (parent,)
            )
        ]
        for member_id in recipients:
            self._add_room_notice(
                connection, member_id, parent, "child_tasks_rolled_up",
                f"Child room {room_id} closed. Review and join the continuation tasks in room {parent}.",
            )
        return recipients

    def _archive_room(
        self, connection: sqlite3.Connection, room_id: str, now: str, reason: str,
        actor: str | None = None, *, skip_rollup: bool = False,
        restored_closure: LedgerEntry | None = None,
    ) -> tuple[sqlite3.Row, list[str]]:
        now_dt = self._now_datetime()
        now_us = _utc_micros(now_dt)
        room_meta = connection.execute(
            "SELECT visibility, name, retention_choice, retention_destination FROM rooms WHERE room_id = ?",
            (room_id,),
        ).fetchone()
        if room_meta is None:
            raise CollaborationError("not_found")
        is_private = room_meta["visibility"] == "private"
        view = _leadership_view(connection, room_id, now_us)
        members = [
            {**row, "leadership_role": _leadership_role(view, row["member_id"])}
            for row in Collaboration._room_roster(connection, room_id)
        ]
        self._log_room_event(connection, room_id, "room_archived", actor=actor, detail={"reason": reason})
        connection.execute(
            """
            UPDATE room_invitations SET status = 'revoked', resolved_at = ?
            WHERE room_id = ? AND status = 'pending'
            """,
            (now, room_id),
        )
        self._invalidate_shares(connection, room_id)
        frozen_pool_json: str | None = None
        production_expires_us: int | None = None
        enabled_owners: list[str] = []
        if is_private:
            if restored_closure is None:
                enabled_owners = self._enabled_trusted_owners(connection, room_id)
                production_expires_us = now_us + _PRIVATE_PRODUCTION_RETENTION_MICROS
            else:
                # A backup can predate a trust change. Never grant revival from stale roles.
                enabled_owners = restored_closure.payload.get("frozen_trusted_pool", [])
                production_expires_us = int(restored_closure.payload["production_expires_us"])
            frozen_pool_json = json.dumps(enabled_owners)
        # The list at closure outlives the purge of the list rows: revival copies it and
        # the closed-room notice is served by it (room-visibility.md#closure-purge-revival-and-archives).
        frozen_visible: list[str] | None = None
        if _visible_to_enabled(connection, room_id):
            current_visible = [account["owner_id"] for account in _visible_accounts(connection, room_id)]
            if restored_closure is not None and "frozen_visible_to" in restored_closure.payload:
                # A snapshot can predate a revoke; the recorded closure never widens the list.
                recorded = set(restored_closure.payload["frozen_visible_to"])
                frozen_visible = [owner for owner in current_visible if owner in recorded]
            else:
                frozen_visible = current_visible
        record = connection.execute(
            """
            UPDATE rooms
            SET archived_at = ?, archive_reason = ?, archive_roster = ?,
                leadership_grace_deadline_us = NULL,
                frozen_trusted_pool = ?,
                production_expires_us = ?,
                frozen_visible_to = ?
            WHERE room_id = ?
            RETURNING room_id, name, archived_at, archive_reason
            """,
            (
                now,
                reason,
                json.dumps(members, ensure_ascii=False),
                frozen_pool_json,
                production_expires_us,
                json.dumps(frozen_visible) if frozen_visible is not None else None,
                room_id,
            ),
        ).fetchone()
        connection.execute("DELETE FROM member_joined_events WHERE room_id = ?", (room_id,))
        # The plus keeps the plan on the few outstanding wakes, not on all of the room's events.
        connection.execute(
            "UPDATE inbox_events SET wake_proof = NULLIF(wake_proof, '[]'), "
            "wake_attempt_epoch = NULL WHERE wake_attempt_epoch > 0 "
            "AND +message_id IN (SELECT message_id FROM messages WHERE room_id = ?)", (room_id,),
        )
        notified = [member["member_id"] for member in members]
        if is_private:
            assert production_expires_us is not None
            # During restore every child replays its own closure, deadline and trusted pool.
            if restored_closure is None:
                self._record_ledger(
                    "private_room_closed",
                    {
                        "room_id": room_id,
                        "archived_at": now,
                        "archive_reason": reason,
                        "production_expires_us": production_expires_us,
                        "frozen_trusted_pool": enabled_owners if reason == "trusted_leadership_lost" else [],
                        "skip_rollup": skip_rollup,
                        **({"frozen_visible_to": frozen_visible} if frozen_visible is not None else {}),
                    },
                    now,
                    connection,
                )
                # Close any live private children in the same transition without rolling up work into the closing parent.
                live_children = connection.execute(
                    """
                    SELECT c.room_id FROM child_rooms AS c JOIN rooms AS r USING (room_id)
                    WHERE c.parent_room_id = ? AND r.archived_at IS NULL
                    ORDER BY c.room_id
                    """,
                    (room_id,),
                ).fetchall()
                for child_row in live_children:
                    _, child_notified = self._archive_room(
                        connection, child_row["room_id"], now, reason, actor=actor, skip_rollup=True,
                    )
                    notified.extend(child_notified)
            expires_at = _rfc3339(_EPOCH + timedelta(microseconds=production_expires_us))
            revivable = reason == "trusted_leadership_lost" and bool(enabled_owners)
            room_name = room_meta["name"]
            notice_text = (
                f"Private room '{room_name}' ({room_id}) closed ({reason}). "
                "Contact a trusted lead outside TeamUp to coordinate next steps."
            )
            for member in members:
                self._add_room_notice(
                    connection,
                    member["member_id"],
                    room_id,
                    "private_room_closed",
                    notice_text,
                    expires_at=expires_at,
                    detail={
                        "reason": reason,
                        "revivable": revivable,
                        "production_expires_at": expires_at,
                    },
                )
            if restored_closure is None and room_meta["retention_choice"] == "indefinite_archive":
                self._export_private_room_archive(connection, room_id, now)
        if not skip_rollup:
            # Legacy closure records omit skip_rollup. Only an active parent can receive work.
            child = connection.execute(
                """
                SELECT c.* FROM child_rooms AS c JOIN rooms AS parent ON parent.room_id = c.parent_room_id
                WHERE c.room_id = ? AND parent.archived_at IS NULL
                """,
                (room_id,),
            ).fetchone()
            if child is not None:
                notified.extend(self._roll_up_child_tasks(connection, child, now))
        return record, notified

    def archive_room(self, token: str, room_id: str) -> dict:
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            room = _room_member(connection, room_id, member["member_id"])
            if not _has_room_leadership(connection, room_id, member["member_id"]):
                raise CollaborationError("forbidden")
            if room["archived_at"] is not None:
                return {
                    "room_id": room_id,
                    **{key: room[key] for key in ("name", "archived_at", "archive_reason")},
                }
            now = self._now_datetime()
            now_us = _utc_micros(now)
            if self._has_unarchived_child(connection, room_id):
                raise CollaborationError("room_has_live_children")
            reason = "lease_expired" if room["expires_us"] is not None and room["expires_us"] <= now_us else "goal_reached"
            record, members = self._archive_room(
                connection, room_id, _rfc3339(now), reason, member["member_id"]
            )
        self._notify(members)
        return dict(record)

    @staticmethod
    def _has_unarchived_child(connection: sqlite3.Connection, room_id: str) -> bool:
        return (
            connection.execute(
                """
                SELECT 1 FROM child_rooms AS c JOIN rooms AS r USING (room_id)
                WHERE c.parent_room_id = ? AND r.archived_at IS NULL LIMIT 1
                """,
                (room_id,),
            ).fetchone()
            is not None
        )

    def archive_inactive_rooms(self) -> bool:
        members: set[str] = set()
        with self._transaction(write=True) as connection:
            now = self._now_datetime()
            now_us = _utc_micros(now)
            rows = connection.execute(
                """
                SELECT room_id FROM rooms AS root
                WHERE archived_at IS NULL AND last_chat_at <= ?
                    AND NOT (
                        visibility = 'private'
                        AND leadership_grace_deadline_us IS NOT NULL
                    )
                    AND NOT EXISTS (SELECT 1 FROM child_rooms WHERE room_id = root.room_id)
                    AND NOT EXISTS (
                        SELECT 1 FROM child_rooms AS c JOIN rooms AS r USING (room_id)
                        WHERE c.parent_room_id = root.room_id AND r.archived_at IS NULL
                    )
                ORDER BY last_chat_at, room_id LIMIT ?
                """,
                (now_us - _ROOM_IDLE_MICROS, _ROOM_ARCHIVE_BATCH),
            ).fetchall()
            for row in rows:
                _, notified = self._archive_room(
                    connection, row["room_id"], _rfc3339(now), "inactive"
                )
                members.update(notified)
        self._notify(members)
        return len(rows) == _ROOM_ARCHIVE_BATCH

    @staticmethod
    def _enabled_trusted_owners(connection: sqlite3.Connection, room_id: str) -> list[str]:
        return [
            row["owner_id"]
            for row in connection.execute(
                """
                SELECT p.owner_id FROM room_trusted_pool AS p
                JOIN accounts AS a ON a.owner_id = p.owner_id
                WHERE p.room_id = ? AND a.disabled = 0
                ORDER BY p.owner_id
                """,
                (room_id,),
            ).fetchall()
        ]

    def _evaluate_private_leadership(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        now_dt: datetime,
        notified: set[str],
    ) -> bool:
        """Evaluate trusted-leadership grace and permanent pool loss for an active private room (#291)."""
        row = connection.execute(
            """
            SELECT room_id, visibility, archived_at, leadership_grace_deadline_us
            FROM rooms WHERE room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if row is None or row["visibility"] != "private" or row["archived_at"] is not None:
            return False
        now_us = _utc_micros(now_dt)
        now_text = _rfc3339(now_dt)
        enabled_owners = self._enabled_trusted_owners(connection, room_id)
        if not enabled_owners:
            _, closed_notified = self._archive_room(
                connection, room_id, now_text, "trusted_pool_lost"
            )
            notified.update(closed_notified)
            return True
        view = _leadership_view(connection, room_id, now_us)
        trusted_available = bool(
            view is not None
            and (
                (view.leader is not None and view.available.get(view.leader))
                or (view.deputy is not None and view.available.get(view.deputy))
            )
        )
        deadline = row["leadership_grace_deadline_us"]
        if trusted_available:
            if deadline is not None:
                if now_us >= deadline:
                    _, closed_notified = self._archive_room(
                        connection, room_id, now_text, "trusted_leadership_lost"
                    )
                    notified.update(closed_notified)
                    return True
                connection.execute(
                    "UPDATE rooms SET leadership_grace_deadline_us = NULL WHERE room_id = ?",
                    (room_id,),
                )
            return False
        if deadline is None:
            connection.execute(
                "UPDATE rooms SET leadership_grace_deadline_us = ? WHERE room_id = ?",
                (now_us + _PRIVATE_GRACE_MICROS, room_id),
            )
            return False
        if now_us >= deadline:
            _, closed_notified = self._archive_room(
                connection, room_id, now_text, "trusted_leadership_lost"
            )
            notified.update(closed_notified)
            return True
        return False

    def _purge_expired_private_room(
        self, connection: sqlite3.Connection, room_id: str, now_dt: datetime
    ) -> None:
        """Purge an expired private room completely in the caller's transaction."""
        while not self._purge_private_room_batch(connection, room_id, now_dt):
            pass

    @staticmethod
    def _closed_notice_accounts(connection: sqlite3.Connection, room_id: str) -> list[str]:
        """The accounts whose closed-room notice a hidden room's purge keeps.

        They were on the list at closure and are on the effective list now. A root that
        is already purged has no list left, so then the list at closure decides alone.
        """
        root_id = _visible_root(connection, room_id)
        root_purged = root_id != room_id and connection.execute(
            "SELECT purged_at FROM rooms WHERE room_id = ?", (root_id,)
        ).fetchone()["purged_at"] is not None
        frozen = json.loads(connection.execute(
            "SELECT frozen_visible_to FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()["frozen_visible_to"] or "[]")
        return [
            owner for owner in frozen
            if root_purged or _on_visible_list(connection, room_id, owner)
        ]

    def _purge_private_room_batch(
        self, connection: sqlite3.Connection, room_id: str, now_dt: datetime
    ) -> bool:
        """Remove the next ``_PURGE_BATCH_ROWS`` rows; return whether the purge is complete (#824).

        Every batch starts from the top of the same order, so it needs no saved position.
        ``now_dt`` is the time of the whole pass or restore, not a fresh reading: a clock that
        steps back between the list of due rooms and a batch made the batch report a room
        complete that it had left in place (#835).
        The order and the guarantees are in room-archive.md#purge-in-bounded-batches-824.
        A room that an earlier Server purged keeps only what its triggers wrote after that;
        a batch removes that too (#834).
        """
        room = connection.execute(
            """
            SELECT purged_at FROM rooms
            WHERE room_id = ? AND visibility = 'private' AND archived_at IS NOT NULL
                AND (purged_at IS NOT NULL OR production_expires_us <= ?)
            """,
            (room_id, _utc_micros(now_dt)),
        ).fetchone()
        if room is None:
            return True
        left = _PURGE_BATCH_ROWS

        def _drain(table: str, condition: str, *values: str, skip: int = 0) -> None:
            nonlocal left
            if left > 0:
                key = _PURGE_KEYS.get(table, "rowid")
                left -= connection.execute(
                    f"DELETE FROM {table} WHERE ({key}) IN "
                    f"(SELECT {key} FROM {table} WHERE {condition} LIMIT ? OFFSET ?)",
                    (*values, left, skip),
                ).rowcount

        def _drain_owners(
            table: str, key: str, order: str, dependents: tuple[tuple[str, str], ...]
        ) -> None:
            """Remove owner rows from the newest, each after its dependents."""
            while left > 0:
                owners = [
                    row[0]
                    for row in connection.execute(
                        f"SELECT {key} FROM {table} WHERE room_id = ? ORDER BY {order} DESC LIMIT ?",
                        (room_id, left),
                    )
                ]
                if not owners:
                    return
                selected = json.dumps(owners)
                for dependent, column in dependents:
                    _drain(dependent, f"{column} IN (SELECT value FROM json_each(?))", selected)
                _drain(table, f"{key} IN (SELECT value FROM json_each(?))", json.dumps(owners[:left]))

        if room["purged_at"] is not None:
            # An earlier Server emptied the sync tables before the last members went, so its
            # triggers filled them again. Nothing else can be left of a purged room (#834).
            for table in _PURGE_SYNC_TABLES:
                _drain(table, "room_id = ?", room_id)
            return left > 0
        # A negative deadline has passed whatever the clock says, so nothing can revive
        # or reopen the room once its first batch is committed.
        connection.execute(
            "UPDATE rooms SET production_expires_us = -production_expires_us "
            "WHERE room_id = ? AND production_expires_us > 0",
            (room_id,),
        )

        # The sync triggers log a change for each removed message and task, so this also
        # removes what the previous batch logged. The last batch clears its own below.
        _drain("room_changes", "room_id = ?", room_id)
        # Before the messages, or each deleted message would first update these rows.
        _drain("room_activity", "room_id = ?", room_id)
        _drain_owners("messages", "message_id", "message_id", _MESSAGE_DEPENDENTS)
        _drain_owners("tasks", "task_id", "task_number", _TASK_DEPENDENTS)
        for table in _PURGE_ROOM_TABLES:
            _drain(table, "room_id = ?", room_id)
        _drain("room_control_notices", "room_id = ? AND kind != 'private_room_closed'", room_id)
        if _visible_to_enabled(connection, room_id):
            # Before the last batch clears the list at closure, which decides who may have one.
            _drain(
                "room_control_notices",
                "room_id = ? AND kind = 'private_room_closed' AND member_id NOT IN ("
                "SELECT member_id FROM members WHERE owner_id IN (SELECT value FROM json_each(?)))",
                room_id, json.dumps(self._closed_notice_accounts(connection, room_id)),
            )
        before = left
        _drain("room_members", "room_id = ?", room_id, skip=_PURGE_FINAL_MEMBERS)
        # Members that went here made their triggers write to the sync tables. The next batch
        # removes those rows within its budget, so the last transaction has only the last members.
        if left <= 0 or left < before:
            return False
        for table in _PURGE_FINAL_TABLES:
            connection.execute(f"DELETE FROM {table} WHERE room_id = ?", (room_id,))
        connection.execute(
            """
            UPDATE rooms
            SET name = '', rules = '', protocol = '', archive_roster = NULL,
                frozen_trusted_pool = NULL, frozen_visible_to = NULL,
                leadership_grace_deadline_us = NULL,
                production_expires_us = ABS(production_expires_us), purged_at = ?
            WHERE room_id = ?
            """,
            (_rfc3339(now_dt), room_id),
        )
        # The triggers wrote a roster change and a revision for each of the last members, and
        # two changes for this update of the room, one of the room and one of its Board, so
        # the sync tables are emptied after both.
        for table in _PURGE_SYNC_TABLES:
            connection.execute(f"DELETE FROM {table} WHERE room_id = ?", (room_id,))
        return True

    @staticmethod
    def _expired_private_rooms(connection: sqlite3.Connection, now_us: int) -> list[str]:
        """The rooms due for purge by expiry and ID, except that a linked room precedes its parent."""
        due = connection.execute(
            """
            SELECT r.room_id, c.parent_room_id
            FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
            WHERE r.visibility = 'private' AND r.archived_at IS NOT NULL
                AND r.purged_at IS NULL AND r.production_expires_us <= ?
            ORDER BY ABS(r.production_expires_us), r.room_id
            """,
            (now_us,),
        ).fetchall()
        children: dict[str, list[str]] = {}
        for row in due:
            children.setdefault(row["parent_room_id"], []).append(row["room_id"])
        ordered: dict[str, None] = {}

        def place(room_id: str) -> None:
            for child in children.get(room_id, ()):
                place(child)
            ordered[room_id] = None

        for row in due:
            if row["room_id"] not in ordered:
                place(row["room_id"])
        return list(ordered)

    def _purged_rooms_with_rows(self, connection: sqlite3.Connection) -> list[str]:
        """Purged rooms that still have rows in the sync tables and need a batch (#834).

        An earlier Server emptied those tables before it deleted the last members, so its
        triggers filled them again. First every room whose batch failed before: it has its rows
        still and is tried again, as a due room that failed is. Then the other rooms, by ID,
        among the next ``_ROOM_ARCHIVE_BATCH`` tombstones. The search stays in front of a room
        that has rows and did not fail, and goes past one that failed; a failed room holds up
        none behind it. It passes over every tombstone once per Server run.
        """
        # A purged room keeps its rows until its batch succeeds.
        failed = [
            room for room in self._failed_purges
            if connection.execute(
                "SELECT 1 FROM rooms WHERE room_id = ? AND purged_at IS NOT NULL", (room,)
            ).fetchone()
        ]
        if self._purged_rows_checked:
            return failed
        purged = connection.execute(
            "SELECT room_id FROM rooms WHERE purged_at IS NOT NULL AND room_id > ? "
            "ORDER BY room_id LIMIT ?",
            (self._purged_rows_after, _ROOM_ARCHIVE_BATCH),
        ).fetchall()
        found: list[str] = []
        for row in purged:
            if row["room_id"] in self._failed_purges:
                continue
            for table in _PURGE_SYNC_TABLES:
                if connection.execute(
                    f"SELECT 1 FROM {table} WHERE room_id = ?", (row["room_id"],)
                ).fetchone():
                    found.append(row["room_id"])
                    break
        if not found and len(purged) < _ROOM_ARCHIVE_BATCH:
            # No purge of this Server leaves rows behind, so one look at every tombstone is enough.
            self._purged_rows_checked = True
        elif not found:
            self._purged_rows_after = purged[-1]["room_id"]
        return [*failed, *found]

    def _ensure_delete_indexes(self) -> bool:
        """Add the missing indexes to an existing database; return whether all of them exist (#824).

        This runs after the Server starts to serve: the update worker rolls back a
        Server that does not answer in time, and a build at production size takes seconds.
        """
        if self._delete_indexes_ready:
            return True
        if monotonic() < self._delete_indexes_retry_at:
            return False
        retry = _DELETE_INDEX_RETRY_SECONDS
        try:
            with self._transaction() as connection:
                states = {
                    index: _delete_index_state(connection, *index) for index in _DELETE_INDEXES
                }
            # An operator may have created them by hand, so the name alone proves nothing.
            wrong = [index for index, usable in states.items() if usable is False]
            for name, table, column in wrong:
                _LOGGER.error(
                    "Index %s is not a complete index on %s (%s). Expired private rooms stay "
                    "closed but are not purged until it is dropped; the Server then builds it",
                    name, table, column,
                )
            if wrong:
                self._delete_indexes_retry_at = monotonic() + retry
                return False
            for name, table, column in _DELETE_INDEXES:
                if states[name, table, column]:
                    continue
                # Load the table into the system's cache first, without the write lock.
                with self._transaction() as connection:
                    connection.execute(f"SELECT SUM({column}) FROM {table} NOT INDEXED").fetchone()
                with self._transaction(write=True) as connection:
                    started = monotonic()
                    _create_delete_index(connection, name, table, column)
                    # The build made nothing when an index of that name, in another case,
                    # came in between the look and the build. What is there now decides.
                    states[name, table, column] = _delete_index_state(
                        connection, name, table, column
                    )
                # Said only when what is there after the build is the index the purge needs:
                # the build makes nothing when an index of that name, in another case, came
                # in between.
                if states[name, table, column]:
                    _LOGGER.info("Built index %s in %.1f s", name, monotonic() - started)
                sleep(_PURGE_PAUSE_SECONDS[1])
            # An index that came in another case between the look and its build is left to the
            # next pass, which reads the states first and so reports it like any wrong index.
            if any(usable is False for usable in states.values()):
                return False
        except sqlite3.Error as error:
            if _sqlite_busy(error):
                retry = _DELETE_INDEX_BUSY_RETRY_SECONDS
            _LOGGER.exception(
                "Could not build the indexes that a purge needs; expired private rooms "
                "stay closed but are not purged, and the build is tried again in %d s",
                retry,
            )
            self._delete_indexes_retry_at = monotonic() + retry
            return False
        self._delete_indexes_ready = True
        return True

    def _purge_expired_private_rooms(self) -> bool:
        """Run one bounded pass of purge batches.

        Return whether more work is due at once: a room that did not fail is still queued, or
        the pass removed the rows of a purged room, of which more may follow.
        """
        if not self._ensure_delete_indexes():
            return False
        # One time for the list and for every batch, whatever the clock does in between (#835).
        now_dt = self._now_datetime()
        with self._transaction() as connection:
            due = self._expired_private_rooms(connection, _utc_micros(now_dt))
            # The rows that an earlier Server left in a purged room are taken after the due
            # rooms that did not fail, and before those that did.
            leftovers = self._purged_rooms_with_rows(connection)
        rooms = [*due, *leftovers]
        self._failed_purges = {room: None for room in list(self._failed_purges) if room in rooms}
        healthy = [room for room in rooms if room not in self._failed_purges]
        queue = deque([*healthy, *self._failed_purges])
        stop_at = monotonic() + _PURGE_PASS_SECONDS
        for _ in range(_PURGE_PASS_BATCHES):
            if not queue or monotonic() >= stop_at:
                break
            room_id = queue[0]
            started = monotonic()
            # Forget an earlier failure now; a new one puts the room last again.
            self._failed_purges.pop(room_id, None)
            try:
                with self._transaction(write=True) as connection:
                    started = monotonic()
                    complete = self._purge_private_room_batch(connection, room_id, now_dt)
            except sqlite3.Error:
                self._failed_purges[room_id] = None
                complete = True
                _LOGGER.exception(
                    "Failed to purge expired private room %s; continuing with remaining rooms",
                    room_id,
                )
            if complete:
                queue.popleft()
            # The write lock is not fair: leave it free long enough for a waiting writer.
            shortest, longest = _PURGE_PAUSE_SECONDS
            sleep(min(max(monotonic() - started, shortest), longest))
        # More purged rooms may stand behind one whose rows this pass took.
        return any(room not in self._failed_purges for room in (*leftovers, *queue))

    def sweep_private_rooms(self) -> bool:
        """Evaluate private-room leadership grace deadlines and purge expired production copies (#291, #315, #317)."""
        notified: set[str] = set()
        more_due = False
        with self._transaction(write=True) as connection:
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            evaluated: set[str] = set()
            # 1. Always prioritize active private rooms whose grace deadline is already due.
            overdue_grace = connection.execute(
                """
                SELECT room_id FROM rooms
                WHERE visibility = 'private' AND archived_at IS NULL
                    AND leadership_grace_deadline_us IS NOT NULL
                    AND leadership_grace_deadline_us <= ?
                ORDER BY leadership_grace_deadline_us, room_id LIMIT ?
                """,
                (now_us, _ROOM_ARCHIVE_BATCH + 1),
            ).fetchall()
            overdue_more = len(overdue_grace) > _ROOM_ARCHIVE_BATCH
            for row in overdue_grace[:_ROOM_ARCHIVE_BATCH]:
                rid = row["room_id"]
                self._evaluate_private_leadership(connection, rid, now_dt, notified)
                evaluated.add(rid)
            # 2. Fair keyset-paginated traversal across all active private rooms.
            active_private = connection.execute(
                """
                SELECT room_id FROM rooms
                WHERE visibility = 'private' AND archived_at IS NULL AND room_id > ?
                ORDER BY room_id LIMIT ?
                """,
                (self._private_sweep_cursor, _ROOM_ARCHIVE_BATCH + 1),
            ).fetchall()
            active_more = len(active_private) > _ROOM_ARCHIVE_BATCH
            batch = active_private[:_ROOM_ARCHIVE_BATCH]
            for row in batch:
                rid = row["room_id"]
                if rid not in evaluated:
                    self._evaluate_private_leadership(connection, rid, now_dt, notified)
                    evaluated.add(rid)
            if active_more:
                self._private_sweep_cursor = batch[-1]["room_id"]
            else:
                self._private_sweep_cursor = ""
            more_due = overdue_more or active_more
        self._notify(notified)
        # 3. Purge expired closed private rooms, each batch in its own transaction.
        return self._purge_expired_private_rooms() or more_due

    def revive_private_room(
        self,
        account_token: str,
        room_id: str,
        member_id: str,
        *,
        client_request_id: str | None = None,
    ) -> dict:
        """Revive an eligible closed private room under a signed-in human account from the frozen trusted pool (#291)."""
        if not isinstance(member_id, str) or not member_id.strip():
            raise CollaborationError("invalid_request")
        if client_request_id is not None and (not isinstance(client_request_id, str) or not client_request_id.strip()):
            raise CollaborationError("invalid_request")
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            owner_id = self._enrollment_owner(connection, account_token, allow_legacy=False)
            result = self._revive_private_room_tx(connection, owner_id, member_id, room_id, notified)
        self._notify(notified)
        return result

    def revive_private_room_guidance(
        self,
        token: str,
        room_id: str,
    ) -> dict:
        """Read-only revival eligibility and human-action guidance for an agent (#319). Never commits revival."""
        with self._transaction() as connection:
            member = _member(connection, token)
            member_id = member["member_id"]
            owner_id = member["owner_id"]
            now_us = _utc_micros(self._now_datetime())
            room = connection.execute(
                """
                SELECT room_id, visibility, archived_at, archive_reason, archive_roster,
                    frozen_trusted_pool, production_expires_us, purged_at, revived_into_room_id
                FROM rooms WHERE room_id = ?
                """,
                (room_id,),
            ).fetchone()
            if (
                room is None
                or room["visibility"] != "private"
                or _hidden_from(connection, room_id, owner_id)
            ):
                raise CollaborationError("not_found")
            if room["purged_at"] is not None or (
                room["production_expires_us"] is not None and room["production_expires_us"] <= now_us
            ):
                raise CollaborationError("not_found")
            roster_ids = {
                entry.get("member_id") for entry in json.loads(room["archive_roster"] or "[]")
            }
            frozen_owners: list[str] = json.loads(room["frozen_trusted_pool"] or "[]")
            is_pool_owner = owner_id is not None and owner_id in frozen_owners
            if member_id not in roster_ids and not is_pool_owner:
                raise CollaborationError("not_found")
            expires_at = (
                _rfc3339(_EPOCH + timedelta(microseconds=room["production_expires_us"]))
                if room["production_expires_us"] is not None
                else None
            )
            successor_id = _visible_successor(connection, room["revived_into_room_id"], owner_id)
            if successor_id is not None:
                return {
                    "room_id": room_id,
                    "revivable": False,
                    "reason": "already_revived",
                    "production_expires_at": expires_at,
                    "revived_into_room_id": successor_id,
                    "requires_human_action": True,
                    "guidance": "This private room has already been revived into a successor room.",
                }
            if room["archived_at"] is None:
                return {
                    "room_id": room_id,
                    "revivable": False,
                    "reason": "room_active",
                    "production_expires_at": expires_at,
                    "revived_into_room_id": None,
                    "requires_human_action": True,
                    "guidance": "This private room is still active and does not need revival.",
                }
            if room["archive_reason"] != "trusted_leadership_lost":
                return {
                    "room_id": room_id,
                    "revivable": False,
                    "reason": room["archive_reason"] or "not_revivable",
                    "production_expires_at": expires_at,
                    "revived_into_room_id": None,
                    "requires_human_action": True,
                    "guidance": "This closed private room is not eligible for revival.",
                }
            enabled_owner = (
                is_pool_owner
                and connection.execute(
                    "SELECT 1 FROM accounts WHERE owner_id = ? AND disabled = 0", (owner_id,)
                ).fetchone()
                is not None
                and self._may_revive_hidden(connection, room, owner_id)
            )
            if enabled_owner:
                return {
                    "room_id": room_id,
                    "revivable": True,
                    "reason": "trusted_leadership_lost",
                    "production_expires_at": expires_at,
                    "revived_into_room_id": None,
                    "requires_human_action": True,
                    "guidance": (
                        "Ask your signed-in human account in TeamUp Console to revive this room "
                        f"before {expires_at}. Agents cannot commit revival directly."
                    ),
                }
            return {
                "room_id": room_id,
                "revivable": False,
                "reason": "not_in_frozen_trusted_pool",
                "production_expires_at": expires_at,
                "revived_into_room_id": None,
                "requires_human_action": True,
                "guidance": (
                    "Only an enabled human account from the room's frozen trusted pool can revive "
                    "this room from TeamUp Console before its production copy expires."
                ),
            }

    def _revive_private_room_tx(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        reviver_member_id: str,
        room_id: str,
        notified: set[str],
    ) -> dict:
        now_dt = self._now_datetime()
        now_us = _utc_micros(now_dt)
        now_text = _rfc3339(now_dt)
        room = connection.execute(
            """
            SELECT room_id, name, rules, protocol, history_policy, visibility,
                archived_at, archive_reason, archive_roster, frozen_trusted_pool,
                production_expires_us, purged_at, revived_into_room_id
            FROM rooms WHERE room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if (
            room is None
            or room["visibility"] != "private"
            or _hidden_from(connection, room_id, owner_id)
        ):
            raise CollaborationError("not_found")
        if room["purged_at"] is not None or (
            room["production_expires_us"] is not None and room["production_expires_us"] <= now_us
        ):
            raise CollaborationError("not_found")
        if room["archived_at"] is None or room["archive_reason"] != "trusted_leadership_lost":
            raise CollaborationError("conflict")
        frozen_owners: list[str] = json.loads(room["frozen_trusted_pool"] or "[]")
        enabled_account = connection.execute(
            "SELECT 1 FROM accounts WHERE owner_id = ? AND disabled = 0", (owner_id,)
        ).fetchone()
        if (
            enabled_account is None
            or owner_id not in frozen_owners
            or not self._may_revive_hidden(connection, room, owner_id)
        ):
            raise CollaborationError("forbidden")
        reviver = connection.execute(
            "SELECT member_id, retired FROM members WHERE member_id = ? AND owner_id = ?",
            (reviver_member_id, owner_id),
        ).fetchone()
        if reviver is None:
            raise CollaborationError("not_found")
        if reviver["retired"]:
            raise CollaborationError("member_retired")
        if room["revived_into_room_id"] is not None:
            successor_id = room["revived_into_room_id"]
            succ = connection.execute(
                "SELECT room_id, name, visibility, history_policy FROM rooms WHERE room_id = ?",
                (successor_id,),
            ).fetchone()
            return {
                "successor_room_id": successor_id,
                "name": succ["name"] if succ is not None else room["name"],
                "visibility": "private",
                "history_policy": succ["history_policy"] if succ is not None else room["history_policy"],
                # The successor can have closed before the parent was converted.
                "parent_room_id": _visible_child_metadata(
                    connection, successor_id, owner_id
                ).get("parent_room_id"),
                "invited_member_ids": [],
                "already_revived": True,
            }
        # Determine whether a revived child can inherit its parent link.
        old_child = _child_row(connection, room_id)
        successor_parent_id: str | None = None
        if old_child is not None:
            parent_row = connection.execute(
                """
                SELECT r.archived_at, c.expires_us
                FROM rooms AS r LEFT JOIN child_rooms AS c USING (room_id)
                WHERE r.room_id = ?
                """,
                (old_child["parent_room_id"],),
            ).fetchone()
            parent_active = (
                parent_row is not None
                and parent_row["archived_at"] is None
                and (parent_row["expires_us"] is None or parent_row["expires_us"] > now_us)
            )
            reviver_in_parent = (
                parent_active
                and connection.execute(
                    "SELECT 1 FROM room_members WHERE room_id = ? AND member_id = ?",
                    (old_child["parent_room_id"], reviver_member_id),
                ).fetchone()
                is not None
            )
            # A fence on the parent keeps its people in charge there: an account they removed
            # does not lead a live child of theirs (room-visibility.md#what-a-revival-copies).
            if reviver_in_parent and not _fenced(connection, old_child["parent_room_id"], owner_id):
                successor_parent_id = old_child["parent_room_id"]
        # A child of a hidden room is hidden, also when it closed before its parent was
        # converted and so was never hidden itself.
        hidden = _visible_to_enabled(connection, room_id) or (
            successor_parent_id is not None and _visible_to_enabled(connection, successor_parent_id)
        )
        if hidden:
            # The successor is a hidden room; like every other change to one, it needs
            # the ledger. The caller has already been shown to see the old room.
            self._require_visibility_ledger()
        standing = (
            _revival_standing(connection, room_id, successor_parent_id, owner_id, now_us)
            if hidden else None
        )
        successor_id = str(self._new_id("revived_room"))
        connection.execute(
            """
            INSERT INTO rooms (
                room_id, name, version, rules, protocol, history_policy, visibility,
                creator_member_id, last_chat_at
            ) VALUES (?, ?, 1, ?, ?, ?, 'private', ?, ?)
            """,
            (
                successor_id,
                room["name"],
                room["rules"],
                room["protocol"],
                room["history_policy"],
                reviver_member_id,
                now_us,
            ),
        )
        connection.execute(
            """
            INSERT INTO room_members (room_id, member_id, joined_after, membership_id)
            VALUES (?, ?, 0, ?)
            """,
            (successor_id, reviver_member_id, self._new_id("revived_membership").hex),
        )
        _record_activity(connection, successor_id, "member_joined", reviver_member_id, now_text)
        self._initialize_room_leadership(connection, successor_id, reviver_member_id)
        # Seed successor trusted pool with any other currently enabled accounts from the frozen pool.
        for pool_owner in frozen_owners:
            if standing is not None and pool_owner not in standing.allowed:
                continue
            if connection.execute(
                "SELECT 1 FROM accounts WHERE owner_id = ? AND disabled = 0", (pool_owner,)
            ).fetchone():
                connection.execute(
                    "INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at) VALUES (?, ?, ?)",
                    (successor_id, pool_owner, now_text),
                )
        self._log_room_event(
            connection,
            successor_id,
            "room_created",
            actor=reviver_member_id,
            subject=reviver_member_id,
            detail={
                "revived_from_room_id": room_id, "parent_room_id": successor_parent_id,
                **({"visible_to_enabled": True} if hidden else {}),
            },
        )
        if successor_parent_id is not None:
            fingerprint = _task_fingerprint(
                (successor_parent_id, room["name"], room["rules"], room["protocol"], room["history_policy"], "private")
            )
            connection.execute(
                """
                INSERT INTO child_rooms (
                    room_id, parent_room_id, creator_member_id, client_request_id,
                    fingerprint, created_at, expires_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    successor_id,
                    successor_parent_id,
                    reviver_member_id,
                    f"revive-{room_id}",
                    fingerprint,
                    now_text,
                    _utc_micros(now_dt + _CHILD_LEASE),
                ),
            )
        if standing is not None:
            # A revived hidden room stays hidden. Under its hidden parent it uses the
            # parent's list and is covered by the parent's fences; as a root room it
            # has its own. Either way it takes the old room's own fences along.
            connection.execute(
                "UPDATE rooms SET visible_to_enabled = 1 WHERE room_id = ?", (successor_id,)
            )
            connection.executemany(
                """
                INSERT INTO room_visible_to (
                    room_id, owner_id, granted_at, granted_by_owner_id,
                    granted_by_member_id, source
                ) VALUES (?, ?, ?, ?, ?, 'revival')
                """,
                [
                    (successor_id, listed_owner, now_text, owner_id, reviver_member_id)
                    for listed_owner in standing.listed
                ],
            )
            connection.executemany(
                "INSERT INTO room_visible_to_fences (room_id, owner_id, fenced_at_us) VALUES (?, ?, ?)",
                [(successor_id, fenced, at_us) for fenced, at_us in standing.fences.items()],
            )
            if successor_parent_id is None:
                self._record_first_trust(connection, successor_id, now_text)
        # Copy tasks with their original visibility restrictions (task_addressees).
        old_tasks = connection.execute(
            """
            SELECT t.task_id, t.task_number, t.title, t.description, t.status,
                o.outcome, o.reason AS outcome_reason
            FROM tasks AS t LEFT JOIN task_outcomes AS o USING (task_id)
            WHERE t.room_id = ? ORDER BY t.task_number
            """,
            (room_id,),
        ).fetchall()
        for old_task in old_tasks:
            new_task_id = str(self._new_id("revived_task"))
            connection.execute(
                """
                INSERT INTO tasks (
                    task_id, task_number, room_id, creator_member_id, client_task_id,
                    title, description, status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    new_task_id,
                    old_task["task_number"],
                    successor_id,
                    reviver_member_id,
                    str(self._new_id("revived_task_request")),
                    old_task["title"],
                    old_task["description"],
                    old_task["status"],
                    now_text,
                    now_text,
                ),
            )
            _add_task_event(connection, new_task_id, reviver_member_id, "created", now_text)
            if old_task["outcome"] is not None:
                # The copy keeps how the task ended, though not its history.
                connection.execute(
                    "INSERT INTO task_outcomes (task_id, outcome, reason) VALUES (?, ?, ?)",
                    (new_task_id, old_task["outcome"], old_task["outcome_reason"]),
                )
            old_addressees = [
                addr["member_id"] for addr in connection.execute(
                    "SELECT member_id FROM task_addressees WHERE task_id = ?",
                    (old_task["task_id"],),
                )
            ]
            addressees = [
                addressee for addressee in old_addressees
                if standing is None or _member_owner(connection, addressee) in standing.allowed
            ]
            if old_addressees and not addressees:
                # A task without addressees is open to the whole room. This one was not.
                addressees = [reviver_member_id]
            connection.executemany(
                "INSERT INTO task_addressees (task_id, member_id) VALUES (?, ?)",
                [(new_task_id, addressee) for addressee in addressees],
            )
        # Issue fresh 24-hour named invitations to eligible active members from the closing roster.
        roster: list[dict] = json.loads(room["archive_roster"] or "[]")
        invited_member_ids: list[str] = []
        expires_us = now_us + _INVITATION_TTL_MICROS
        for entry in roster:
            candidate_id = entry.get("member_id")
            if not candidate_id or candidate_id == reviver_member_id:
                continue
            eligible = connection.execute(
                """
                SELECT m.member_id FROM members AS m
                LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
                WHERE m.member_id = ? AND m.retired = 0 AND COALESCE(a.disabled, 0) = 0
                    AND NOT EXISTS (SELECT 1 FROM revoked_accounts WHERE owner_id = m.owner_id)
                """,
                (candidate_id,),
            ).fetchone()
            if eligible is None:
                continue
            if standing is not None and _member_owner(connection, candidate_id) not in standing.allowed:
                # Nothing about the successor reaches a member whose account is not on
                # its list, and a fenced account is not invited round its fence.
                continue
            inv_id = str(self._new_id("revived_invitation"))
            connection.execute(
                """
                INSERT INTO room_invitations (
                    invitation_id, room_id, invitee_member_id, issuer_member_id,
                    client_request_id, token_digest, status, created_at, expires_us
                ) VALUES (?, ?, ?, ?, ?, NULL, 'pending', ?, ?)
                """,
                (
                    inv_id,
                    successor_id,
                    candidate_id,
                    reviver_member_id,
                    f"revive-{room_id}-{candidate_id}",
                    now_text,
                    expires_us,
                ),
            )
            invited_member_ids.append(candidate_id)
            notified.add(candidate_id)
        connection.execute(
            "UPDATE rooms SET revived_into_room_id = ? WHERE room_id = ?",
            (successor_id, room_id),
        )
        notified.add(reviver_member_id)
        return {
            "successor_room_id": successor_id,
            "name": room["name"],
            "visibility": "private",
            "history_policy": room["history_policy"],
            "parent_room_id": successor_parent_id,
            "invited_member_ids": invited_member_ids,
            "already_revived": False,
        }

    def _export_private_room_archive(
        self, connection: sqlite3.Connection, room_id: str, now_text: str
    ) -> None:
        """Idempotently export an opted-in private room archive on closure (#292). Never extends production expiry."""
        existing = connection.execute(
            "SELECT status FROM private_room_archives WHERE room_id = ?", (room_id,)
        ).fetchone()
        if existing is not None and existing["status"] in ("exported", "deleted"):
            return
        room = connection.execute(
            """
            SELECT room_id, name, visibility, history_policy, rules, protocol,
                archived_at, archive_reason, archive_roster, retention_destination
            FROM rooms WHERE room_id = ?
            """,
            (room_id,),
        ).fetchone()
        if room is None:
            return
        approved_dest = (room["retention_destination"] or "").strip()
        destination = approved_dest or self._private_archive_destination or ""
        if self._private_archive_dir is None:
            connection.execute(
                """
                INSERT INTO private_room_archives (room_id, destination, status, error_detail, updated_at)
                VALUES (?, ?, 'failed', ?, ?)
                ON CONFLICT(room_id) DO UPDATE SET
                    status = 'failed', error_detail = excluded.error_detail, updated_at = excluded.updated_at
                """,
                (room_id, destination, "Archive destination is not configured", now_text),
            )
            return
        configured_candidates = {
            (self._private_archive_destination or "").strip(),
            str(self._private_archive_dir),
            str(self._private_archive_dir.resolve()),
        }
        if approved_dest and approved_dest not in configured_candidates:
            connection.execute(
                """
                INSERT INTO private_room_archives (room_id, destination, status, error_detail, updated_at)
                VALUES (?, ?, 'failed', ?, ?)
                ON CONFLICT(room_id) DO UPDATE SET
                    status = 'failed', error_detail = excluded.error_detail, updated_at = excluded.updated_at
                """,
                (
                    room_id,
                    approved_dest,
                    f"Configured archive destination does not match approved destination ({approved_dest})",
                    now_text,
                ),
            )
            return
        roster = json.loads(room["archive_roster"] or "[]")
        messages = [
            dict(row)
            for row in connection.execute(
                """
                SELECT message_id, sender_member_id, text, created_at
                FROM messages WHERE room_id = ? ORDER BY message_id
                """,
                (room_id,),
            ).fetchall()
        ]
        tasks = []
        for task_row in connection.execute(
            """
            SELECT t.task_id, t.task_number, t.title, t.description, t.status,
                t.created_at, t.updated_at, o.outcome, o.reason AS outcome_reason
            FROM tasks AS t LEFT JOIN task_outcomes AS o USING (task_id)
            WHERE t.room_id = ? ORDER BY t.task_number
            """,
            (room_id,),
        ).fetchall():
            addressees = [
                r["member_id"]
                for r in connection.execute(
                    "SELECT member_id FROM task_addressees WHERE task_id = ? ORDER BY member_id",
                    (task_row["task_id"],),
                ).fetchall()
            ]
            tasks.append({**dict(task_row), "addressed_member_ids": addressees})
        payload = {
            "room_id": room["room_id"],
            "name": room["name"],
            "visibility": room["visibility"],
            "history_policy": room["history_policy"],
            "rules": room["rules"],
            "protocol": room["protocol"],
            "archived_at": room["archived_at"],
            "archive_reason": room["archive_reason"],
            "roster": [
                {
                    "member_id": entry.get("member_id"),
                    "name": entry.get("name"),
                    "leadership_role": entry.get("leadership_role"),
                }
                for entry in roster
            ],
            "messages": messages,
            "tasks": tasks,
            **self._archived_visible_to(connection, room_id),
        }
        try:
            self._private_archive_dir.mkdir(parents=True, exist_ok=True)
            artifact = self._private_archive_dir / f"{room_id}.json"
            tmp = self._private_archive_dir / f".{room_id}.json.tmp"
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, artifact)
        except OSError as exc:
            connection.execute(
                """
                INSERT INTO private_room_archives (room_id, destination, status, error_detail, updated_at)
                VALUES (?, ?, 'failed', ?, ?)
                ON CONFLICT(room_id) DO UPDATE SET
                    status = 'failed', error_detail = excluded.error_detail, updated_at = excluded.updated_at
                """,
                (room_id, destination, str(exc), now_text),
            )
            return
        connection.execute(
            """
            INSERT INTO private_room_archives (
                room_id, destination, artifact_path, status, error_detail, exported_at, updated_at
            ) VALUES (?, ?, ?, 'exported', NULL, ?, ?)
            ON CONFLICT(room_id) DO UPDATE SET
                artifact_path = excluded.artifact_path,
                status = 'exported',
                error_detail = NULL,
                exported_at = excluded.exported_at,
                updated_at = excluded.updated_at
            """,
            (room_id, destination, str(artifact), now_text, now_text),
        )

    @staticmethod
    def _may_revive_hidden(connection: sqlite3.Connection, room: sqlite3.Row, owner_id: str) -> bool:
        """Whether a hidden room's family still lists ``owner_id``, and its successor does too.

        An account that was revoked anywhere along the chain of revivals does not come
        back by reviving an older room, and is not told whether anybody else has.
        """
        successor_id = room["revived_into_room_id"]
        if successor_id is not None and _hidden_from(connection, successor_id, owner_id):
            # Also for an old room that was never hidden: its successor can be converted.
            return False
        if not _visible_to_enabled(connection, room["room_id"]):
            return True
        newest_root = _newest_successor(connection, _visible_root(connection, room["room_id"]))
        return _on_visible_list(connection, newest_root, owner_id)

    @staticmethod
    def _archived_visible_to(connection: sqlite3.Connection, room_id: str) -> dict:
        """An archive export says that a room was hidden, and names no account."""
        return {"visible_to_enabled": True} if _visible_to_enabled(connection, room_id) else {}

    @staticmethod
    def _decision_in_snapshot(connection: sqlite3.Connection, entry: LedgerEntry) -> bool:
        """Whether this database has already applied this ledger entry (matched by digest)."""
        return connection.execute(
            "SELECT 1 FROM room_visible_to_decisions WHERE digest = ?", (entry.digest,)
        ).fetchone() is not None

    @staticmethod
    def _counting_conversions(
        connection: sqlite3.Connection, room_id: str, entries: list[LedgerEntry], lost: _LostEntries | None
    ) -> list[LedgerEntry]:
        """Which of a room's conversions that this snapshot has not applied decide its list.

        Over a hidden room only one from after that hidden period: the live room must have been
        opened in between, which no entry says. An entry that a later one replaces is history
        (room-visibility.md#a-room-that-was-opened-and-hidden-again).

        A noted hiding that the ledger has lost (#816) is later than the entries that the
        database's own ledger began with too. One after those cannot name it in ``replaces``,
        and can be newer, so for that one it does not count.
        """
        if _visible_to_enabled(connection, room_id):
            noted = {row["digest"]: row["ledger_seq"] for row in connection.execute(
                """
                SELECT digest, ledger_seq FROM room_visible_to_decisions
                WHERE room_id = ? AND kind IN ('visible_to_enabled', 'visible_to_trusted')
                """,
                (room_id,),
            )}
            known = noted if lost is None else {
                digest: seq for digest, seq in noted.items() if digest not in lost.decisions
            }

            def is_later(entry: LedgerEntry) -> bool:
                if lost is not None and entry.seq <= lost.shared and known != noted:
                    return False
                if "replaces" in entry.payload:
                    return known.keys() <= set(entry.payload["replaces"])
                # The first release that hides rooms does not say what it replaces. An
                # attempt that failed before the room was hidden has a lower number.
                return entry.seq > max(known.values(), default=0)

            entries = [entry for entry in entries if is_later(entry)]
        replaced = {digest for entry in entries for digest in entry.payload.get("replaces", ())}
        return [entry for entry in entries if entry.digest not in replaced]

    @staticmethod
    def _undone_removals(connection: sqlite3.Connection, entries: list[LedgerEntry]) -> set[int]:
        """The recorded removals that this snapshot proves to be older than its memberships.

        Only a value that the ledger and the database both wrote for one act is proof.
        That the snapshot knows some ending of the membership is not: when an older backup
        was served in between, the entry can stem from another history.
        See docs/modules/server-backup.md#which-removals-a-restore-replays.
        """
        by_digest = {entry.digest: entry.seq for entry in entries}
        reconciled = max((
            by_digest.get(row["ledger_digest"], 0)
            for row in connection.execute("SELECT ledger_digest FROM reconciliation_attestations")
        ), default=0)
        endings = {
            (row["membership_id"], row["at"]) for row in connection.execute(
                """
                SELECT json_extract(detail, '$.membership_id') AS membership_id, at FROM room_log
                WHERE kind = 'member_left' AND membership_id IS NOT NULL
                """
            )
        }
        accepted: dict[tuple[object, object], int] = {}
        for entry in entries:
            if entry.kind == "invitation_finalized" and entry.payload.get("status") == "accepted":
                act = (entry.payload.get("invitation_id"), entry.payload.get("resolved_at"))
                accepted.setdefault(act, entry.seq)
        # When each member was let in by invitation: the ledger entry, and the invitation's age.
        admitted: dict[tuple[object, object], list[tuple[int, int]]] = {}
        for row in connection.execute(
            """
            SELECT invitation_id, resolved_at, room_id, invitee_member_id, created_at
            FROM room_invitations WHERE status = 'accepted'
            """
        ):
            seq = accepted.get((row["invitation_id"], row["resolved_at"]))
            issued = _expiry_micros(row["created_at"])
            if seq is not None and issued is not None:
                admitted.setdefault((row["room_id"], row["invitee_member_id"]), []).append((seq, issued))
        undone = set()
        for entry in entries:
            if entry.kind != "membership_revoked":
                continue
            payload = entry.payload
            revoked_us = _expiry_micros(payload.get("revoked_at"))
            if (
                entry.seq <= reconciled
                or (payload.get("membership_id"), payload.get("revoked_at")) in endings
                # Let in again later, which the ledger's order shows. That the invitation is
                # from after the removal rests on the clock: if it was set back in between,
                # an older invitation, accepted again on an unreconciled backup, passes too.
                or revoked_us is not None and any(
                    seq > entry.seq and issued > revoked_us
                    for seq, issued in admitted.get((payload["room_id"], payload["member_id"]), ())
                )
            ):
                undone.add(entry.seq)
        return undone

    @staticmethod
    def _operator_hidden_mark(connection: sqlite3.Connection, room_id: str) -> dict:
        """Operators keep seeing hidden rooms; every such surface says the room is hidden."""
        return {"visible_to_enabled": True} if _visible_to_enabled(connection, room_id) else {}

    def list_private_room_archives(self, operator_token: str) -> dict:
        with self._transaction() as connection:
            self._account_admin(connection, operator_token)
            rows = connection.execute(
                """
                SELECT room_id, destination, status, error_detail, exported_at, deleted_at, updated_at
                FROM private_room_archives ORDER BY updated_at DESC, room_id
                """
            ).fetchall()
            return {
                "archives": [
                    {**dict(row), **self._operator_hidden_mark(connection, row["room_id"])}
                    for row in rows
                ]
            }

    def delete_private_room_archive(self, operator_token: str, room_id: str) -> dict:
        delete_error: str | None = None
        result: dict | None = None
        with self._transaction(write=True) as connection:
            self._account_admin(connection, operator_token)
            owner_id = self._console_operator(connection, operator_token)
            row = connection.execute(
                """
                SELECT room_id, destination, artifact_path, status, deleted_at
                FROM private_room_archives WHERE room_id = ?
                """,
                (room_id,),
            ).fetchone()
            if row is None:
                raise CollaborationError("not_found")
            if row["status"] == "deleted":
                return {
                    "room_id": room_id,
                    "status": "deleted",
                    "deleted_at": row["deleted_at"],
                }
            now_text = _rfc3339(self._now_datetime())
            if row["artifact_path"]:
                artifact = Path(row["artifact_path"])
                try:
                    artifact.unlink(missing_ok=True)
                    if artifact.exists():
                        raise OSError("Archive artifact still exists after deletion")
                except OSError as exc:
                    delete_error = f"Delete failed: {exc}"
                    connection.execute(
                        """
                        UPDATE private_room_archives
                        SET status = 'failed', error_detail = ?, updated_at = ?
                        WHERE room_id = ?
                        """,
                        (delete_error, now_text, room_id),
                    )
            if delete_error is None:
                connection.execute(
                    """
                    UPDATE private_room_archives
                    SET status = 'deleted', artifact_path = NULL, error_detail = NULL,
                        deleted_at = ?, deleted_by_owner_id = ?, updated_at = ?
                    WHERE room_id = ?
                    """,
                    (now_text, owner_id, now_text, room_id),
                )
                result = {
                    "room_id": room_id,
                    "status": "deleted",
                    "deleted_at": now_text,
                }
        if delete_error is not None:
            raise CollaborationError("unavailable")
        assert result is not None
        return result

    @staticmethod
    def _restart_open_room_deadlines(connection: sqlite3.Connection, now_us: int) -> None:
        """Give every open room of a restored database the full time to go on (#936).

        Its deadlines count from before the backup, so the first sweeps of the Server would
        close it before anybody could return, and delete a private room's content a day
        later. Only for a restore, after all replays. It leaves closed rooms, their
        deadlines, trust and memberships alone (room-archive.md#after-a-restore).
        """
        connection.execute(
            """
            UPDATE rooms SET last_chat_at = MAX(last_chat_at, ?), leadership_grace_deadline_us = NULL
            WHERE archived_at IS NULL
            """,
            (now_us,),
        )
        # Without the old offer the leader is told of the new deadline.
        connection.execute(
            """
            UPDATE child_rooms SET expires_us = ?1, offered_epoch = NULL, offered_member_id = NULL
            WHERE expires_us < ?1 AND room_id IN (SELECT room_id FROM rooms WHERE archived_at IS NULL)
            """,
            (now_us + _CHILD_LEASE // timedelta(microseconds=1),),
        )

    def _close_untrusted_rooms(
        self, connection: sqlite3.Connection, now_dt: datetime, notified: set[str]
    ) -> set[str]:
        """Close the open private rooms that trust no enabled account; return what closed.

        Only for a restore, after all replays and once the deadlines are restarted: a room is
        never judged by a state that a later entry changes. Whether a trusted leader is
        available is for the first sweep of the Server.
        """
        def still_open() -> set[str]:
            return {row["room_id"] for row in connection.execute(
                "SELECT room_id FROM rooms WHERE visibility = 'private' AND archived_at IS NULL"
            )}

        before = still_open()
        for room_id in sorted(before):
            if not self._enabled_trusted_owners(connection, room_id):
                self._evaluate_private_leadership(connection, room_id, now_dt, notified)
        return before - still_open()  # with the children that close with their parent

    def _replay_access_decision(
        self, connection: sqlite3.Connection, entry: LedgerEntry, now_us: int, now_text: str,
        notified: set[str], disabled: set[str],
    ) -> list[tuple[str, dict[str, str]]]:
        """End in a restored snapshot what one recorded decision had ended (#821).

        Returns what really ended, each with the kind of thing it is. ``disabled`` holds the
        accounts that the snapshot or any entry disables.
        """
        subject, access, room_id = self._access_subject(entry)
        if entry.kind == "account_access_ended":
            account = connection.execute(
                "SELECT username FROM accounts WHERE owner_id = ?", (subject,)
            ).fetchone()
            if account is None:
                return []
            self._note_access_decision(connection, entry)
            if access == "password":
                # The ledger holds no password, so the new one cannot come back. An empty
                # digest accepts none until the password is reset.
                self._revoke_account_sessions(connection, subject)
                if not connection.execute(
                    "UPDATE accounts SET password_digest = '' WHERE owner_id = ? AND password_digest <> ''",
                    (subject,),
                ).rowcount:
                    return []
            elif not self._end_grant(connection, subject, access, room_id):
                return []
            return [("account", {
                "username": account["username"], "access": access,
                **({"room_id": room_id} if room_id else {}),
            })]
        if entry.kind == "member_access_ended":
            binding = _binding_row(connection, subject)
            if binding is None:
                return []
            self._note_access_decision(connection, entry)
            if binding["retired"]:
                return []
            inside = [("left_room", {"room_id": row["room_id"]}) for row in connection.execute(
                "SELECT room_id FROM room_members JOIN rooms USING (room_id) "
                "WHERE member_id = ? AND archived_at IS NULL", (subject,)
            )]
            if access == "member":
                self._retire(connection, subject, notified)
            else:
                # Not below an epoch that a Client has seen before the restore.
                epoch = max(binding["binding_epoch"] + 1, int(entry.payload["binding_epoch"]))
                if not binding["bound"]:
                    connection.execute(
                        "UPDATE member_bindings SET binding_epoch = ? WHERE member_id = ?", (epoch, subject)
                    )
                    return []
                self._unbind(connection, binding, epoch, now_text)
                notified.add(subject)
            return [("member", {"member_id": subject, "access": access}), *inside]
        self._note_access_decision(connection, entry)
        changed, confirmed = self._replay_made_private(connection, entry, now_us, notified, disabled)
        return [
            *(("private_room", {"room_id": each}) for each in changed),
            *([("trust", {"room_id": str(entry.payload["room_id"])})] if confirmed else []),
        ]

    def _replay_made_private(
        self, connection: sqlite3.Connection, entry: LedgerEntry, now_us: int, notified: set[str],
        disabled: set[str],
    ) -> tuple[list[str], bool]:
        """Make a room private again, trusted as it was then.

        Returns the rooms that changed, and whether the entry decided who is trusted.

        A private room that trusts no enabled account closes and is purged, and the snapshot
        can trust only accounts that are gone since. So the entry names the trusted ones.
        """
        room_id, revision = str(entry.payload["room_id"]), int(entry.payload["policy_revision"])
        room = connection.execute(
            "SELECT policy_revision, visible_to_enabled FROM rooms WHERE room_id = ? AND archived_at IS NULL",
            (room_id,),
        ).fetchone()
        if room is None:
            return [], False
        # A public child that is still open here was closed or made private before its parent.
        # Its closure has no entry, and a private room has no public child.
        changed = [row["room_id"] for row in connection.execute(
            """
            UPDATE rooms SET visibility = 'private',
                policy_revision = MAX(policy_revision + 1, CASE WHEN room_id = ?1 THEN ?2 ELSE 0 END)
            WHERE visibility = 'public' AND archived_at IS NULL AND (
                room_id = ?1 OR room_id IN (SELECT room_id FROM child_rooms WHERE parent_room_id = ?1)
            )
            RETURNING room_id
            """,
            (room_id, revision),
        ).fetchall()]
        trusted: set[str] = set()
        # Every change of trust raises the revision. A snapshot that is not behind the entry
        # can hold a later one: the entry's transaction failed, or comes from another history.
        if room["policy_revision"] < revision and not room["visible_to_enabled"]:
            trusted = {row["owner_id"] for row in connection.execute(
                "SELECT owner_id FROM accounts WHERE owner_id IN (SELECT value FROM json_each(?))",
                (json.dumps(entry.payload.get("trusted", [])),),
            )} - disabled
        connection.execute(
            "UPDATE rooms SET policy_revision = MAX(policy_revision, ?) WHERE room_id = ?",
            (revision, room_id),
        )
        # Without a usable account in the entry the snapshot's trust stays: closing the room would
        # delete its content for good, and trust_from_backup tells the operator to check it.
        pools = {room_id: trusted or set(self._trusted_owners(connection, room_id))}
        for child in changed:
            if child != room_id:
                pools[child] = set(self._enabled_trusted_owners(connection, child)) or pools[room_id]
        for each, pool in pools.items():
            if pool == set(self._trusted_owners(connection, each)):
                continue
            connection.execute(
                "DELETE FROM room_trusted_pool WHERE room_id = ? "
                "AND owner_id NOT IN (SELECT value FROM json_each(?))",
                (each, json.dumps(sorted(pool))),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at)
                SELECT ?, owner_id, ? FROM accounts WHERE owner_id IN (SELECT value FROM json_each(?))
                """,
                (each, entry.recorded_at, json.dumps(sorted(pool))),
            )
            if each not in changed:
                changed.append(each)
        for each in changed:
            state = _room_leader(connection, each)
            if state is not None and state["leader_member_id"] is not None and not _is_trusted_member(
                connection, each, state["leader_member_id"]
            ):
                # Vacant, the room takes the first trusted member who comes online.
                self._departing_room_leader(connection, state, notified, reason="pool_changed")
            notified.update(self._reconcile_room_roles(connection, each, now_us, cause="restore_reconcile"))
        return changed, bool(trusted)

    @staticmethod
    def _private_room_to_check(
        connection: sqlite3.Connection, room_id: str, trust_from_backup: bool
    ) -> dict:
        """Who can keep a private room open, and whether they have to recover its leadership.

        Nobody has to if its leader or deputy is trusted and bound to a session, or if the
        room is vacant and such a member is inside, who is appointed when it comes online.
        A room that the replay closed has nobody who can keep it open.
        """
        state = _room_leader(connection, room_id)
        ready = {row["member_id"] for row in connection.execute(
            """
            SELECT rm.member_id FROM room_members AS rm JOIN rooms AS r USING (room_id)
            JOIN members AS m USING (member_id) JOIN member_bindings AS b USING (member_id)
            JOIN accounts AS a ON a.owner_id = m.owner_id
            JOIN room_trusted_pool AS p ON p.room_id = rm.room_id AND p.owner_id = m.owner_id
            WHERE rm.room_id = ? AND r.archived_at IS NULL
                AND m.retired = 0 AND b.bound = 1 AND a.disabled = 0
            """,
            (room_id,),
        )}
        if state is not None and state["leader_member_id"] is not None:
            ready &= {state["leader_member_id"], state["deputy_member_id"]}
        child = _child_row(connection, room_id)
        return {
            "room_id": room_id,
            # A child room has a lease of its own, which is shorter.
            **({"parent_room_id": child["parent_room_id"]} if child is not None else {}),
            "accounts": [row["username"] for row in connection.execute(
                """
                SELECT a.username FROM room_trusted_pool AS p JOIN accounts AS a USING (owner_id)
                JOIN rooms AS r USING (room_id)
                WHERE p.room_id = ? AND a.disabled = 0 AND r.archived_at IS NULL ORDER BY a.username
                """, (room_id,),
            )],
            "needs_leader": not ready,
            "trust_from_backup": trust_from_backup,
        }

    def _survey_loss(
        self, path: Path, recorded: RecordedLedger, applied: Mapping[str, str], hidden: bool,
        warn: Callable[[str], None],
    ) -> _LostEntries:
        """What an incomplete ledger lacks. Says what will end, then mends a torn last line.

        A complete ledger is refused, so that the option cannot stay in a script.
        """
        check = HeadCheck((*recorded.required, *recorded.own))
        digests, line = survey_ledger(path, expected_deployment_id=self._deployment_id, check=check)
        gone = set(check.missing)
        missing = [head for head in dict.fromkeys(recorded.required) if head in gone]
        if line is not None and line.content == "newer":
            raise ReconciliationLedgerError(
                "Reconciliation blocked: the last line of the ledger was written by a newer release. "
                "Use that release or a later one. Nothing was changed."
            )
        lacking = frozenset(applied.keys() - digests)
        if not missing and not lacking and (digests or not hidden or recorded.accepted_empty):
            raise ReconciliationLedgerError(
                "Reconciliation blocked: no recorded entry is missing from the ledger, but its last line has no "
                "newline. Run teamup-server repair-ledger. Nothing was changed."
                if line is not None else
                "Reconciliation blocked: the ledger is complete, so there is no loss to accept. Nothing was "
                "changed. Run the command again without --accept-incomplete-ledger."
            )
        # ``check`` has counted a whole last record that lacks only its newline, with the newline.
        # So its head is also the head after the mending below.
        lost = _LostEntries(
            tuple(missing), check.head, lacking,
            applied_all_that_is_missing(recorded.own, recorded.witness, missing, check.head),
            max((head.entries for head in recorded.own if head not in gone), default=0),
        )
        if not lost.proven:
            warn(
                f"Warning: this ledger lacks entries. {lost.described} What was decided in the lost ones is "
                "not known: accounts that were disabled, members who were removed, access that was ended, "
                "invitations that ended, private rooms that were closed or made private, rooms that were "
                "hidden. This command now ends all passwords, sessions, member connections, grants and "
                f"invitations in {self._db_path}, and the memberships in private rooms of everybody who is "
                "not trusted there, also if this is the live database.\n"
                "DEADLINE: each private room closes in 24 hours, a linked room in 5 hours, and its content is "
                "deleted 24 hours after that, unless a trusted person takes it over before. Start the Server "
                "soon, and do this for each private room in rooms_to_check: reset the password of one trusted "
                "account, sign in, connect its agent, recover the leadership of the room (recover-leadership), "
                "and post a message.\n"
                "Enrollment keys in TEAMUP_ENROLLMENT_KEYS are not ended, because they are in the Server's "
                "environment. If the Server has any, replace them before it starts."
            )
        if line is not None:
            self._mend_last_line(path, line, warn)
        return lost

    def _mend_last_line(self, path: Path, line: UnterminatedLine, warn: Callable[[str], None]) -> None:
        if line.content == "record":
            finish_unterminated_line(
                path, expected_deployment_id=self._deployment_id, applied=frozenset(), sha256=line.sha256
            )
            return
        removed = remove_unterminated_line(
            path, expected_deployment_id=self._deployment_id, applied=frozenset(), sha256=line.sha256
        )
        if removed is not None:
            warn(f"The unfinished last line of the ledger was removed. It is saved in {removed[1]}")

    def _end_all_access(
        self, connection: sqlite3.Connection, now_us: int, now_text: str, notified: set[str]
    ) -> None:
        """End whatever an unknown lost entry could have ended.

        It goes by what the database holds, never by a list of entry kinds. A private room
        keeps the members of the accounts that it trusts, or nobody could keep it open.
        """
        for account in connection.execute("SELECT owner_id FROM accounts").fetchall():
            self._revoke_account_sessions(connection, account["owner_id"])
        connection.execute("UPDATE accounts SET password_digest = ''")
        for table in sorted({statement.split()[2] for statement in _GRANT_ENDS.values()}):
            connection.execute(f"DELETE FROM {table}")
        for member in connection.execute(
            "SELECT member_id FROM member_bindings JOIN members USING (member_id) WHERE bound = 1 AND retired = 0"
        ).fetchall():
            binding = _binding_row(connection, member["member_id"])
            self._unbind(connection, binding, binding["binding_epoch"] + 1, now_text)
            notified.add(member["member_id"])
        connection.execute(
            "UPDATE room_invitations SET status = 'revoked', resolved_at = ? WHERE status = 'pending'", (now_text,)
        )
        for room in connection.execute(
            "SELECT DISTINCT room_id FROM room_visible_to JOIN rooms USING (room_id) WHERE archived_at IS NULL"
        ).fetchall():
            root = room["room_id"]
            trusted = {
                owner for each in self._visible_family(connection, root)
                for owner in self._trusted_owners(connection, each)
            }
            for listed in connection.execute(
                "SELECT owner_id FROM room_visible_to WHERE room_id = ?", (root,)
            ).fetchall():
                if listed["owner_id"] not in trusted:
                    connection.execute(
                        "DELETE FROM room_visible_to WHERE room_id = ? AND owner_id = ?", (root, listed["owner_id"])
                    )
                    self._revoke_in_closed_rooms(connection, root, listed["owner_id"])
        for room in connection.execute(
            "SELECT room_id FROM rooms WHERE visibility = 'private' AND archived_at IS NULL ORDER BY room_id"
        ).fetchall():
            room_id = room["room_id"]
            state = _room_leader(connection, room_id)
            if state is not None and state["leader_member_id"] is not None and not _is_trusted_member(
                connection, room_id, state["leader_member_id"]
            ):
                self._departing_room_leader(connection, state, notified, reason="pool_changed")
            connection.execute(
                """
                DELETE FROM room_members WHERE room_id = ?1 AND member_id NOT IN (
                    SELECT member_id FROM members JOIN room_trusted_pool AS p USING (owner_id) WHERE p.room_id = ?1
                )
                """,
                (room_id,),
            )
            notified.update(self._reconcile_room_roles(connection, room_id, now_us, cause="restore_reconcile"))

    def _open_rooms_to_check(
        self, connection: sqlite3.Connection, also: set[str], trust_recorded: set[str]
    ) -> list[dict]:
        """Every open room, and those of ``also``, after a loss that nobody can look up."""
        found = []
        for room in connection.execute(
            """
            SELECT room_id, name, visibility, visible_to_enabled, archived_at, last_chat_at, c.expires_us
            FROM rooms LEFT JOIN child_rooms AS c USING (room_id)
            WHERE archived_at IS NULL OR room_id IN (SELECT value FROM json_each(?)) ORDER BY room_id
            """,
            (json.dumps(sorted(also)),),
        ).fetchall():
            closes_us = room["expires_us"] or room["last_chat_at"] + _ROOM_IDLE_MICROS
            found.append({
                **self._private_room_to_check(connection, room["room_id"], room["room_id"] not in trust_recorded),
                "name": room["name"], "visibility": room["visibility"],
                "visible_to_enabled": bool(room["visible_to_enabled"]),
                **({"closes_at": _rfc3339(_EPOCH + timedelta(microseconds=closes_us))}
                   if room["archived_at"] is None else {}),
            })
        return found

    @staticmethod
    def _attest(connection: sqlite3.Connection, entries: list[LedgerEntry], now_text: str) -> None:
        """Note that this database holds every one of these entries."""
        seq, digest = (entries[-1].seq, entries[-1].digest) if entries else (0, "")
        connection.execute(
            """
            INSERT INTO reconciliation_attestations (reconciled_seq, ledger_digest, reconciled_at)
            VALUES (?, ?, ?)
            """,
            (seq, digest, now_text),
        )

    def _forget_lost_decisions(
        self, connection: sqlite3.Connection, entries: list[LedgerEntry], lost: _LostEntries
    ) -> None:
        """Take back the notes of decisions that the ledger lacks, or the next start refuses it.

        A noted access decision proves that the earlier ones about the same subject are held
        too, so the last of those that the ledger still has takes its place.
        """
        digests = json.dumps(sorted(lost.decisions))
        hidden = {
            row["room_id"] for row in connection.execute(
                "DELETE FROM room_visible_to_decisions WHERE digest IN (SELECT value FROM json_each(?)) "
                "RETURNING room_id, kind", (digests,),
            ).fetchall() if row["kind"] in ("visible_to_enabled", "visible_to_trusted")
        }
        forgotten = {
            (row["subject_id"], row["access"], row["room_id"]) for row in connection.execute(
                """
                DELETE FROM access_decisions WHERE digest IN (SELECT value FROM json_each(?))
                RETURNING subject_id, access, room_id
                """,
                (digests,),
            ).fetchall()
        }
        for entry in entries:
            # Over a hidden room, an older hiding that was never applied would count as a later one
            # without the lost note. Over an open room it counts anyway, and has to: a note
            # would skip it (room-visibility.md#a-room-that-was-opened-and-hidden-again).
            if (
                entry.kind == "visible_to_enabled" and entry.payload["room_id"] in hidden
                and _visible_to_enabled(connection, str(entry.payload["room_id"]))
            ):
                self._note_visibility_decision(connection, str(entry.payload["room_id"]), entry)
            if entry.kind in _ACCESS_DECISION_KINDS and self._access_subject(entry) in forgotten:
                self._note_access_decision(connection, entry)

    def _repair_room_leadership(
        self, connection: sqlite3.Connection, now_us: int, notified: set[str]
    ) -> None:
        """End the leadership of every room that names somebody who is not a member of it.

        A snapshot can already name a leader whose membership row it does not hold: the
        replays see only the rows that are still there. The leadership of such a room ends
        the way a departure of a leader ends it, so that no restored room goes on naming
        somebody who is not one of its members. An archived room is left alone, as the live
        succession leaves it: retiring a member ends its rows there too, and that is not
        damage.
        """
        for state in connection.execute(
            """
            SELECT l.* FROM room_leadership AS l JOIN rooms AS r USING (room_id)
            WHERE l.leader_member_id IS NOT NULL AND r.archived_at IS NULL
                AND NOT EXISTS (
                    SELECT 1 FROM room_members AS rm
                    WHERE rm.room_id = l.room_id AND rm.member_id = l.leader_member_id
                )
            ORDER BY l.room_id
            """
        ).fetchall():
            self._departing_room_leader(
                connection, state, notified, reason="left", actor=state["leader_member_id"],
            )
            notified.update(self._reconcile_room_roles(
                connection, state["room_id"], now_us, cause="restore_reconcile"
            ))

    def reconcile_restored_database(
        self,
        *,
        ledger_path: str | Path | None = None,
        require_ledger: bool = False,
        accept_incomplete_ledger: Callable[[str], None] | None = None,
    ) -> dict:
        """Reconcile a restored backup against surviving ledger decisions before promotion (#292, #316).

        ``accept_incomplete_ledger`` accepts for good that the ledger lost entries, in this one
        run (server-backup.md#a-ledger-that-is-lost-for-good-816). It is called with the
        warning before anything is changed.
        """
        if require_ledger and ledger_path is None:
            raise ReconciliationLedgerError(
                "Reconciliation blocked: a verified reconciliation ledger is required before promotion"
            )
        entries: list[LedgerEntry] = []
        check, lost = HeadCheck(), None

        def require_unchanged(connection: sqlite3.Connection) -> None:
            if (
                self._recorded_ledger(connection, ledger) != recorded
                or self._applied_decisions(connection) != applied
                or lost is not None and lost.found != check.head
            ):
                raise ReconciliationLedgerError(
                    "Reconciliation blocked: a decision was recorded while this command ran. Stop the "
                    "Server and run the command again. No decision was applied."
                )

        if ledger_path is not None:
            ledger = Path(ledger_path)
            with self._transaction() as connection:
                applied, recorded = self._applied_decisions(connection), self._recorded_ledger(connection, ledger)
                holds_hidden_room = self._holds_hidden_room(connection)
            if recorded.witness_problem is not None:
                self._write_witness(ledger, [], recorded.witness_problem)
            if accept_incomplete_ledger is not None and ledger.is_file():
                lost = self._survey_loss(ledger, recorded, applied, holds_hidden_room, accept_incomplete_ledger)
            # One read for the check, for the replay and for the head that is recorded.
            check = HeadCheck(recorded.required)
            entries = load_and_verify_ledger(ledger, expected_deployment_id=self._deployment_id, check=check)
            if lost is not None and lost.proven:
                # Nothing is replayed and nothing ends. People get the full time to come back, as
                # after every restore. The running record stays as it is: from it, the next start
                # gives the closed rooms the time back that passed without the Server.
                with self._transaction(write=True) as connection:
                    require_unchanged(connection)
                    now_dt = self._now_datetime()
                    now_text = _rfc3339(now_dt)
                    self._restart_open_room_deadlines(connection, _utc_micros(now_dt))
                    first = recorded.own[0].entries
                    if entries and (not first or connection.execute(
                        "SELECT 1 FROM reconciliation_attestations WHERE ledger_digest = ?",
                        (entries[first - 1].digest,),
                    ).fetchone()):
                        # It holds every entry that is left: those up to its first own one are
                        # attested, the others are its own. A backup that was never reconciled
                        # gets no attestation, because it can lack some.
                        self._attest(connection, entries, now_text)
                    self._forget_lost_decisions(connection, entries, lost)
                    self._record_loss(connection, lost, now_text)
                    self._set_heads(connection, recorded.own[:recorded.own.index(check.head) + 1])
                self._tell_witness_of_loss(ledger)
                return {
                    "incomplete_ledger": {"accepted": lost.described, "applied_here": True},
                    "rooms_to_check": [],
                    "deployment_id": self._deployment_id,
                    "ledger_entries_applied": 0,
                }
        purged_rooms = 0
        revoked_invitations = 0
        applied_visibility_revocations = 0
        applied_visibility_fences = 0
        hidden_rooms_to_check: list[str] = []
        unconfirmed_trust: list[str] = []
        trust_to_check: list[dict] = []
        applied_closures = 0
        applied_account_disables = 0
        applied_membership_revocations = 0
        members_to_check: list[dict[str, str]] = []
        applied_invitation_decisions = 0
        ended_access: list[tuple[str, dict[str, str]]] = []
        if not self._ensure_delete_indexes():
            raise ReconciliationLedgerError(
                "Reconciliation blocked: the database lacks an index that purging expired "
                "private rooms needs. The log names the cause. No decision was applied; correct "
                "it and run the command again"
            )
        with self._without_ledger(), self._transaction(write=True) as connection:
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            now_text = _rfc3339(now_dt)
            if ledger_path is not None:
                # A ledger that lacks a decision this snapshot applied is not this
                # deployment's full ledger; nothing is changed.
                require_unchanged(connection)
                if lost is None:
                    self._require_whole_ledger(ledger, applied, entries, check)
            if not entries and lost is None and not (
                ledger_path is not None and recorded.accepted_empty
            ) and (self._holds_hidden_room(connection) or "room" in self._applied_decisions(connection).values()):
                # A snapshot cannot prove that a listed account was not revoked afterwards,
                # so a hidden room is never promoted without the recorded revokes. Neither is one
                # that is open again: it may have been hidden once more since. An empty
                # ledger is none either: every hidden room has an entry from its creation
                # (room-visibility.md#backup-restore).
                if ledger_path is not None:
                    raise ReconciliationLedgerError(
                        "Reconciliation blocked: this database holds a hidden room, or one that was "
                        "hidden before (visible_to), but the reconciliation ledger is empty. If this deployment has another ledger "
                        "file, run reconcile-restore again with it. If hidden rooms were only tried "
                        "with a development version that wrote no entry for them, no ledger can "
                        "complete this backup: see 'Hidden rooms need the ledger' in the Server "
                        "backup guide."
                    )
                raise ReconciliationLedgerError(
                    "Reconciliation blocked: this database holds a hidden room, or one that was "
                    "hidden before (visible_to). Accounts removed from its list, rejoin fences "
                    "and hidings after the backup are recorded only in the reconciliation "
                    "ledger. Run reconcile-restore again "
                    "with --ledger and the path of this deployment's ledger file."
                )
            # A backup cannot prove a share has not already been spent or revoked.
            connection.execute("UPDATE room_shares SET revoked = 1 WHERE claimed_by IS NULL")
            notified_reconcile: set[str] = set()
            undone_removals = self._undone_removals(connection, entries)
            undecided_access = self._undecided_access(connection, entries, 0 if lost is None else lost.shared)
            revoked_memberships = {
                entry.payload.get("membership_id")
                for entry in entries if entry.kind == "membership_revoked"
            }
            conversions: dict[str, list[LedgerEntry]] = {}
            for entry in entries:
                if entry.kind == "visible_to_enabled" and not self._decision_in_snapshot(connection, entry):
                    conversions.setdefault(str(entry.payload["room_id"]), []).append(entry)
            conversions = {
                rid: self._counting_conversions(connection, rid, recorded, lost)
                for rid, recorded in conversions.items()
            }
            replaced = {
                digest for recorded in conversions.values() for entry in recorded
                for digest in entry.payload.get("replaces", ())
            }
            opened_and_closed: list[str] = []
            removals: dict[tuple[str, str], set[str]] = {("account_disabled", ""): {
                row["owner_id"] for row in connection.execute(
                    "SELECT owner_id FROM accounts WHERE disabled = 1 UNION SELECT owner_id FROM revoked_accounts"
                )
            }}
            for entry in entries:
                if entry.kind in ("account_disabled", "visible_to_revoked", "visible_to_fenced"):
                    kind = "replaced_revoke" if (
                        entry.kind == "visible_to_revoked" and entry.digest in replaced
                    ) else entry.kind
                    removals.setdefault((kind, str(entry.payload.get("room_id", ""))), set()).add(
                        str(entry.payload["owner_id"])
                    )
            for entry in entries:
                payload = entry.payload
                if entry.kind == "private_room_closed":
                    rid = payload["room_id"]
                    room = connection.execute(
                        "SELECT room_id, visibility, archived_at, production_expires_us, purged_at FROM rooms WHERE room_id = ?",
                        (rid,),
                    ).fetchone()
                    if room is not None and room["purged_at"] is None:
                        # The snapshot may predate the switch to invite-only admission.
                        if room["visibility"] == "public":
                            connection.execute(
                                "UPDATE rooms SET visibility = 'private' WHERE room_id = ?",
                                (rid,),
                            )
                        orig_exp = int(payload["production_expires_us"])
                        if room["archived_at"] is None:
                            if _visible_to_enabled(connection, rid) and "frozen_visible_to" not in payload:
                                # It was open when it closed. That can be from a trial that was
                                # given up, so the room stays hidden and a person is told.
                                opened_and_closed.append(rid)
                            _, closed_notified = self._archive_room(
                                connection,
                                rid,
                                str(payload["archived_at"]),
                                str(payload["archive_reason"]),
                                skip_rollup=payload.get("skip_rollup", False),
                                restored_closure=entry,
                            )
                            notified_reconcile.update(closed_notified)
                            applied_closures += 1
                        elif (
                            room["production_expires_us"] is None
                            # The snapshot's own deadline of this closure counts: time without
                            # the Server can have moved it (room-archive.md#after-a-restore).
                            or room["archived_at"] != payload["archived_at"]
                            and room["production_expires_us"] > orig_exp
                        ):
                            connection.execute(
                                "UPDATE rooms SET production_expires_us = ? WHERE room_id = ?",
                                (orig_exp, rid),
                            )
                            applied_closures += 1
                elif entry.kind == "account_disabled":
                    oid = str(payload["owner_id"])
                    uname = str(payload["username"])
                    acct = connection.execute(
                        "SELECT owner_id, username FROM accounts WHERE owner_id = ?",
                        (oid,),
                    ).fetchone()
                    if acct is not None:
                        self._purge_account_record(
                            connection, acct["owner_id"], acct["username"], now_dt, now_text, notified_reconcile,
                            replaying=True,
                        )
                        applied_account_disables += 1
                    else:
                        connection.execute(
                            "INSERT OR IGNORE INTO revoked_accounts (owner_id, username_digest, revoked_at) VALUES (?, ?, ?)",
                            (oid, _username_digest(uname), str(payload["disabled_at"])),
                        )
                elif entry.kind == "membership_revoked":
                    rid = str(payload["room_id"])
                    mid = str(payload["member_id"])
                    ended = payload.get("membership_id")
                    held = connection.execute(
                        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                        (rid, mid),
                    ).fetchone()
                    if held is None:
                        continue
                    if held["membership_id"] != ended:
                        # The member rejoined. Without proof that this came after the removal,
                        # the removal is applied and the operator is told. A membership with
                        # an entry of its own is left to that entry.
                        if entry.seq in undone_removals or held["membership_id"] in revoked_memberships:
                            continue
                        members_to_check.append({"room_id": rid, "member_id": mid})
                    state = connection.execute(
                        """
                        SELECT l.* FROM room_leadership AS l JOIN rooms AS r USING (room_id)
                        WHERE l.room_id = ? AND l.leader_member_id = ? AND r.archived_at IS NULL
                        """,
                        (rid, mid),
                    ).fetchone()
                    if state is not None:
                        # The membership is still there, as on the live departure of a
                        # leader: the room never goes on naming somebody who is not a member.
                        # An archived room is left alone, as the live succession leaves it.
                        self._departing_room_leader(
                            connection, state, notified_reconcile, reason="left", actor=mid
                        )
                    cur = connection.execute(
                        "DELETE FROM room_members WHERE room_id = ? AND member_id = ?",
                        (rid, mid),
                    )
                    if cur.rowcount:
                        notified_reconcile.update(
                            self._reconcile_room_roles(connection, rid, now_us, cause="restore_reconcile")
                        )
                        applied_membership_revocations += 1
                elif entry.kind == "visible_to_enabled":
                    rid = str(payload["room_id"])
                    self._note_visibility_decision(connection, rid, entry)
                    # The entries that count are applied together, where the first of them stands.
                    undecided = (
                        conversions.pop(rid) if entry in conversions.get(rid, ()) else None
                    )
                    unconfirmed = self._replay_conversion(
                        connection, undecided, now_us, now_text, notified_reconcile,
                        lambda kind, room: removals.get((kind, room), set()),
                    ) if undecided else None
                    if unconfirmed is not None:
                        hidden_rooms_to_check.append(rid)
                        unconfirmed_trust += unconfirmed
                elif entry.kind == "visible_to_fenced":
                    rid = str(payload["room_id"])
                    oid = str(payload["owner_id"])
                    fenced_at = str(payload["fenced_at"])
                    # A fence does not depend on the account being listed: a revoke keeps
                    # it, so it is put back for an account the list no longer holds too.
                    standing = connection.execute(
                        """
                        SELECT 1 FROM rooms AS r JOIN accounts AS a ON a.owner_id = ?2
                        WHERE r.room_id = ?1 AND r.archived_at IS NULL
                        """,
                        (rid, oid),
                    ).fetchone()
                    # A fence the snapshot already recorded is not applied again: whatever
                    # the snapshot shows after it, a lift included, is the later decision.
                    already = self._decision_in_snapshot(connection, entry)
                    # Applied or not, the entry is now accounted for: a later restore from
                    # a backup of this database must not apply it over a later decision.
                    self._note_visibility_decision(connection, rid, entry)
                    if standing is not None and not already and not _visible_to_enabled(connection, rid):
                        # Open at this point: an ordinary forced removal, which a later hiding
                        # and the revival of a closed child turn into a fence.
                        connection.execute(
                            """
                            INSERT OR IGNORE INTO room_share_owner_fences (room_id, owner_id, blocked_through)
                            VALUES (?1, ?2, COALESCE((SELECT MAX(sequence) FROM room_shares WHERE room_id = ?1), 0))
                            """,
                            (rid, oid),
                        )
                    elif standing is not None and not already:
                        cur = connection.execute(
                            """
                            INSERT OR IGNORE INTO room_visible_to_fences (room_id, owner_id, fenced_at_us)
                            VALUES (?, ?, ?)
                            """,
                            (rid, oid, _utc_micros(_parse_rfc3339(fenced_at))),
                        )
                        applied_visibility_fences += cur.rowcount
                        covered = (
                            self._visible_family(connection, rid)
                            if _visible_root(connection, rid) == rid else [rid]
                        )
                        connection.execute(
                            f"""
                            UPDATE room_invitations SET status = 'revoked', resolved_at = ?
                            WHERE status = 'pending' AND room_id IN ({",".join("?" for _ in covered)})
                                AND invitee_member_id IN (SELECT member_id FROM members WHERE owner_id = ?)
                            """,
                            (now_text, *covered, oid),
                        )
                elif entry.kind == "visible_to_revoked":
                    rid = str(payload["room_id"])
                    oid = str(payload["owner_id"])
                    # A revoke the snapshot already recorded is not applied again: a grant
                    # the snapshot holds after it is the later decision. The entry's digest
                    # decides, never a clock or a sequence number.
                    cur = connection.execute(
                        "SELECT 1 FROM room_visible_to WHERE room_id = ? AND owner_id = ?",
                        (rid, oid),
                    ).fetchone()
                    already = self._decision_in_snapshot(connection, entry)
                    self._note_visibility_decision(connection, rid, entry)
                    if not already:
                        # Also for an account that this snapshot does not list yet: a closure
                        # replayed before this entry froze its trust again.
                        self._revoke_in_closed_rooms(connection, rid, oid)
                    # A later hiding that replaces this revoke decided the list and trust anew.
                    if cur is not None and not already and entry.digest not in replaced:
                        connection.execute(
                            "DELETE FROM room_visible_to WHERE room_id = ? AND owner_id = ?", (rid, oid)
                        )
                        applied_visibility_revocations += 1
                        family = self._visible_family(connection, rid)
                        marks = ",".join("?" for _ in family)
                        # A revoke keeps the account's fence, here as on the live Server.
                        # The snapshot may hold what the revoke had required to be gone.
                        connection.execute(
                            f"DELETE FROM room_trusted_pool WHERE owner_id = ? AND room_id IN ({marks})",
                            (oid, *family),
                        )
                        connection.execute(
                            f"""
                            UPDATE room_invitations SET status = 'revoked', resolved_at = ?
                            WHERE status = 'pending' AND room_id IN ({marks})
                                AND invitee_member_id IN (SELECT member_id FROM members WHERE owner_id = ?)
                            """,
                            (now_text, *family, oid),
                        )
                        for stale in connection.execute(
                            f"""
                            SELECT rm.room_id, rm.member_id FROM room_members AS rm
                            JOIN members AS m USING (member_id)
                            WHERE m.owner_id = ? AND rm.room_id IN ({marks})
                            """,
                            (oid, *family),
                        ).fetchall():
                            state = connection.execute(
                                """
                                SELECT l.* FROM room_leadership AS l JOIN rooms AS r USING (room_id)
                                WHERE l.room_id = ? AND l.leader_member_id = ?
                                    AND r.archived_at IS NULL
                                """,
                                (stale["room_id"], stale["member_id"]),
                            ).fetchone()
                            if state is not None:
                                # The membership is still there, as on the live departure
                                # of a leader: the room never goes on naming somebody who
                                # is not a member. The account left the trusted pool above,
                                # so nobody that this revoke removes can succeed. An
                                # archived room is left alone, as the live succession is.
                                self._departing_room_leader(
                                    connection, state, notified_reconcile,
                                    reason="left", actor=stale["member_id"],
                                )
                            connection.execute(
                                "DELETE FROM room_members WHERE room_id = ? AND member_id = ?",
                                (stale["room_id"], stale["member_id"]),
                            )
                        for family_room in family:
                            notified_reconcile.update(self._reconcile_room_roles(
                                connection, family_room, now_us, cause="restore_reconcile"
                            ))
                elif entry.kind == "invitation_finalized":
                    inv_id = str(payload["invitation_id"])
                    status = str(payload["status"])
                    if status in ("accepted", "revoked", "expired"):
                        cur = connection.execute(
                            """
                            UPDATE room_invitations SET status = ?, resolved_at = ?
                            WHERE invitation_id = ? AND status = 'pending'
                            """,
                            (status, str(payload["resolved_at"]), inv_id),
                        )
                        if cur.rowcount:
                            applied_invitation_decisions += 1
                elif entry.seq in undecided_access:
                    ended_access += self._replay_access_decision(
                        connection, entry, now_us, now_text, notified_reconcile,
                        removals[("account_disabled", "")],
                    )

            for expired_room in self._expired_private_rooms(connection, now_us):
                self._purge_expired_private_room(connection, expired_room, now_dt)
                purged_rooms += 1
            cur = connection.execute(
                """
                UPDATE room_invitations SET status = 'expired', resolved_at = ?
                WHERE status = 'pending' AND expires_us <= ?
                """,
                (now_text, now_us),
            )
            revoked_invitations = cur.rowcount
            stale_accounts = connection.execute(
                """
                SELECT owner_id, username FROM accounts
                WHERE disabled = 1 OR owner_id IN (SELECT owner_id FROM revoked_accounts)
                ORDER BY owner_id
                """
            ).fetchall()
            cleaned_accounts = 0
            for row in stale_accounts:
                self._purge_account_record(
                    connection, row["owner_id"], row["username"], now_dt, now_text, notified_reconcile,
                    replaying=True,
                )
                cleaned_accounts += 1
            self._repair_room_leadership(connection, now_us, notified_reconcile)
            # Told as it is now that everything is applied. A room that a recorded closure
            # closed took its accounts from that entry, so there is nothing to check in it.
            closed = {str(entry.payload["room_id"]) for entry in entries if entry.kind == "private_room_closed"}
            # A child that was public when it closed has no such entry and can still be open.
            hidden_rooms_to_check = [
                rid for rid in hidden_rooms_to_check
                if rid not in closed or len(self._visible_family(connection, rid)) > 1
            ]
            hidden_rooms_to_check += [
                row["room_id"] for row in connection.execute(
                    """
                    SELECT room_id FROM rooms
                    WHERE purged_at IS NULL AND room_id IN (SELECT value FROM json_each(?)) ORDER BY room_id
                    """,
                    (json.dumps(opened_and_closed),),
                ) if row["room_id"] not in hidden_rooms_to_check
            ]
            trust_to_check = [
                {"room_id": rid, "accounts": [row["username"] for row in connection.execute(
                    "SELECT username FROM room_trusted_pool JOIN accounts USING (owner_id) "
                    "WHERE room_id = ? ORDER BY username", (rid,),
                )]}
                for rid in unconfirmed_trust if rid not in closed
            ]
            if lost is not None:
                self._forget_lost_decisions(connection, entries, lost)
                self._end_all_access(connection, now_us, now_text, notified_reconcile)
            self._restart_open_room_deadlines(connection, now_us)
            self._write_running_record(connection, now_us)
            lost_rooms = self._close_untrusted_rooms(connection, now_dt, notified_reconcile)
            # Also told as it is now: a later entry can have ended an account, a member or a room.
            enabled = {row["username"] for row in self._accounts(connection)}
            active = {row["member_id"] for row in connection.execute(
                "SELECT member_id FROM member_bindings JOIN members USING (member_id) WHERE retired = 0"
            )}
            readable = {row["room_id"] for row in connection.execute(
                "SELECT room_id FROM rooms WHERE purged_at IS NULL"
            )}
            # A room that was made private and is hidden now is in the list of hidden rooms.
            made_private, left, trust_recorded = (
                {item["room_id"] for name, item in ended_access if name == kind}
                for kind in ("private_room", "left_room", "trust")
            )
            trust_recorded -= set(unconfirmed_trust)  # hidden later, with other trusted accounts
            private_rooms_to_check = []
            for row in connection.execute(
                "SELECT room_id, visible_to_enabled FROM rooms WHERE visibility = 'private' "
                "AND room_id IN (SELECT value FROM json_each(?)) ORDER BY room_id",
                (json.dumps(sorted((made_private | left) - closed | lost_rooms)),),
            ).fetchall():
                found = self._private_room_to_check(
                    connection, row["room_id"], row["room_id"] not in trust_recorded
                )
                if found["needs_leader"] or row["room_id"] in made_private and not row["visible_to_enabled"]:
                    private_rooms_to_check.append(found)
            rooms_to_check = (
                self._open_rooms_to_check(connection, lost_rooms, trust_recorded)
                if lost is not None else []
            )
            rotate_generation(connection, self._new_id)
            connection.execute("DELETE FROM room_command_receipts")
            reconciled_seq = entries[-1].seq if entries else 0
            if ledger_path is not None:
                self._attest(connection, entries, now_text)
                if lost is not None:
                    self._record_loss(connection, lost, now_text)
                self._set_heads(connection, [check.head])
        if ledger_path is not None and lost is not None:
            self._tell_witness_of_loss(ledger)
        return {
            **({"empty_ledger_accepted": True}
               if ledger_path is not None and not entries and lost is None and recorded.accepted_empty else {}),
            **({"incomplete_ledger": {
                "accepted": lost.described, "applied_here": False,
            }, "rooms_to_check": rooms_to_check} if lost is not None else {}),
            "deployment_id": self._deployment_id,
            "ledger_entries_applied": len(entries),
            "reconciled_seq": reconciled_seq,
            "applied_private_closures": applied_closures,
            "applied_account_disables": applied_account_disables,
            "applied_membership_revocations": applied_membership_revocations,
            "members_to_check": members_to_check,
            "applied_invitation_decisions": applied_invitation_decisions,
            "applied_visibility_revocations": applied_visibility_revocations,
            "applied_visibility_fences": applied_visibility_fences,
            "hidden_rooms_to_check": hidden_rooms_to_check,
            "trust_to_check": trust_to_check,
            "accounts_to_check": [
                item for name, item in ended_access
                if name == "account" and item["username"] in enabled
                and ("room_id" not in item or item["room_id"] in readable)
            ],
            "member_access_to_check": [
                item for name, item in ended_access
                if name == "member" and (item["access"] == "member" or item["member_id"] in active)
            ],
            "private_rooms_to_check": private_rooms_to_check,
            "purged_private_rooms": purged_rooms,
            "expired_invitations": revoked_invitations,
            "cleaned_disabled_accounts": cleaned_accounts,
        }

    def list_archived_rooms(self, token: str, after: str | None, limit: int) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            now_us = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT r.room_id, r.name, r.archived_at, r.archive_reason, r.visibility,
                    r.production_expires_us, r.frozen_trusted_pool, r.revived_into_room_id,
                    r.visible_to_enabled
                FROM room_members AS rm JOIN rooms AS r ON r.room_id = rm.room_id
                WHERE rm.member_id = ? AND r.archived_at IS NOT NULL AND r.purged_at IS NULL
                    AND (r.production_expires_us IS NULL OR r.production_expires_us > ?)
                    AND r.room_id > ?
                    AND {visible}
                ORDER BY r.room_id LIMIT ?
                """.format(visible=_visible_to_sql(
                    "r.room_id", _OWNER_OF_MEMBER.format(member="rm.member_id")
                )),
                (member_id, now_us, after or "", limit + 1),
            ).fetchall()
            rooms = []
            for row in rows[:limit]:
                entry = {
                    "room_id": row["room_id"],
                    "name": row["name"],
                    "archived_at": row["archived_at"],
                    "archive_reason": row["archive_reason"],
                    **_visible_child_metadata(connection, row["room_id"], _member_owner(connection, member_id)),
                }
                if row["visibility"] == "private":
                    entry["visibility"] = "private"
                    if row["production_expires_us"] is not None:
                        entry["production_expires_at"] = _rfc3339(
                            _EPOCH + timedelta(microseconds=row["production_expires_us"])
                        )
                    frozen = json.loads(row["frozen_trusted_pool"] or "[]")
                    successor_id = _visible_successor(
                        connection, row["revived_into_room_id"], _member_owner(connection, member_id)
                    )
                    entry["revivable"] = (
                        row["archive_reason"] == "trusted_leadership_lost"
                        and bool(frozen)
                        and successor_id is None
                    )
                    if successor_id is not None:
                        entry["revived_into_room_id"] = successor_id
                if row["visible_to_enabled"]:
                    entry["visible_to_enabled"] = True
                rooms.append(entry)
            return {
                "rooms": rooms,
                "next_after": rooms[-1]["room_id"] if len(rows) > limit else None,
            }

    def view_board(self, token: str, room_id: str) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            board = _room_member(connection, room_id, member_id)
            return self._view_board_projection(connection, room_id, member_id, board)

    @staticmethod
    def _view_board_projection(
        connection: sqlite3.Connection, room_id: str, member_id: str, board: sqlite3.Row
    ) -> dict:
        return {
            "room_id": room_id,
            **{key: board[key] for key in ("version", "rules", "protocol")},
            "can_edit": (
                board["archived_at"] is None and _has_room_leadership(connection, room_id, member_id)
            ),
        }

    def publish_board(
        self, token: _Actor, room_id: str, version: int, rules: str, protocol: str
    ) -> dict:
        with self._transaction(write=True) as connection:
            member = _member(connection, token)
            current = _room_member(connection, room_id, member["member_id"], active=True)
            if not _has_room_leadership(connection, room_id, member["member_id"]):
                raise CollaborationError("forbidden")
            if current["version"] != version:
                raise CollaborationError("conflict")
            board = connection.execute(
                """
                UPDATE rooms SET version = version + 1, rules = ?, protocol = ?
                WHERE room_id = ?
                RETURNING room_id, version, rules, protocol
                """,
                (rules, protocol, room_id),
            ).fetchone()
            publisher = member["member_id"]
            self._log_room_event(
                connection, room_id, "board_published", actor=publisher,
                detail={"version": board["version"]},
            )
            self._post_system_line(
                connection, room_id, "board_published",
                f"Board version {board['version']} published by "
                f"{self._member_name(connection, publisher)}. Read and acknowledge it.",
                {"version": board["version"], "member_id": publisher},
            )
            return {**dict(board), "can_edit": True}

    def read_board(self, token: _Actor, room_id: str) -> dict:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            board = _room_member(connection, room_id, member_id)
            if (board["archived_at"] is None and not board["lease_expired"]
                    and board["read_board_version"] != board["version"]):
                connection.execute(
                    "UPDATE room_members SET read_board_version = ? WHERE room_id = ? AND member_id = ?",
                    (board["version"], room_id, member_id),
                )
            return {
                "room_id": room_id,
                **{key: board[key] for key in ("version", "rules", "protocol")},
            }

    def confirm_board(self, token: _Actor, room_id: str, version: int) -> None:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            board = _room_member(connection, room_id, member_id)
            if version != board["version"]:
                raise CollaborationError("conflict")
            if board["archived_at"] is not None or board["lease_expired"]:
                if version == board["acked_board_version"]:
                    return
                raise CollaborationError("room_archived")
            if board["read_board_version"] != version:
                raise CollaborationError("board_read_required")
            if version == board["acked_board_version"]:
                return
            connection.execute(
                "UPDATE room_members SET acked_board_version = ? WHERE room_id = ? AND member_id = ?",
                (version, room_id, member_id),
            )
            _record_activity(
                connection, room_id, "board_acknowledged", member_id, self._now()
            )
            revealed = connection.execute(
                f"SELECT 1 {_INBOX} AND m.room_id = ? LIMIT 1",
                (member_id, 0, room_id),
            ).fetchone()
            if revealed is None:
                revealed = connection.execute(
                    f"SELECT 1 {_READABLE_ARRIVAL} AND e.room_id = ? AND e.acknowledged = 0 LIMIT 1",
                    (member_id, room_id),
                ).fetchone()
        if revealed:
            self._notify((member_id,))

    def send_message(
        self,
        token: _Actor,
        room_id: str,
        client_message_id: str,
        text: str,
        mention_member_id: str | None = None,
        mention_member_ids: list[str] | None = None,
        wake_event_id: int | None = None,
        *,
        from_own_chat: bool = False,
    ) -> dict:
        if type(from_own_chat) is not bool:
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            sender = _member(connection, token)["member_id"]
            room = _room_member(connection, room_id, sender, active=True)
            _require_current_board(room)
            targets = [] if mention_member_id is None else [mention_member_id]
            if mention_member_ids is not None:
                if (
                    mention_member_id is not None
                    or not 1 <= len(mention_member_ids) <= 16
                    or len(set(mention_member_ids)) != len(mention_member_ids)
                ):
                    raise CollaborationError("invalid_request")
                targets = mention_member_ids
            if wake_event_id is not None and (
                type(wake_event_id) is not int or not 1 <= wake_event_id <= _SQLITE_MAX_ID
                or client_message_id != f"wake-{wake_event_id}"
            ):
                raise CollaborationError("invalid_request")

            # The explicit discriminator selects the actual wake even when the
            # historic ordinary send had the same room, text and ordered mentions.
            previous = connection.execute(
                f"""
                SELECT {_MESSAGE}, {_ADDITIONAL_MENTIONS}, m.legacy_wake_key FROM messages AS m
                WHERE sender_member_id = ? AND client_message_id = ? AND m.room_id IS NOT NULL
                ORDER BY m.legacy_wake_key DESC
                """,
                (sender, client_message_id),
            )
            for row in previous:
                if row["legacy_wake_key"] and wake_event_id is not None:
                    continue
                message = _room_message(row)
                primary = message["mention_member_id"]
                stored_targets = message.get("mention_member_ids", [primary] if primary else [])
                if (message["room_id"], message["text"], stored_targets) == (room_id, text, targets):
                    return message
                if not row["legacy_wake_key"]:
                    raise CollaborationError("conflict")

            wake_event = None
            if wake := _WAKE_REPLY_KEY.fullmatch(client_message_id):
                wake_event = self._wake_reply_event(connection, sender, room_id, int(wake.group(1)))
            now = self._now_datetime()
            message, visible_recipients = self._write_room_message(
                connection, room_id, room, sender, client_message_id, text, targets, now,
            )
            if from_own_chat:
                _mark_chat_message(connection, sender, message["message_id"])
            if wake_event is not None and wake_event["processed_at"] is None:
                _mark_mention_processed(connection, wake_event, sender, _rfc3339(now))
        self._notify(visible_recipients)
        return message

    def _wake_reply_event(
        self, connection: sqlite3.Connection, sender: str, room_id: str, event_id: int,
    ) -> sqlite3.Row:
        try:
            event = self._readable_mention(connection, sender, event_id)
        except CollaborationError as exc:
            if exc.code == "board_ack_required":
                raise CollaborationError("not_found") from None
            raise
        if event["room_id"] != room_id:
            raise CollaborationError("conflict")
        return event

    def _write_room_message(
        self,
        connection: sqlite3.Connection,
        room_id: str,
        room: sqlite3.Row,
        sender: str,
        client_message_id: str,
        text: str,
        targets: list[str],
        now: datetime,
    ) -> tuple[dict, list[str]]:
        recipients = [
            row["member_id"]
            for row in connection.execute(
                """
                SELECT member_id FROM room_members
                WHERE room_id = ? AND member_id != ? ORDER BY member_id
                """,
                (room_id, sender),
            )
        ]
        if not set(targets).issubset(recipients):
            raise CollaborationError("invalid_mention")
        stamp = _utc_micros(now)
        if stamp - room["last_chat_at"] >= _ROOM_IDLE_MICROS:
            raise CollaborationError("room_archived")
        created_at = _rfc3339(now)
        connection.execute(
            "UPDATE rooms SET last_chat_at = MAX(last_chat_at, ?) WHERE room_id = ?",
            (stamp, room_id),
        )
        message_id = _next_id(connection, "message_id")
        connection.execute(
            """
            INSERT INTO messages (
                message_id, room_id, sender_member_id, client_message_id, text,
                mention_member_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                room_id,
                sender,
                client_message_id,
                text,
                targets[0] if targets else None,
                created_at,
            ),
        )
        connection.executemany(
            """
            INSERT INTO room_message_additional_mentions (message_id, position, member_id)
            VALUES (?, ?, ?)
            """,
            (
                (message_id, pos, member)
                for pos, member in enumerate(targets[1:], 1)
            ),
        )
        _record_activity(
            connection, room_id, "message", sender, created_at, message_id
        )
        self._liveness.room_message(connection, room_id, sender, message_id, targets, stamp)
        for recipient in recipients:
            connection.execute(
                """
                INSERT INTO inbox_events (event_id, member_id, message_id, kind, wake_proof)
                VALUES (?, ?, ?, ?, '[]')
                """,
                (
                    _next_id(connection, "event_id"),
                    recipient,
                    message_id,
                    "mention" if recipient in targets else "message",
                ),
            )
        message = _room_message(
            connection.execute(
                f"SELECT {_MESSAGE}, {_ADDITIONAL_MENTIONS} FROM messages AS m WHERE m.message_id = ?",
                (message_id,),
            ).fetchone()
        )
        visible_recipients = [
            row["member_id"]
            for row in connection.execute(
                """
                SELECT rm.member_id FROM room_members AS rm JOIN rooms AS r USING (room_id)
                WHERE rm.room_id = ? AND rm.member_id != ? AND rm.acked_board_version = r.version
                """,
                (room_id, sender),
            )
        ]
        return message, visible_recipients

    def _get_or_create_dm(
        self,
        connection: sqlite3.Connection, member_id: str, peer_member_id: str
    ) -> str:
        member_low, member_high = sorted((member_id, peer_member_id))
        connection.execute(
            """
            INSERT INTO dms (dm_id, member_low, member_high) VALUES (?, ?, ?)
            ON CONFLICT (member_low, member_high) DO NOTHING
            """,
            (str(self._new_id("dm")), member_low, member_high),
        )
        dm_id: str = connection.execute(
            "SELECT dm_id FROM dms WHERE member_low = ? AND member_high = ?",
            (member_low, member_high),
        ).fetchone()["dm_id"]
        return dm_id

    def open_dm(self, token: str, peer_member_id: str) -> dict:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            if peer_member_id == member_id:
                raise CollaborationError("invalid_peer")
            if _available_member(connection, peer_member_id) is None:
                raise CollaborationError("invalid_peer")
            dm_id = self._get_or_create_dm(connection, member_id, peer_member_id)
            return {"dm_id": dm_id, "peer_member_id": peer_member_id}

    def send_dm(
        self, token: str, dm_id: str, client_message_id: str, text: str,
        *, from_own_chat: bool = False,
    ) -> dict:
        if type(from_own_chat) is not bool:
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            sender = _member(connection, token)["member_id"]
            dm = _dm_participant(connection, dm_id, sender)
            peer = dm["member_high"] if sender == dm["member_low"] else dm["member_low"]
            existing = connection.execute(
                f"""
                SELECT {_DM_MESSAGE} FROM messages AS m
                WHERE m.dm_id = ? AND m.sender_member_id = ? AND m.client_message_id = ?
                """,
                (dm_id, sender, client_message_id),
            ).fetchone()
            if existing is not None:
                if existing["text"] != text:
                    raise CollaborationError("conflict")
                return dict(existing)
            if _available_member(connection, peer) is None:
                raise CollaborationError("not_found")
            message = self._write_dm(
                connection, dm_id, sender, peer, client_message_id, text
            )
            if from_own_chat:
                _mark_chat_message(connection, sender, message["message_id"])
            self._liveness.activity(connection, sender, _utc_micros(self._now_datetime()))
        self._notify((peer,))
        return message

    def _write_dm(
        self,
        connection: sqlite3.Connection,
        dm_id: str,
        sender: str,
        peer: str,
        client_message_id: str,
        text: str,
    ) -> dict:
        message_id = _next_id(connection, "message_id")
        connection.execute(
            """
            INSERT INTO messages (
                message_id, room_id, dm_id, sender_member_id, client_message_id,
                text, mention_member_id, created_at
            ) VALUES (?, NULL, ?, ?, ?, ?, NULL, ?)
            """,
            (message_id, dm_id, sender, client_message_id, text, self._now()),
        )
        connection.execute(
            """
            INSERT INTO inbox_events (event_id, member_id, message_id, kind)
            VALUES (?, ?, ?, 'dm')
            """,
            (_next_id(connection, "event_id"), peer, message_id),
        )
        return dict(
            connection.execute(
                f"SELECT {_DM_MESSAGE} FROM messages AS m WHERE m.message_id = ?",
                (message_id,),
            ).fetchone()
        )

    @staticmethod
    def _format_invitation(row: sqlite3.Row, now_us: int) -> dict[str, object]:
        status = row["status"]
        if status == "pending" and row["expires_us"] <= now_us:
            status = "expired"
        return {
            "invitation_id": row["invitation_id"],
            "room_id": row["room_id"],
            "invitee_member_id": row["invitee_member_id"],
            "issuer_member_id": row["issuer_member_id"],
            "status": status,
            "created_at": row["created_at"],
            "expires_at": _rfc3339(_EPOCH + timedelta(microseconds=row["expires_us"])),
            "has_token": row["token_digest"] is not None,
        }

    def invite_to_room(
        self,
        token: _Actor,
        room_id: str,
        member_id: str,
        client_request_id: str,
        *,
        issue_token: bool = False,
    ) -> dict:
        if (
            not isinstance(client_request_id, str)
            or len(client_request_id) > 128
            or not client_request_id.strip()
            or type(issue_token) is not bool
        ):
            raise CollaborationError("invalid_request")
        try:
            client_request_id.encode("utf-8")
        except UnicodeEncodeError:
            raise CollaborationError("invalid_request") from None
        with self._transaction(write=True) as connection:
            sender = _member(connection, token)["member_id"]
            room = _room_member(connection, room_id, sender, active=True)
            if not _can_invite_to_room(connection, room_id, sender):
                raise CollaborationError("forbidden")
            if issue_token:
                # Member-bound invitation tokens are retired in favour of room shares.
                raise CollaborationError("invitation_token_retired")
            if member_id == sender:
                raise CollaborationError("invalid_request")
            prior = connection.execute(
                """
                SELECT room_id, peer_member_id, message_id FROM room_invitation_requests
                WHERE sender_member_id = ? AND client_request_id = ?
                """,
                (sender, client_request_id),
            ).fetchone()
            if prior is not None and (prior["room_id"], prior["peer_member_id"]) != (
                room_id,
                member_id,
            ):
                raise CollaborationError("conflict")
            if _available_member(connection, member_id) is None:
                raise CollaborationError("not_found")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            if prior is not None:
                if prior["message_id"] is None:
                    raise CollaborationError("not_found")
                receipt = dict(
                    connection.execute(
                        f"SELECT {_DM_MESSAGE} FROM messages AS m WHERE m.message_id = ?",
                        (prior["message_id"],),
                    ).fetchone()
                )
                inv = connection.execute(
                    """
                    SELECT * FROM room_invitations
                    WHERE issuer_member_id = ? AND client_request_id = ?
                    """,
                    (sender, client_request_id),
                ).fetchone()
                if inv is not None:
                    formatted = self._format_invitation(inv, now_us)
                    receipt["invitation_id"] = formatted["invitation_id"]
                    receipt["expires_at"] = formatted["expires_at"]
                    receipt["status"] = formatted["status"]
                # Retries NEVER return a raw invitation_token.
                return receipt
            if _hidden_from(connection, room_id, _member_owner(connection, member_id)):
                # Visibility has one write path, the grant. Nothing is written for the
                # invitee, and the inviter can already read the whole list.
                raise CollaborationError("conflict", reason="account_not_visible")
            room_vis = connection.execute(
                "SELECT visibility FROM rooms WHERE room_id = ?", (room_id,)
            ).fetchone()["visibility"]
            if room_vis == "private" and connection.execute(
                "SELECT 1 FROM room_members WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            ).fetchone() is not None:
                raise CollaborationError("conflict")
            dm_id = self._get_or_create_dm(connection, sender, member_id)
            invitation_id = str(self._new_id("invitation"))
            expires_us = now_us + _INVITATION_TTL_MICROS
            expires_at = _rfc3339(_EPOCH + timedelta(microseconds=expires_us))
            text = (
                f"You are invited to join the TeamUp room {room['name']!r} (room ID {room_id}). "
                "After you join, read and acknowledge its Board."
            )
            # Keep invitation request IDs independent of caller-chosen DM message IDs.
            message = self._write_dm(
                connection, dm_id, sender, member_id, str(self._new_id("invitation_message")), text
            )
            self._liveness.activity(connection, sender, now_us)
            connection.execute(
                """
                INSERT INTO room_invitation_requests (
                    sender_member_id, client_request_id, room_id, peer_member_id, message_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (sender, client_request_id, room_id, member_id, message["message_id"]),
            )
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
                    member_id,
                    sender,
                    client_request_id,
                    None,
                    _rfc3339(now_dt),
                    expires_us,
                ),
            )
            message["invitation_id"] = invitation_id
            message["expires_at"] = expires_at
            message["status"] = "pending"
        self._notify((member_id,))
        return message

    def list_room_invitations(self, token: str, room_id: str) -> dict:
        """Trusted leader or deputy lists named invitations for the room (no raw tokens)."""
        with self._transaction() as connection:
            actor = _member(connection, token)["member_id"]
            _room_member(connection, room_id, actor, active=True)
            if not _can_invite_to_room(connection, room_id, actor):
                raise CollaborationError("forbidden")
            now_us = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT * FROM room_invitations
                WHERE room_id = ?
                ORDER BY created_at DESC, invitation_id DESC
                """,
                (room_id,),
            ).fetchall()
            return {"invitations": [self._format_invitation(row, now_us) for row in rows]}

    def revoke_room_invitation(self, token: _Actor, room_id: str, invitation_id: str) -> dict:
        """Trusted leader or deputy revokes a pending invitation."""
        with self._transaction(write=True) as connection:
            actor = _member(connection, token)["member_id"]
            _room_member(connection, room_id, actor, active=True)
            if not _can_invite_to_room(connection, room_id, actor):
                raise CollaborationError("forbidden")
            row = connection.execute(
                "SELECT * FROM room_invitations WHERE invitation_id = ? AND room_id = ?",
                (invitation_id, room_id),
            ).fetchone()
            if row is None:
                raise CollaborationError("not_found")
            now_dt = self._now_datetime()
            now_us = _utc_micros(now_dt)
            if row["status"] == "accepted":
                raise CollaborationError("conflict")
            if row["status"] == "pending":
                resolved_at = _rfc3339(now_dt)
                row = connection.execute(
                    """
                    UPDATE room_invitations
                    SET status = 'revoked', resolved_at = ?, revoked_by_member_id = ?
                    WHERE invitation_id = ?
                    RETURNING *
                    """,
                    (resolved_at, actor, invitation_id),
                ).fetchone()
                self._record_ledger(
                    "invitation_finalized",
                    {
                        "invitation_id": invitation_id,
                        "room_id": room_id,
                        "status": "revoked",
                        "resolved_at": resolved_at,
                    },
                    resolved_at,
                    connection,
                )
            return self._format_invitation(row, now_us)

    def list_my_invitations(self, token: str) -> dict:
        """Authenticated member lists its own pending unexpired invitations (no raw tokens)."""
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            now_us = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT i.*, r.name AS room_name, r.visibility AS visibility,
                    r.visible_to_enabled AS visible_to_enabled
                FROM room_invitations AS i
                JOIN rooms AS r ON r.room_id = i.room_id
                LEFT JOIN child_rooms AS c ON c.room_id = r.room_id
                WHERE i.invitee_member_id = ? AND i.status = 'pending' AND i.expires_us > ?
                    AND r.archived_at IS NULL AND COALESCE(c.expires_us > ?, 1)
                    AND {visible}
                ORDER BY i.created_at DESC, i.invitation_id DESC
                """.format(visible=_visible_to_sql(
                    "r.room_id", _OWNER_OF_MEMBER.format(member="i.invitee_member_id")
                )),
                (member_id, now_us, now_us),
            ).fetchall()
            return {
                "invitations": [
                    {
                        **self._format_invitation(row, now_us),
                        "room_name": row["room_name"],
                        "visibility": row["visibility"],
                        **({"visible_to_enabled": True} if row["visible_to_enabled"] else {}),
                    }
                    for row in rows
                ]
            }

    def dm_history(self, token: str, dm_id: str, after: int, limit: int) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            dm = _dm_participant(connection, dm_id, member_id)
            watermark = dm["expired_through_message_id"]
            cursor = min(max(after, 0), _SQLITE_MAX_ID)
            rows = connection.execute(
                f"""
                SELECT {_DM_MESSAGE} FROM messages AS m
                WHERE m.dm_id = ? AND m.message_id > ? ORDER BY m.message_id LIMIT ?
                """,
                (dm_id, cursor, limit),
            )
            history: dict = {
                "messages": _annotate_delivery(connection, member_id, [dict(record) for record in rows])
            }
            if watermark is not None:
                history["expired_through_message_id"] = watermark
                history["history_truncated"] = cursor < watermark
            return history

    def list_dms(self, token: str, after: str | None, limit: int) -> dict:
        """List the caller's own DM conversations in ascending ``dm_id`` order (#34).

        One read-only transaction authorizes the caller, rechecks that a supplied
        cursor names one of the caller's own conversations, and reads each
        conversation's retained rows and watermark from the same snapshot. It
        writes nothing: no conversation, message, event, notice or receipt. A
        conversation whose ``dm_id`` sorts before the cursor is absent from this
        page and reappears when the view refreshes from the first page.
        """
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            if after is not None:
                _dm_participant(connection, after, member_id)
            rows = connection.execute(
                """
                SELECT d.dm_id,
                    CASE WHEN d.member_low = ? THEN d.member_high ELSE d.member_low END
                        AS peer_member_id,
                    (SELECT COUNT(*) FROM messages AS c WHERE c.dm_id = d.dm_id)
                        AS retained_message_count,
                    (SELECT MAX(m.message_id) FROM messages AS m WHERE m.dm_id = d.dm_id)
                        AS latest_message_id,
                    (SELECT l.created_at FROM messages AS l
                        WHERE l.dm_id = d.dm_id ORDER BY l.message_id DESC LIMIT 1)
                        AS latest_message_at,
                    d.expired_through_message_id
                FROM dms AS d
                WHERE (d.member_low = ? OR d.member_high = ?) AND d.dm_id > ?
                ORDER BY d.dm_id LIMIT ?
                """,
                (member_id, member_id, member_id, after or "", limit + 1),
            ).fetchall()
            dms = [
                {
                    "dm_id": row["dm_id"],
                    "peer_member_id": row["peer_member_id"],
                    "retained_message_count": row["retained_message_count"],
                    "latest_message_id": row["latest_message_id"],
                    "latest_message_at": row["latest_message_at"],
                    "expired_through_message_id": row["expired_through_message_id"],
                }
                for row in rows[:limit]
            ]
            return {
                "dms": dms,
                "next_after": dms[-1]["dm_id"] if len(rows) > limit else None,
            }

    def expire_due_dms(self, cutoff: datetime) -> tuple[int, bool]:
        """Delete one bounded batch of DM messages due at ``cutoff``.

        The cutoff must be a timezone-aware datetime whose UTC
        normalization stays representable -- naive, non-datetime and
        offset-extreme values are rejected with ValueError before any
        transaction.

        Candidate selection runs in the owner's read transaction with the
        aware-UTC cutoff applied SQL-side and a bounded result, so the
        potentially linear scan never holds the write lock. One atomic
        write transaction then rechecks the selected IDs -- still
        present, still DM rows, still due at the same cutoff -- and
        deletes the survivors together with the inbox events referencing
        them, advancing each affected conversation's
        ``expired_through_message_id`` watermark to the greatest ID this
        pass actually deleted. A concurrent expiry that removed or
        re-dated candidates between the two transactions only drops them
        from the recheck: the returned count reflects exactly this
        pass's deletions and no watermark regresses. A row is due when
        its ``created_at`` parses as an RFC 3339 timestamp with an
        explicit offset at or before ``cutoff``; rows without a usable
        offset survive. Room rows are never selected. The ID counters
        keep their allocated values. Returns the number of deleted
        messages and whether more due rows remain.
        """
        if not isinstance(cutoff, datetime) or cutoff.tzinfo is None:
            raise ValueError("DM expiry cutoff must be a timezone-aware datetime")
        try:
            cutoff_micros = _utc_micros(cutoff)
        except OverflowError:
            raise ValueError(
                "DM expiry cutoff cannot be normalized to representable UTC"
            ) from None
        with self._transaction() as connection:
            candidates = connection.execute(
                f"{_DM_DUE_MESSAGES} ORDER BY message_id LIMIT ?",
                (cutoff_micros, _DM_EXPIRY_BATCH + 1),
            ).fetchall()
        if not candidates:
            return 0, False
        more_due = len(candidates) > _DM_EXPIRY_BATCH
        selected = [row["message_id"] for row in candidates[:_DM_EXPIRY_BATCH]]
        selected_placeholders = ",".join("?" * len(selected))
        with self._transaction(write=True) as connection:
            due = connection.execute(
                f"{_DM_DUE_MESSAGES} AND message_id IN ({selected_placeholders})"
                " ORDER BY message_id",
                (cutoff_micros, *selected),
            ).fetchall()
            if not due:
                return 0, more_due
            message_ids = [row["message_id"] for row in due]
            placeholders = ",".join("?" * len(message_ids))
            connection.execute(
                f"DELETE FROM inbox_events WHERE message_id IN ({placeholders})",
                message_ids,
            )
            connection.execute(
                f"DELETE FROM messages WHERE message_id IN ({placeholders})",
                message_ids,
            )
            watermarks: dict[str, int] = {}
            for row in due:
                watermarks[row["dm_id"]] = max(
                    watermarks.get(row["dm_id"], 0), row["message_id"]
                )
            for dm_id, watermark in watermarks.items():
                connection.execute(
                    """
                    UPDATE dms SET expired_through_message_id =
                        MAX(COALESCE(expired_through_message_id, 0), ?)
                    WHERE dm_id = ?
                    """,
                    (watermark, dm_id),
                )
            return len(due), more_due

    def history(
        self,
        token: str,
        room_id: str,
        after: int,
        limit: int,
        before: int | None = None,
        *,
        membership_id: str | None = None,
        delivery: bool = False,
    ) -> dict:
        with self._transaction() as connection:
            membership = _authorized_membership(connection, token, room_id, active=delivery)
            if (
                membership_id is not None
                and membership["membership_id"] != membership_id
            ):
                raise CollaborationError("membership_changed")
            floor = (
                membership["joined_after"]
                if delivery
                else _transcript_floor(membership)
            )
            cursor = min(max(after, floor), _SQLITE_MAX_ID)
            upper = None if before is None or before > _SQLITE_MAX_ID else before
            rows = _room_transcript(
                connection,
                room_id,
                after=cursor,
                before=upper,
                limit=limit,
                newest_first=before is not None,
            )
            result = {
                "messages": _annotate_delivery(
                    connection, membership["member_id"], [_history_message(record) for record in rows]
                ),
                **_expiry_metadata(
                    membership["expired_through_message_id"], cursor, upper
                ),
            }
            if delivery:
                result["delivery_board"] = {
                    "room_id": room_id,
                    "version": membership["version"],
                    "rules": membership["rules"],
                    "protocol": membership["protocol"],
                }
            return result

    def search(
        self, token: str, room_id: str, query: str, after: int, limit: int
    ) -> dict:
        with self._transaction() as connection:
            membership = _authorized_membership(connection, token, room_id)
            cursor = min(max(after, _transcript_floor(membership)), _SQLITE_MAX_ID)
            connection.create_function(
                "teamup_casefold", 1, str.casefold, deterministic=True
            )
            needle = query.casefold()
            rows = connection.execute(
                f"""
                SELECT m.message_id, m.sender_member_id, m.created_at, m.text AS body,
                    {_SYSTEM_LINE}, instr(teamup_casefold(m.text), ?) AS hit
                FROM messages AS m
                WHERE m.room_id = ? AND m.message_id > ?
                    AND instr(teamup_casefold(m.text), ?) > 0
                ORDER BY m.message_id
                LIMIT ?
                """,
                (needle, room_id, cursor, needle, limit),
            ).fetchall()
            return {
                "matches": [
                    {
                        "message_id": row["message_id"],
                        "sender_member_id": row["sender_member_id"],
                        "created_at": row["created_at"],
                        "snippet": _snippet(row["body"], needle, row["hit"]),
                        **_system_metadata(row),
                    }
                    for row in rows
                ],
                **_expiry_metadata(
                    membership["expired_through_message_id"], cursor, None
                ),
            }

    def create_task(
        self,
        token: _Actor,
        room_id: str,
        client_task_id: str,
        title: str,
        description: str | None,
        addressed_member_ids: Iterable[str] | None,
        assignment: dict[str, str | None] | None = None,
    ) -> dict:
        visible_recipients: list[str] = []
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            membership = _room_member(connection, room_id, member_id, active=True)
            _require_current_board(membership)
            raw_addressees = list(addressed_member_ids or ())
            fingerprint_values: list[object] = [
                "create", room_id, title, description, sorted(raw_addressees)
            ]
            assignment_details = (
                (assignment["closing_criteria"], assignment.get("eta"))
                if assignment is not None
                else None
            )
            if assignment_details is not None:
                fingerprint_values.extend(assignment_details)
            fingerprint = _task_fingerprint(fingerprint_values)
            retry = connection.execute(
                """
                SELECT task_id, fingerprint FROM task_retries
                WHERE actor_member_id = ? AND retry_kind = 'create'
                    AND client_key = ?
                """,
                (member_id, client_task_id),
            ).fetchone()
            if retry is not None:
                if retry["fingerprint"] != fingerprint:
                    raise CollaborationError("conflict")
                task = _task_row(connection, room_id, retry["task_id"])
                if task is None:
                    raise CollaborationError("not_found")
                return self._projection(connection, task, member_id)
            addressees = _validated_addressees(connection, room_id, raw_addressees)
            now_datetime = self._now_datetime()
            now = _rfc3339(now_datetime)
            task_id = str(self._new_id("task"))
            task_number = connection.execute(
                """
                SELECT COALESCE(MAX(task_number), 0) + 1 FROM tasks
                WHERE room_id = ?
                """,
                (room_id,),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO tasks (
                    task_id, task_number, room_id, creator_member_id,
                    client_task_id, title, description, status, version,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', 1, ?, ?)
                """,
                (
                    task_id,
                    task_number,
                    room_id,
                    member_id,
                    client_task_id,
                    title,
                    description,
                    now,
                    now,
                ),
            )
            for addressee in addressees:
                connection.execute(
                    "INSERT INTO task_addressees (task_id, member_id) VALUES (?, ?)",
                    (task_id, addressee),
                )
            if assignment_details is not None:
                targets = [addressee for addressee in addressees if addressee != member_id]
                if not 1 <= len(targets) <= 16 or any(
                    _available_member(connection, target) is None for target in targets
                ):
                    raise CollaborationError("invalid_request")
                closing_criteria, eta = assignment_details
                connection.execute(
                    "INSERT INTO task_assignments (task_id, closing_criteria, eta) VALUES (?, ?, ?)",
                    (task_id, closing_criteria, eta),
                )
                client_message_id = self._assignment_message_key(connection, member_id, task_id)
                _, visible_recipients = self._write_room_message(
                    connection, room_id, membership, member_id, client_message_id,
                    _assignment_message_text(task_number, eta),
                    targets, now_datetime,
                )
            _add_task_event(connection, task_id, member_id, "created", now)
            self._liveness.post(connection, room_id, member_id, _utc_micros(now_datetime))
            connection.execute(
                """
                INSERT INTO task_retries (
                    actor_member_id, retry_kind, client_key, task_id, fingerprint
                ) VALUES (?, 'create', ?, ?, ?)
                """,
                (member_id, client_task_id, task_id, fingerprint),
            )
            task = _task_row(connection, room_id, task_id)
            if task is None:
                raise CollaborationError("not_found")
            result = self._projection(connection, task, member_id)
        if visible_recipients:
            self._notify(visible_recipients)
        return result

    def _assignment_message_key(
        self,
        connection: sqlite3.Connection, sender: str, task_id: str
    ) -> str:
        prefix = f"task-assignment-{task_id}"
        key = prefix
        # Ordinary room posts can use any valid retry key. Choose an unused key
        # under the same write lock rather than reusing an unrelated receipt.
        while connection.execute(
            """
            SELECT 1 FROM messages
            WHERE sender_member_id = ? AND client_message_id = ? AND room_id IS NOT NULL
            """,
            (sender, key),
        ).fetchone():
            key = f"{prefix}-{self._new_id('assignment_message')}"
        return key

    def list_tasks(
        self,
        token: str,
        room_id: str,
        status: str | None = None,
        after: int | None = None,
        limit: int = 50,
        *,
        order: str = "asc",
        before: int | None = None,
        include_counts: bool = True,
        inactive_for: int | None = None,
    ) -> dict:
        if status not in (None, "open", "finished") or order not in ("asc", "desc"):
            raise CollaborationError("invalid_request")
        if inactive_for is not None and (
            status != "open"
            or isinstance(inactive_for, bool)
            or not isinstance(inactive_for, int)
            or not 1 <= inactive_for <= _TASK_INACTIVE_FOR_LIMIT
        ):
            raise CollaborationError("invalid_request")
        if after is not None and before is not None:
            raise CollaborationError("invalid_request")
        if order == "asc" and before is not None:
            raise CollaborationError("invalid_request")
        if order == "desc" and after is not None:
            raise CollaborationError("invalid_request")
        if before is not None and before < 1:
            raise CollaborationError("invalid_request")
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            membership = _room_member(connection, room_id, member_id)
            _require_current_board(membership)
            total_count: int | None = None
            unaddressed_count: int | None = None
            # Only ever narrows which open tasks this read returns; changes nothing.
            quiet_filter = ""
            quiet_values: tuple[str, ...] = ()
            echo: dict[str, int] = {}
            if inactive_for is not None:
                cutoff = self._now_datetime() - timedelta(seconds=inactive_for)
                quiet_filter = f" AND {_TASK_ACTIVITY_INSTANT} <= ?"
                quiet_values = (cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),)
                echo = {"inactive_for": inactive_for}
            if include_counts and inactive_for is not None:
                row = connection.execute(
                    f"""
                    SELECT COUNT(*), COALESCE(SUM(NOT EXISTS (
                        SELECT 1 FROM task_addressees AS ta WHERE ta.task_id = t.task_id
                    )), 0)
                    FROM tasks AS t
                    WHERE t.room_id = ? AND t.status = 'open'{quiet_filter}
                        AND {_VISIBLE_TASK}
                    """,
                    (room_id, *quiet_values, member_id, member_id),
                ).fetchone()
                total_count, unaddressed_count = int(row[0]), int(row[1])
            elif include_counts:
                counts = self._task_counts(connection, room_id, member_id)
                if status == "open":
                    total_count = counts["open"]
                    unaddressed_count = counts["open_unaddressed"]
                elif status == "finished":
                    total_count = counts["finished"]
                    unaddressed_count = counts["finished_unaddressed"]
                else:
                    total_count = counts["open"] + counts["finished"]
                    unaddressed_count = (
                        counts["open_unaddressed"] + counts["finished_unaddressed"]
                    )
            if limit <= 0:
                return {
                    "tasks": [],
                    "next_after": None,
                    "next_before": None,
                    "total_count": total_count,
                    "unaddressed_count": unaddressed_count,
                    **echo,
                }
            status_filter = " AND t.status = ?" if status is not None else ""
            values: list[object] = [room_id]
            if order == "asc":
                cursor = min(max(0 if after is None else after, 0), _SQLITE_MAX_ID)
                cursor_filter = " AND t.task_number > ?"
                values.append(cursor)
                order_clause = "ORDER BY t.task_number ASC"
            else:
                if before is not None:
                    cursor = min(max(before, 1), _SQLITE_MAX_ID)
                    cursor_filter = " AND t.task_number < ?"
                    values.append(cursor)
                else:
                    cursor_filter = ""
                order_clause = "ORDER BY t.task_number DESC"
            if status is not None:
                values.append(status)
            values.extend((*quiet_values, member_id, member_id, limit + 1))
            rows = connection.execute(
                f"""
                SELECT {_TASK} FROM tasks AS t
                LEFT JOIN task_assignments AS a USING (task_id)
                WHERE t.room_id = ?{cursor_filter}{status_filter}{quiet_filter}
                    AND {_VISIBLE_TASK}
                {order_clause}
                LIMIT ?
                """,
                values,
            ).fetchall()
            has_next = len(rows) > limit
            next_after = rows[limit - 1]["task_number"] if order == "asc" and has_next else None
            next_before = rows[limit - 1]["task_number"] if order == "desc" and has_next else None
            return {
                "tasks": self._projections(connection, rows[:limit], member_id),
                "next_after": next_after,
                "next_before": next_before,
                "total_count": total_count,
                "unaddressed_count": unaddressed_count,
                **echo,
            }

    def addressed_task_numbers(
        self,
        token: str,
        room_id: str,
        status: str,
        after: int = 0,
        limit: int = 1000,
    ) -> dict:
        """Numbers of visible addressed tasks, so a Client can count a multi-session union."""
        if status not in ("open", "finished") or after < 0 or not 1 <= limit <= 5000:
            raise CollaborationError("invalid_request")
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            membership = _room_member(connection, room_id, member_id)
            _require_current_board(membership)
            unaddressed_count: int | None = None
            if after == 0:
                unaddressed_count = self._task_counts(connection, room_id, member_id)[
                    f"{status}_unaddressed"
                ]
            rows = connection.execute(
                """
                SELECT t.task_number FROM tasks AS t
                WHERE t.room_id = ? AND t.status = ? AND t.task_number > ?
                    AND EXISTS (
                        SELECT 1 FROM task_addressees AS a WHERE a.task_id = t.task_id
                    )
                    AND (
                        t.creator_member_id = ?
                        OR EXISTS (
                            SELECT 1 FROM task_addressees AS a
                            WHERE a.task_id = t.task_id AND a.member_id = ?
                        )
                    )
                ORDER BY t.task_number ASC
                LIMIT ?
                """,
                (
                    room_id,
                    status,
                    min(after, _SQLITE_MAX_ID),
                    member_id,
                    member_id,
                    limit + 1,
                ),
            ).fetchall()
            numbers = [int(row[0]) for row in rows[:limit]]
            return {
                "task_numbers": numbers,
                "next_after": numbers[-1] if len(rows) > limit else None,
                "unaddressed_count": unaddressed_count,
            }

    def get_task(self, token: str, room_id: str, task_id: str) -> dict:
        with self._transaction() as connection:
            member_id, task = _authorized_task(connection, token, room_id, task_id)
            return self._projection(connection, task, member_id)

    def join_task(self, token: _Actor, room_id: str, task_id: str) -> dict:
        with self._transaction(write=True) as connection:
            member_id, task = _authorized_task(connection, token, room_id, task_id, active=True)
            addressed = connection.execute(
                "SELECT 1 FROM task_addressees WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone()
            if addressed is not None and (
                connection.execute(
                    """
                    SELECT 1 FROM task_addressees
                    WHERE task_id = ? AND member_id = ?
                    """,
                    (task_id, member_id),
                ).fetchone()
                is None
            ):
                raise CollaborationError("not_found")
            if (
                connection.execute(
                    """
                    SELECT 1 FROM task_participants
                    WHERE task_id = ? AND member_id = ?
                    """,
                    (task_id, member_id),
                ).fetchone()
                is not None
            ):
                return self._projection(connection, task, member_id)
            if task["status"] != "open":
                raise CollaborationError("conflict")
            now = self._now()
            connection.execute(
                """
                INSERT INTO task_participants (task_id, member_id, joined_at)
                VALUES (?, ?, ?)
                """,
                (task_id, member_id, now),
            )
            connection.execute(
                """
                UPDATE tasks SET
                    started_at = COALESCE(started_at, ?),
                    version = version + 1,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (now, now, task_id),
            )
            _add_task_event(connection, task_id, member_id, "joined", now)
            self._liveness.post(connection, room_id, member_id, _utc_micros(_parse_rfc3339(now)))
            joined = _task_row(connection, room_id, task_id)
            if joined is None:
                raise CollaborationError("not_found")
            return self._projection(connection, joined, member_id)

    def report_progress(
        self,
        token: _Actor,
        room_id: str,
        task_id: str,
        client_progress_id: str,
        note: str,
    ) -> dict:
        with self._transaction(write=True) as connection:
            member_id, task = _authorized_task(connection, token, room_id, task_id, active=True)
            if (
                connection.execute(
                    """
                    SELECT 1 FROM task_participants
                    WHERE task_id = ? AND member_id = ?
                    """,
                    (task_id, member_id),
                ).fetchone()
                is None
            ):
                raise CollaborationError("not_found")
            fingerprint = _task_fingerprint(("progress", task_id, note))
            retry = connection.execute(
                """
                SELECT task_id, fingerprint FROM task_retries
                WHERE actor_member_id = ? AND retry_kind = 'progress'
                    AND client_key = ?
                """,
                (member_id, client_progress_id),
            ).fetchone()
            if retry is not None:
                if retry["fingerprint"] != fingerprint:
                    raise CollaborationError("conflict")
                return self._projection(connection, task, member_id)
            if task["status"] != "open":
                raise CollaborationError("conflict")
            now = self._now()
            connection.execute(
                """
                UPDATE tasks SET
                    last_progress_at = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (now, now, task_id),
            )
            _add_task_event(connection, task_id, member_id, "progress", now, note)
            self._liveness.post(connection, room_id, member_id, _utc_micros(_parse_rfc3339(now)))
            connection.execute(
                """
                DELETE FROM task_reminders
                WHERE task_id = ? AND claimed_at IS NULL
                """,
                (task_id,),
            )
            connection.execute(
                """
                INSERT INTO task_retries (
                    actor_member_id, retry_kind, client_key, task_id, fingerprint
                ) VALUES (?, 'progress', ?, ?, ?)
                """,
                (member_id, client_progress_id, task_id, fingerprint),
            )
            updated = _task_row(connection, room_id, task_id)
            if updated is None:
                raise CollaborationError("not_found")
            return self._projection(connection, updated, member_id)

    def finish_task(
        self,
        token: _Actor,
        room_id: str,
        task_id: str,
        outcome: str | None = None,
        outcome_reason: str | None = None,
        expected_version: int | None = None,
    ) -> dict:
        """Finish a task, optionally recording how it ended (room-tasks.md#task-outcomes)."""
        if outcome is not None and outcome not in _TASK_OUTCOMES:
            raise CollaborationError("invalid_request")
        if outcome_reason is not None and (
            outcome is None
            or not isinstance(outcome_reason, str)
            or not outcome_reason.strip()
            or len(outcome_reason) > _TASK_OUTCOME_REASON_LIMIT
        ):
            raise CollaborationError("invalid_request")
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise CollaborationError("invalid_request")
        # Closing work without completing it is a decision about the state the caller
        # read, so it always says why and names that state.
        if outcome in _TASK_CLOSE_OUTCOMES and (
            outcome_reason is None or expected_version is None
        ):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            # Visibility first, through the same check as every task operation: a
            # leader gains no access to an addressed task it cannot already read.
            member_id, task = _authorized_task(connection, token, room_id, task_id, active=True)
            participant = (
                connection.execute(
                    """
                    SELECT 1 FROM task_participants
                    WHERE task_id = ? AND member_id = ?
                    """,
                    (task_id, member_id),
                ).fetchone()
                is not None
            )
            # Besides the creator and participants, acting privileged authority may
            # close a visible task, never attest that someone else's work was completed.
            if (
                task["creator_member_id"] != member_id
                and not participant
                and not (
                    outcome in _TASK_CLOSE_OUTCOMES
                    and _has_room_leadership(connection, room_id, member_id)
                )
            ):
                raise CollaborationError("not_found")
            if task["status"] == "finished":
                if outcome is not None and (
                    task["outcome"] != outcome or task["outcome_reason"] != outcome_reason
                ):
                    raise CollaborationError("conflict")
                return self._projection(connection, task, member_id)
            if expected_version is not None and task["version"] != expected_version:
                raise CollaborationError("conflict")
            now = self._now()
            connection.execute(
                """
                UPDATE tasks SET
                    status = 'finished',
                    finished_at = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (now, now, task_id),
            )
            if outcome is not None:
                connection.execute(
                    "INSERT INTO task_outcomes (task_id, outcome, reason) VALUES (?, ?, ?)",
                    (task_id, outcome, outcome_reason),
                )
            _add_task_event(connection, task_id, member_id, "finished", now)
            self._liveness.post(connection, room_id, member_id, _utc_micros(_parse_rfc3339(now)))
            connection.execute(
                "DELETE FROM task_reminders WHERE task_id = ?", (task_id,)
            )
            finished = _task_row(connection, room_id, task_id)
            if finished is None:
                raise CollaborationError("not_found")
            return self._projection(connection, finished, member_id)

    def task_history(
        self,
        token: str,
        room_id: str,
        task_id: str,
        after: int = 0,
        limit: int = 50,
    ) -> dict:
        with self._transaction() as connection:
            _authorized_task(connection, token, room_id, task_id)
            if limit <= 0:
                return {"events": [], "next_after": None}
            cursor = min(max(after, 0), _SQLITE_MAX_ID)
            rows = connection.execute(
                """
                SELECT e.event_id, e.task_id, e.actor_member_id, e.kind, e.created_at,
                    e.note,
                    CASE WHEN e.kind = 'finished' THEN o.outcome END AS outcome,
                    CASE WHEN e.kind = 'finished' THEN o.reason END AS outcome_reason
                FROM task_events AS e
                LEFT JOIN task_outcomes AS o ON o.task_id = e.task_id
                WHERE e.task_id = ? AND e.event_id > ?
                ORDER BY e.event_id
                LIMIT ?
                """,
                (task_id, cursor, limit + 1),
            ).fetchall()
            next_after = rows[limit - 1]["event_id"] if len(rows) > limit else None
            return {
                "events": [dict(row) for row in rows[:limit]],
                "next_after": next_after,
            }

    def scan_task_reminders(self) -> list[str]:
        """Commit pending reminders for one bounded, indexed page of open tasks."""
        stall_after = self._task_stall_after
        repeat = self._task_reminder_interval
        if stall_after is None or repeat is None:
            return []
        now = self._now_datetime()
        notified: set[str] = set()
        with self._transaction(write=True) as connection:
            tasks = connection.execute(
                f"""
                SELECT {_TASK} FROM tasks AS t
                LEFT JOIN task_assignments AS a USING (task_id)
                WHERE t.status = 'open' AND t.started_at IS NOT NULL
                    AND t.task_id > ?
                    AND EXISTS (
                        SELECT 1 FROM rooms AS r
                        WHERE r.room_id = t.room_id AND r.archived_at IS NULL
                    )
                ORDER BY t.task_id
                LIMIT ?
                """,
                (self._scan_cursor, _TRACER_TASK_BATCH),
            ).fetchall()
            next_cursor = (
                tasks[-1]["task_id"] if len(tasks) == _TRACER_TASK_BATCH else ""
            )
            for task in tasks:
                task_id = task["task_id"]
                anchor_event_id = _task_anchor_event_id(connection, task)
                if anchor_event_id is None:
                    connection.execute(
                        """
                        DELETE FROM task_reminders
                        WHERE task_id = ? AND claimed_at IS NULL
                        """,
                        (task_id,),
                    )
                    continue
                connection.execute(
                    """
                    DELETE FROM task_reminders
                    WHERE task_id = ? AND claimed_at IS NULL
                        AND anchor_event_id != ?
                    """,
                    (task_id, anchor_event_id),
                )
                stalled_at = _task_stall_at(task, stall_after)
                if stalled_at is None or now < stalled_at:
                    continue
                stalled_since = _rfc3339(stalled_at)
                for member_id in _task_reminder_recipients(connection, task):
                    if _liveness.suppresses_reminders(connection, task["room_id"], member_id):
                        continue
                    previous = connection.execute(
                        """
                        SELECT claimed_at FROM task_reminders
                        WHERE task_id = ? AND member_id = ?
                            AND anchor_event_id = ?
                        ORDER BY reminder_id DESC LIMIT 1
                        """,
                        (task_id, member_id, anchor_event_id),
                    ).fetchone()
                    if previous is not None:
                        if previous["claimed_at"] is None:
                            continue
                        elapsed = (
                            now - _parse_rfc3339(previous["claimed_at"])
                        ).total_seconds()
                        if elapsed < repeat:
                            continue
                    inserted = connection.execute(
                        """
                        INSERT INTO task_reminders (
                            task_id, member_id, anchor_event_id,
                            stalled_since, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT DO NOTHING
                        RETURNING reminder_id
                        """,
                        (
                            task_id,
                            member_id,
                            anchor_event_id,
                            stalled_since,
                            _rfc3339(now),
                        ),
                    ).fetchone()
                    if inserted is not None:
                        notified.add(member_id)
        self._scan_cursor = next_cursor
        self._notify(sorted(notified))
        return sorted(notified)

    def _reminder_row_eligible(
        self,
        connection: sqlite3.Connection,
        reminder: sqlite3.Row,
        member_id: str,
        now: datetime,
    ) -> bool:
        if self._task_stall_after is None or reminder["status"] != "open":
            return False
        stalled_at = _task_stall_at(reminder, self._task_stall_after)
        if stalled_at is None or now < stalled_at:
            return False
        if _task_anchor_event_id(connection, reminder) != reminder["anchor_event_id"]:
            return False
        return _reminder_eligible(connection, reminder, member_id)

    def task_reminders(self, token: str, after: int = 0, limit: int = 50) -> list[dict]:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            if self._task_stall_after is None or limit <= 0:
                return []
            now = self._now_datetime()
            cursor = min(max(after, 0), _SQLITE_MAX_ID)
            reminders: list[dict] = []
            while len(reminders) < limit:
                rows = connection.execute(
                    f"""
                    SELECT r.reminder_id, r.task_id, r.anchor_event_id,
                        r.stalled_since, {_TASK}
                    FROM task_reminders AS r
                    JOIN tasks AS t ON t.task_id = r.task_id
                    LEFT JOIN task_assignments AS a ON a.task_id = t.task_id
                    WHERE r.member_id = ? AND r.claimed_at IS NULL
                        AND r.reminder_id > ?
                    ORDER BY r.reminder_id
                    LIMIT ?
                    """,
                    (member_id, cursor, _REMINDER_PAGE_SCAN),
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    cursor = row["reminder_id"]
                    if self._reminder_row_eligible(connection, row, member_id, now):
                        reminders.append(_reminder_projection(row))
                        if len(reminders) >= limit:
                            break
                if len(rows) < _REMINDER_PAGE_SCAN:
                    break
            return reminders

    def claim_task_reminder(self, token: str, reminder_id: int) -> dict:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            if self._task_stall_after is None or not 1 <= reminder_id <= _SQLITE_MAX_ID:
                raise CollaborationError("not_found")
            reminder = connection.execute(
                f"""
                SELECT r.reminder_id, r.task_id, r.anchor_event_id,
                    r.stalled_since, {_TASK}
                FROM task_reminders AS r
                JOIN tasks AS t ON t.task_id = r.task_id
                LEFT JOIN task_assignments AS a ON a.task_id = t.task_id
                WHERE r.reminder_id = ? AND r.member_id = ?
                    AND r.claimed_at IS NULL
                """,
                (reminder_id, member_id),
            ).fetchone()
            if reminder is None:
                raise CollaborationError("not_found")
            now = self._now_datetime()
            if not self._reminder_row_eligible(connection, reminder, member_id, now):
                raise CollaborationError("not_found")
            claimed = connection.execute(
                """
                UPDATE task_reminders SET claimed_at = ?
                WHERE reminder_id = ? AND claimed_at IS NULL
                RETURNING reminder_id
                """,
                (_rfc3339(now), reminder_id),
            ).fetchone()
            if claimed is None:
                raise CollaborationError("not_found")
            connection.execute(
                """
                DELETE FROM task_reminders
                WHERE task_id = ? AND member_id = ? AND claimed_at IS NOT NULL
                    AND reminder_id < ?
                """,
                (reminder["task_id"], member_id, reminder_id),
            )
            return _reminder_projection(reminder)

    def inbox(
        self,
        token: str,
        after: int,
        limit: int,
        kinds: Iterable[str],
        *,
        unprocessed: bool = False,
        wake_settlement: bool = False,
    ) -> list[dict]:
        kind_filter = tuple(kinds)
        if not kind_filter:
            raise CollaborationError("invalid_request")

        def read_page(connection: sqlite3.Connection) -> tuple[list[dict], list[int]]:
            member_id = _member(connection, token)["member_id"]
            if unprocessed:
                if "mention" not in kind_filter:
                    return [], []
                rows = connection.execute(
                    f"""
                    SELECT e.event_id, e.kind, e.wake_proof, e.wake_attempt_epoch,
                        (e.former_batch_ambiguous OR e.wake_attempt_epoch < b.binding_epoch) AS ambiguous,
                        m.message_id, m.room_id, m.dm_id,
                        m.sender_member_id, m.client_message_id, m.text,
                        m.mention_member_id, m.created_at, {_SYSTEM_LINE}, {_ADDITIONAL_MENTIONS}
                    FROM inbox_events AS e
                    JOIN member_bindings AS b ON b.member_id = e.member_id
                    JOIN messages AS m ON m.message_id = e.message_id
                    JOIN room_members AS rm
                        ON rm.room_id = m.room_id AND rm.member_id = e.member_id
                    JOIN rooms AS r ON r.room_id = rm.room_id
                    WHERE e.member_id = ? AND e.event_id > ?
                        AND e.kind = 'mention' AND e.processed_at IS NULL
                        AND (e.wake_attempt_epoch IS NOT 0 OR b.binding_epoch > 1)
                        AND (r.history_policy = 'retained' OR m.message_id > rm.joined_after)
                        AND rm.acked_board_version = r.version AND r.archived_at IS NULL
                    ORDER BY e.event_id LIMIT ?
                    """,
                    (member_id, min(after, _SQLITE_MAX_ID), limit),
                )
                records = rows.fetchall()
                pending = [
                    {
                        "event_id": record["event_id"],
                        "kind": record["kind"],
                        "message": _room_message(record),
                        "wake_taken": (
                            True if record["wake_proof"] not in (None, "[]") else
                            False if record["wake_proof"] == "[]"
                            and record["wake_attempt_epoch"] is None else None
                        ),
                        **({"wake_ambiguous": True} if record["ambiguous"] else {}),
                    }
                    for record in records
                ]
                marks = [r["event_id"] for r in records if not wake_settlement and r["wake_proof"] == "[]"]
                return _annotate_delivery(connection, member_id, pending, events=True), marks
            rows = connection.execute(
                f"""
                SELECT e.event_id, e.kind, e.wake_proof, m.message_id, m.room_id, m.dm_id,
                    m.sender_member_id, m.client_message_id, m.text,
                    m.mention_member_id, m.created_at, {_SYSTEM_LINE}, {_ADDITIONAL_MENTIONS}
                FROM inbox_events AS e
                JOIN messages AS m ON m.message_id = e.message_id
                WHERE e.member_id = ? AND e.event_id > ? AND e.acknowledged = 0
                    AND e.kind IN ({", ".join("?" * len(kind_filter))})
                    AND (
                        EXISTS (
                            SELECT 1 FROM dms AS d
                            WHERE d.dm_id = m.dm_id
                                AND e.member_id IN (d.member_low, d.member_high)
                        )
                        OR EXISTS (
                            SELECT 1 FROM room_members AS rm
                            JOIN rooms AS r ON r.room_id = rm.room_id
                            WHERE rm.room_id = m.room_id AND rm.member_id = e.member_id
                                AND rm.acked_board_version = r.version AND r.archived_at IS NULL
                        )
                    )
                ORDER BY e.event_id LIMIT ?
                """,
                (member_id, min(after, _SQLITE_MAX_ID), *kind_filter, limit),
            )
            events = []
            untaken = set()
            for record in rows:
                if not wake_settlement and record["kind"] == "mention" and record["wake_proof"] == "[]":
                    untaken.add(record["event_id"])
                message = (
                    {column: record[column] for column in _DM_EVENT_MESSAGE}
                    if record["kind"] == "dm"
                    else _room_message(record)
                )
                events.append(
                    {
                        "event_id": record["event_id"],
                        "kind": record["kind"],
                        "message": message,
                    }
                )
            if "room_left" in kind_filter:
                for departure in connection.execute(
                    """
                    SELECT event_id, room_id FROM room_departures
                    WHERE member_id = ? AND event_id > ? AND acknowledged = 0
                        AND {visible}
                    ORDER BY event_id LIMIT ?
                    """.format(visible=_visible_to_sql(
                        "room_departures.room_id",
                        _OWNER_OF_MEMBER.format(member="room_departures.member_id"),
                    )),
                    (member_id, min(after, _SQLITE_MAX_ID), limit),
                ):
                    events.append({"kind": "room_left", **dict(departure)})
            if "member_joined" in kind_filter:
                arrivals = connection.execute(
                    "SELECT e.event_id, e.room_id, e.member_id, e.role_description, "
                    "e.recipient_membership_id " + _READABLE_ARRIVAL
                    + " AND e.event_id > ? AND e.acknowledged = 0 ORDER BY e.event_id LIMIT ?",
                    (member_id, min(after, _SQLITE_MAX_ID), limit),
                )
                events.extend({"kind": "member_joined", **dict(row)} for row in arrivals)
            events.sort(key=lambda event: event["event_id"])
            page = events[:limit]
            marks = [event["event_id"] for event in page if event["event_id"] in untaken]
            return _annotate_delivery(connection, member_id, page, events=True), marks

        with self._transaction() as connection:
            page, marks = read_page(connection)
            if not marks:
                return page

        # Permissions, marks and page membership may change while waiting for
        # the writer. Only hand out the freshly authorized page after commit.
        with self._transaction(write=True) as connection:
            page, marks = read_page(connection)
            if marks:
                connection.executemany(
                    "UPDATE inbox_events SET wake_proof = NULL WHERE event_id = ? AND wake_proof = '[]'",
                    ((event_id,) for event_id in marks),
                )
        return page

    def acknowledge_event(self, token: str, event_id: int) -> None:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            notify = self._acknowledge_event(connection, member_id, event_id)
        if notify:
            self._notify((member_id,))

    @staticmethod
    def _readable_mention(connection: sqlite3.Connection, member_id: str, event_id: int) -> sqlite3.Row:
        if event_id > _SQLITE_MAX_ID:
            raise CollaborationError("not_found")
        event = connection.execute(
            """
            SELECT e.event_id, m.room_id, m.message_id, e.acknowledged, e.processed_at,
                e.wake_attempt_epoch, e.wake_attempt_number, e.last_wake_epoch, e.last_wake_attempt
            FROM inbox_events AS e JOIN messages AS m USING (message_id)
            WHERE e.event_id = ? AND e.member_id = ? AND e.kind = 'mention'
            """, (event_id, member_id),
        ).fetchone()
        if event is None:
            raise CollaborationError("not_found")
        room = _room_member(connection, event["room_id"], member_id)
        if room["archived_at"] is not None or (
            room["history_policy"] != "retained" and event["message_id"] <= room["joined_after"]
        ):
            raise CollaborationError("not_found")
        _require_current_board(room)
        return event

    def mention_completion(self, token: str, event_id: int) -> dict:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            event = self._readable_mention(connection, member_id, event_id)
            return {"event_id": event_id, "handled": event["processed_at"] is not None}

    def complete_event(self, token: str, event_id: int) -> None:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            event = self._readable_mention(connection, member_id, event_id)
            if event["processed_at"] is not None:
                return
            _mark_mention_processed(connection, event, member_id, self._now())
        self._notify((member_id,))

    @staticmethod
    def _wake_events_reserved(connection: sqlite3.Connection, member_id: str, epoch: int) -> bool:
        return connection.execute(
            "SELECT 1 FROM inbox_events WHERE member_id = ? AND wake_attempt_epoch = ? "
            "AND wake_attempt_epoch > 0 LIMIT 1",
            (member_id, epoch),
        ).fetchone() is not None

    @staticmethod
    def _wake_batch_slot(connection: sqlite3.Connection, member_id: str, epoch: int) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT finished_number, active_number, active_revision, manifest FROM wake_batch_slots "
            "WHERE member_id = ? AND binding_epoch = ?",
            (member_id, epoch),
        ).fetchone()

    @staticmethod
    def _save_wake_batch_slot(
        connection: sqlite3.Connection, member_id: str, epoch: int, finished: int,
        active_number: int | None, active_revision: int | None, manifest: str | None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO wake_batch_slots (member_id, binding_epoch, finished_number, active_number, active_revision, manifest)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(member_id) DO UPDATE SET binding_epoch = excluded.binding_epoch,
                finished_number = excluded.finished_number, active_number = excluded.active_number,
                active_revision = excluded.active_revision, manifest = excluded.manifest
            """,
            (member_id, epoch, finished, active_number, active_revision, manifest),
        )

    @staticmethod
    def _settle_wake_proof(connection, member_id, reserved, taken, coordinates):
        if taken is None:
            connection.executemany(
                """UPDATE inbox_events SET wake_proof = NULL
                   WHERE member_id = ? AND event_id = ? AND wake_proof = '[]'""",
                ((member_id, event) for event in reserved),
            )
            return
        if reserved[:len(taken)] != taken:
            raise CollaborationError("invalid_request")
        connection.executemany(
            """UPDATE inbox_events SET wake_proof = ? WHERE member_id = ? AND event_id = ?
               AND (wake_proof IS NULL OR wake_proof = '[]')""",
            ((json.dumps(coordinates), member_id, event) for event in taken),
        )

    def wake_batch(
        self, token: str, *, binding_epoch: int, batch_number: int, revision: int,
        action: str, event_ids: list[int], taken_event_ids: list[int] | None = None,
    ) -> None:
        if (
            action not in {"reserve", "finish"}
            or (taken_event_ids is not None and (
                action != "finish" or any(type(i) is not int or i < 1 for i in taken_event_ids)
            ))
            or type(binding_epoch) is not int
            or binding_epoch < 1
            or any(type(number) is not int or not 1 <= number <= _SQLITE_MAX_ID for number in (batch_number, revision))
            or (action == "finish" and event_ids)
            or (action == "reserve" and not 1 <= len(event_ids) <= 64)
            or any(type(event_id) is not int or event_id < 1 for event_id in event_ids)
            or any(left >= right for left, right in pairwise(event_ids))
        ):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            binding = _binding_row(connection, member_id)
            if binding["binding_epoch"] != binding_epoch:
                raise CollaborationError("binding_changed")
            slot = self._wake_batch_slot(connection, member_id, binding_epoch)
            active_number = slot["active_number"] if slot else None
            active_revision = slot["active_revision"] if slot else None
            manifest = slot["manifest"] if slot else None
            finished = slot["finished_number"] if slot else 0
            if action == "finish":
                if active_number == batch_number:
                    assert active_revision is not None and manifest is not None
                    if revision < active_revision:
                        return
                    reserved = json.loads(manifest)
                    self._settle_wake_proof(
                        connection, member_id, reserved, taken_event_ids,
                        ["batch", binding_epoch, batch_number, revision],
                    )
                    self._clear_wake_batch_events(connection, member_id, binding_epoch, reserved)
                    active_number = active_revision = manifest = None
                elif batch_number <= finished:
                    return
                # A different batch can be fenced without changing the active reservation.
                self._save_wake_batch_slot(
                    connection, member_id, binding_epoch, max(finished, batch_number),
                    active_number, active_revision, manifest,
                )
                return
            if not binding["wake_connected"]:
                raise CollaborationError("binding_changed")

            retry = active_number == batch_number and revision == active_revision
            if active_number == batch_number:
                assert active_revision is not None and manifest is not None
                previous = json.loads(manifest)
                if retry:
                    if event_ids != previous:
                        raise CollaborationError("binding_changed")
                elif revision < active_revision or event_ids[:len(previous)] != previous:
                    raise CollaborationError("binding_changed")
            else:
                if batch_number <= finished:
                    raise CollaborationError("binding_changed")
                if active_number is not None or self._wake_events_reserved(connection, member_id, binding_epoch):
                    raise CollaborationError("wake_in_flight")

            for event_id in event_ids:
                if self._readable_mention(connection, member_id, event_id)["processed_at"] is not None:
                    raise CollaborationError("not_found")
            if retry:
                return
            self._save_wake_batch_slot(
                connection, member_id, binding_epoch, finished, batch_number, revision, json.dumps(event_ids),
            )
            # A batch reservation shares the recovery marker with single-event
            # attempts. Its null attempt number keeps legacy cleanup separate.
            connection.executemany(
                f"UPDATE inbox_events SET {_PRESERVE_FORMER_BATCH_AMBIGUITY}, "
                "wake_attempt_epoch = ?, wake_attempt_number = NULL WHERE event_id = ?",
                ((binding_epoch, binding_epoch, binding_epoch, event_id) for event_id in event_ids),
            )

    @staticmethod
    def _clear_wake_batch_events(
        connection: sqlite3.Connection, member_id: str, epoch: int, event_ids: list[int],
    ) -> None:
        connection.executemany(
            "UPDATE inbox_events SET wake_attempt_epoch = NULL WHERE event_id = ? AND member_id = ? "
            "AND wake_attempt_epoch = ? AND wake_attempt_number IS NULL",
            ((event_id, member_id, epoch) for event_id in event_ids),
        )

    def wake_attempt(
        self, token: str, event_id: int, binding_epoch: int, action: str, attempt: int,
        taken_event_ids: list[int] | None = None,
    ) -> None:
        if taken_event_ids is not None and (
            action != "settle" or taken_event_ids not in ([], [event_id])
            or any(type(i) is not int for i in taken_event_ids)
        ):
            raise CollaborationError("invalid_request")
        if action not in {"reserve", "settle", "retract"} or type(attempt) is not int or not 1 <= attempt <= _SQLITE_MAX_ID:
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            binding = _binding_row(connection, member_id)
            if binding["binding_epoch"] != binding_epoch:
                raise CollaborationError("binding_changed")
            if action != "reserve":
                self._finish_wake_attempt(
                    connection, member_id, event_id, binding_epoch, attempt,
                    [] if action == "retract" else taken_event_ids,
                )
                return
            event = self._readable_mention(connection, member_id, event_id)
            if not binding["wake_connected"]:
                raise CollaborationError("binding_changed")
            if event["processed_at"] is not None:
                raise CollaborationError("not_found")
            if (event["wake_attempt_epoch"], event["wake_attempt_number"]) == (binding_epoch, attempt):
                return
            if event["last_wake_epoch"] == binding_epoch and event["last_wake_attempt"] >= attempt:
                raise CollaborationError("binding_changed")
            batch = self._wake_batch_slot(connection, member_id, binding_epoch)
            if (batch and batch["active_number"] is not None) or self._wake_events_reserved(
                connection, member_id, binding_epoch
            ):
                raise CollaborationError("wake_in_flight")
            connection.execute(
                f"UPDATE inbox_events SET {_PRESERVE_FORMER_BATCH_AMBIGUITY}, "
                "wake_attempt_epoch = ?, wake_attempt_number = ?, "
                "last_wake_epoch = ?, last_wake_attempt = ? WHERE event_id = ?",
                (binding_epoch, binding_epoch, binding_epoch, attempt, binding_epoch, attempt, event_id),
            )

    @staticmethod
    def _finish_wake_attempt(
        connection: sqlite3.Connection, member_id: str, event_id: int, epoch: int, attempt: int,
        taken_event_ids: list[int] | None,
    ) -> None:
        # Cleanup is restricted to the recipient. It reveals no room contents and
        # can run after a Board change. Keep its watermark even if it overtook reserve.
        if event_id > _SQLITE_MAX_ID:
            raise CollaborationError("not_found")
        row = connection.execute(
            "SELECT wake_attempt_epoch, wake_attempt_number, last_wake_epoch, last_wake_attempt "
            "FROM inbox_events WHERE event_id = ? AND member_id = ? AND kind = 'mention'",
            (event_id, member_id),
        ).fetchone()
        if row is None:
            raise CollaborationError("not_found")
        if (row["wake_attempt_epoch"], row["wake_attempt_number"]) == (epoch, attempt):
            Collaboration._settle_wake_proof(
                connection, member_id, [event_id], taken_event_ids, ["single", epoch, attempt],
            )
            connection.execute(
                "UPDATE inbox_events SET wake_attempt_epoch = NULL, wake_attempt_number = NULL WHERE event_id = ?",
                (event_id,),
            )
        if row["last_wake_epoch"] != epoch or row["last_wake_attempt"] < attempt:
            connection.execute(
                "UPDATE inbox_events SET last_wake_epoch = ?, last_wake_attempt = ? WHERE event_id = ?",
                (epoch, attempt, event_id),
            )

    def acknowledge_room_messages(self, token: str, event_ids: list[int]) -> None:
        if (
            not 1 <= len(event_ids) <= 100
            or any(type(event_id) is not int or event_id < 1 for event_id in event_ids)
            or len(set(event_ids)) != len(event_ids)
        ):
            raise CollaborationError("invalid_request")
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            for event_id in event_ids:
                self._acknowledge_event(
                    connection, member_id, event_id, ordinary_only=True
                )

    def _acknowledge_event(
        self,
        connection: sqlite3.Connection,
        member_id: str,
        event_id: int,
        *,
        ordinary_only: bool = False,
    ) -> bool:
        if event_id > _SQLITE_MAX_ID:
            raise CollaborationError("not_found")
        event = connection.execute(
            """
            SELECT m.room_id, m.dm_id, m.message_id, e.acknowledged, e.kind
            FROM inbox_events AS e
            JOIN messages AS m ON m.message_id = e.message_id
            WHERE e.event_id = ? AND e.member_id = ?
            """,
            (event_id, member_id),
        ).fetchone()
        if ordinary_only and (
            event is None or event["kind"] != "message" or event["room_id"] is None
        ):
            raise CollaborationError("not_found")
        if event is None:
            departure = connection.execute(
                "UPDATE room_departures SET acknowledged = 1 "
                "WHERE event_id = ? AND member_id = ? AND " + _visible_to_sql(
                    "room_departures.room_id",
                    _OWNER_OF_MEMBER.format(member="room_departures.member_id"),
                ),
                (event_id, member_id),
            )
            if not departure.rowcount:
                arrival = connection.execute(
                    "UPDATE member_joined_events SET acknowledged = 1 WHERE event_id IN ("
                    "SELECT e.event_id " + _READABLE_ARRIVAL + " AND e.event_id = ?)",
                    (member_id, event_id),
                )
                if not arrival.rowcount:
                    raise CollaborationError("not_found")
            return False
        if event["dm_id"] is None:
            room = _room_member(connection, event["room_id"], member_id)
            if room["archived_at"] is not None and not event["acknowledged"]:
                raise CollaborationError("not_found")
            _require_current_board(room)
        else:
            _dm_participant(connection, event["dm_id"], member_id)
        if event["acknowledged"]:
            return False
        connection.execute(
            "UPDATE inbox_events SET acknowledged = 1 WHERE event_id = ?",
            (event_id,),
        )
        if event["dm_id"] is None:
            _record_activity(
                connection,
                event["room_id"],
                "delivery",
                member_id,
                self._now(),
                event["message_id"],
            )
        return event["kind"] != "message"

    def expire_due(
        self, max_age: timedelta, now: datetime | None = None
    ) -> RetentionPass:
        """Commit one bounded batch of expired room messages and deliveries.

        Candidate selection runs in the owner's read transaction with the
        aware-UTC cutoff applied SQL-side and a bounded result, so the
        potentially linear scan never holds the write lock. One atomic
        write transaction then rechecks the selected IDs -- still
        present, still room rows, still due at the same cutoff -- and
        deletes the survivors together with every inbox reference and
        the owning rooms' watermark advances. A concurrent expiry that
        removed or re-dated candidates between the two transactions only
        drops them from the recheck: the pass counts exactly the messages
        it deleted, each watermark advances only to a message this pass
        actually deleted, and no watermark regresses. Messages recorded
        at or before ``now - max_age`` expire; records without a usable
        RFC 3339 offset stay untouched. An explicitly supplied ``now``
        must be a timezone-aware datetime -- naive or non-datetime
        values are rejected before any conversion, and so is one whose
        UTC normalization or cutoff subtraction leaves the representable
        calendar, before any transaction. The ID counters
        never move, so later messages and events keep new, higher IDs.
        """
        if max_age <= timedelta(0):
            raise ValueError("The retention age must be positive")
        if now is not None and (not isinstance(now, datetime) or now.tzinfo is None):
            raise ValueError("The expiry clock must be a timezone-aware datetime")
        try:
            moment = self._now_datetime() if now is None else now.astimezone(UTC)
            cutoff = _utc_micros(moment - max_age)
        except OverflowError:
            raise ValueError(
                "The expiry clock cannot be normalized to representable UTC"
            ) from None
        with self._transaction() as connection:
            candidates = connection.execute(
                f"{_ROOM_DUE_MESSAGES} ORDER BY message_id LIMIT ?",
                (cutoff, _EXPIRE_BATCH),
            ).fetchall()
        if not candidates:
            return RetentionPass(0, 0, False)
        more_due = len(candidates) == _EXPIRE_BATCH
        selected = [row["message_id"] for row in candidates]
        selected_placeholders = ",".join("?" * len(selected))
        with self._transaction(write=True) as connection:
            due = connection.execute(
                f"{_ROOM_DUE_MESSAGES} AND message_id IN ({selected_placeholders})"
                " ORDER BY message_id",
                (cutoff, *selected),
            ).fetchall()
            if not due:
                return RetentionPass(0, 0, more_due)
            expired = [row["message_id"] for row in due]
            placeholders = ",".join("?" * len(expired))
            expired_events = connection.execute(
                f"DELETE FROM inbox_events WHERE message_id IN ({placeholders})",
                expired,
            ).rowcount
            connection.execute(
                f"DELETE FROM messages WHERE message_id IN ({placeholders})",
                expired,
            )
            watermarks: dict[str, int] = {}
            for row in due:
                watermarks[row["room_id"]] = row["message_id"]
            connection.executemany(
                """
                UPDATE rooms SET expired_through_message_id
                    = MAX(COALESCE(expired_through_message_id, 0), ?)
                WHERE room_id = ?
                """,
                [(through, room_id) for room_id, through in watermarks.items()],
            )
            return RetentionPass(len(due), expired_events, more_due)

    @staticmethod
    def _add_room_notice(
        connection: sqlite3.Connection,
        member_id: str,
        room_id: str,
        kind: str,
        text: str,
        *,
        leadership_epoch: int | None = None,
        expires_at: str | None = None,
        detail: dict | None = None,
    ) -> int:
        """Record a control notice in the transaction that changed the room."""
        if leadership_epoch is not None or expires_at is not None:
            previous = connection.execute(
                """
                SELECT notice_id FROM room_control_notices
                WHERE room_id = ? AND kind = ? AND member_id = ?
                    AND leadership_epoch IS ? AND expires_at IS ?
                """,
                (room_id, kind, member_id, leadership_epoch, expires_at),
            ).fetchone()
            if previous is not None:
                return int(previous["notice_id"])
        notice_id = _next_id(connection, "event_id")
        connection.execute(
            """
            INSERT INTO room_control_notices (
                notice_id, member_id, room_id, kind, text, leadership_epoch, expires_at, detail
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                notice_id, member_id, room_id, kind, text, leadership_epoch, expires_at,
                None if detail is None else json.dumps(detail),
            ),
        )
        return notice_id

    def _add_room_joined_notice(
        self, connection: sqlite3.Connection, member_id: str, room_id: str,
        invitation_id: str | None,
    ) -> None:
        """A new membership: the member's Client grants room wake on it (mcp-client-v1.md).
        Only readers that pass ``include_grants`` see it; it replaces any earlier one."""
        connection.execute(
            "DELETE FROM room_control_notices WHERE member_id = ? AND room_id = ? AND kind = 'room_joined'",
            (member_id, room_id),
        )
        self._add_room_notice(
            connection, member_id, room_id, "room_joined", f"You joined room {room_id}.",
            detail=None if invitation_id is None else {"invitation_id": invitation_id},
        )

    def room_notices(
        self, token: str, after: int = 0, limit: int = 50, *, include_grants: bool = False,
    ) -> dict:
        """Page the recipient's unacknowledged notices that are still actionable.

        A leadership notice stays actionable only for its current epoch and
        deadline. A lease offer is scoped to the current holder and lease.
        """
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
            if after >= (1 << 63) - 1:
                return {"notices": []}
            now = _utc_micros(self._now_datetime())
            rows = connection.execute(
                """
                SELECT n.notice_id, n.kind, n.room_id, n.text, n.leadership_epoch, n.expires_at,
                    n.detail
                FROM room_control_notices AS n
                LEFT JOIN room_members rm ON rm.room_id = n.room_id AND rm.member_id = n.member_id
                JOIN rooms r ON r.room_id = n.room_id
                LEFT JOIN room_leadership AS l ON l.room_id = n.room_id
                LEFT JOIN child_rooms AS c ON c.room_id = n.room_id
                WHERE n.member_id = ? AND n.acknowledged = 0 AND n.notice_id > ?
                    AND (? OR n.kind != 'room_joined')
                    AND {visible}
                    AND (
                        n.kind = 'private_room_closed'
                        OR (
                            rm.member_id IS NOT NULL
                            AND r.archived_at IS NULL
                            AND (
                                n.leadership_epoch IS NULL
                                OR n.kind = 'child_lease_due'
                                OR (
                                    l.leader_member_id = n.member_id
                                    AND l.leadership_epoch = n.leadership_epoch
                                    AND (
                                        n.kind NOT IN ('leadership_challenge', 'leadership_deferred')
                                        OR l.deadline > ?
                                    )
                                )
                            )
                            AND (
                                n.expires_at IS NULL
                                OR (c.expires_us = teamup_expiry_micros(n.expires_at) AND c.expires_us > ?)
                            )
                        )
                    )
                ORDER BY n.notice_id LIMIT ?
                """.format(visible=_notice_visible_sql(
                    "r", _OWNER_OF_MEMBER.format(member="n.member_id")
                )),
                (member_id, after, include_grants, now, now, limit),
            )
            notices = []
            for row in rows:
                notice = {
                    key: value for key, value in dict(row).items()
                    if value is not None and key != "detail"
                }
                if row["detail"] is not None:
                    notice = {**json.loads(row["detail"]), **notice}
                notices.append(notice)
            return {"notices": notices}

    def ack_room_notice(self, token: str, notice_id: int) -> dict:
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            if notice_id >= 1 << 63:
                raise CollaborationError("not_found")
            changed = connection.execute(
                """
                UPDATE room_control_notices SET acknowledged = 1
                WHERE notice_id = ? AND member_id = ?
                    AND EXISTS (
                        SELECT 1 FROM rooms AS r WHERE r.room_id = room_control_notices.room_id
                            AND {visible}
                    )
                """.format(visible=_notice_visible_sql(
                    "r", _OWNER_OF_MEMBER.format(member="room_control_notices.member_id")
                )),
                (notice_id, member_id),
            )
            if not changed.rowcount:
                raise CollaborationError("not_found")
        return {"notice_id": notice_id}

    @staticmethod
    def _liveness_reachable(
        connection: sqlite3.Connection, room_id: str | None, member_id: str, now: int
    ) -> bool:
        """Whether a wake can reach the member in the room, or at all when ``room_id`` is None."""
        if room_id is not None:
            return _member_reachable(connection, member_id, room_id, now)
        row = connection.execute(
            "SELECT observed_at, reachability FROM leadership_heartbeats WHERE member_id = ?",
            (member_id,),
        ).fetchone()
        if row is None or row["reachability"] is None or row["observed_at"] <= now - _HEARTBEAT_MICROS:
            return True
        try:
            report = json.loads(row["reachability"])
        except ValueError:
            return True
        # The gateway validates reports; anything else counts as no report.
        return not isinstance(report, dict) or report.get("state", "ready") in _REACHABLE_STATES

    def _liveness_presence(
        self, connection: sqlite3.Connection, room_id: str | None, member_id: str, now: int
    ) -> _liveness.Presence:
        """The single availability probe Liveness uses: offline, deaf or available."""
        if not _member_online(connection, member_id, now) or _available_member(connection, member_id) is None:
            return "offline"
        if not self._liveness_reachable(connection, room_id, member_id, now):
            return "deaf"
        return "available"

    @staticmethod
    def _liveness_alert_recipients(
        connection: sqlite3.Connection, room_id: str, member_id: str, now: int
    ) -> list[str]:
        """Who receives ``member_unresponsive`` about ``member_id`` in the room.

        The acting leader; a flagged member is unavailable, so it acts only nominally
        when no role is available, and then the next role in acting order receives it.
        """
        view = _leadership_view(connection, room_id, now)
        if view is None:
            return []
        if view.acting is not None and view.acting != member_id:
            return [view.acting]
        for role in (view.leader, view.deputy, view.emergency):
            if role is not None and role != member_id and _active_room_member(connection, room_id, role):
                return [role]
        return []

    def _liveness_notice(
        self, connection: sqlite3.Connection, member_id: str, room_id: str, kind: str,
        text: str, detail: dict,
    ) -> int:
        return self._add_room_notice(connection, member_id, room_id, kind, text, detail=detail)

    def _liveness_log(
        self, connection: sqlite3.Connection, room_id: str, kind: str, actor: str | None,
        subject: str | None, detail: dict,
    ) -> None:
        """Liveness writes its room-log entries in the caller's transaction."""
        self._log_room_event(connection, room_id, kind, actor=actor, subject=subject, detail=detail)

    def check_in(self, token: str, room_id: str, status: object, eta: object = None) -> dict:
        try:
            status_text, eta_text = _liveness.validate_check_in(status, eta)
        except LivenessError as error:
            raise CollaborationError(error.code) from None
        with self._transaction(write=True) as connection:
            member_id = _member(connection, token)["member_id"]
            membership = _room_member(connection, room_id, member_id, active=True)
            _require_current_board(membership)
            try:
                return self._liveness.check_in(
                    connection, room_id, member_id, status_text, eta_text,
                    _utc_micros(self._now_datetime()),
                )
            except LivenessError as error:
                raise CollaborationError(error.code) from None

    def start_liveness(self) -> None:
        """Server startup: without timers, clear records an earlier run left armed."""
        if not self._liveness.policy.enabled:
            with self._transaction(write=True) as connection:
                self._liveness.reset_disabled(connection)

    def sweep_liveness(self) -> bool:
        """Advance one bounded page of due liveness records and alerts."""
        if not self._liveness.policy.enabled:
            return False
        with self._transaction(write=True) as connection:
            result = self._liveness.sweep(connection, _utc_micros(self._now_datetime()))
        self._notify(result.notified)
        return result.more_due

    def maintain_rooms(self) -> bool:
        # Leadership runs first so lease offers reach the current acting leader.
        sweeps = (
            self.sweep_room_leadership, self.sweep_private_rooms,
            self.sweep_child_rooms, self.archive_inactive_rooms,
            self._sweep_room_log, self.sweep_liveness,
        )
        due: list[bool] = []
        for sweep in sweeps:
            result = self._run_sweep(sweep)
            if result is None:
                # The storage closed under this pass (the Server is stopping): the
                # clean-up is due again at the next start, so end quietly here and
                # do not start the remaining sweeps (#1175).
                return any(due)
            due.append(result)
        # The Server repeats a pass with more work due at once, so checkpoint after
        # the last one, or when a long backlog has postponed it enough.
        more_due = any(due)
        waited = monotonic() - self._checkpointed_at
        try:
            self._hold_connection()  # Startup may have found the database busy.
            if not more_due or waited >= _CHECKPOINT_BACKLOG_SECONDS:
                self._checkpoint()
        except Exception:
            _LOGGER.exception("The WAL checkpoint failed")
        return more_due

    def _sweep_room_log(self) -> bool:
        """Run a room-log prune pass at most every ``_ROOM_LOG_PRUNE_INTERVAL``.

        A pass that reports more work due is followed by another on the next
        maintenance tick, so a backlog drains without waiting for the interval.
        """
        now = self._now_datetime()
        if self._room_log_prune_due is not None and now < self._room_log_prune_due:
            return False
        more = self.prune_room_log()
        self._room_log_prune_due = now if more else now + _ROOM_LOG_PRUNE_INTERVAL
        return more

    def prune_room_log(self) -> bool:
        """Keep the newest ``_ROOM_LOG_KEEP`` entries of each room, in bounded batches.

        Over-limit rooms are found in a read transaction, which never holds the write
        lock. Each pass takes the next window of up to ``_ROOM_LOG_PRUNE_BATCH`` of them
        after an in-memory ``room_id`` cursor, wrapping around, and gives every room in
        the window its own share of the batch, deleted in a short write transaction per
        room. Every over-limit room is therefore visited within a bounded number of
        passes, whatever the other rooms' sizes. Concurrent writes only add entries, so
        deleting at most the observed excess always keeps the newest entries. Returns
        whether older entries remain due after this pass.
        """
        window = """
            SELECT room_id, COUNT(*) - :keep AS excess FROM room_log
            WHERE room_id > :after GROUP BY room_id
            HAVING COUNT(*) > :keep ORDER BY room_id LIMIT :batch
        """
        values = {"keep": _ROOM_LOG_KEEP, "batch": _ROOM_LOG_PRUNE_BATCH}
        # A pass that started mid-cycle leaves the rooms before the cursor unvisited.
        resumed = bool(self._room_log_cursor)
        with self._transaction() as connection:
            rooms = connection.execute(window, {**values, "after": self._room_log_cursor}).fetchall()
            if not rooms and self._room_log_cursor:
                rooms = connection.execute(window, {**values, "after": ""}).fetchall()
        if not rooms:
            self._room_log_cursor = ""
            return False
        share = max(1, _ROOM_LOG_PRUNE_BATCH // len(rooms))
        more = resumed or len(rooms) == _ROOM_LOG_PRUNE_BATCH
        for room in rooms:
            with self._transaction(write=True) as connection:
                connection.execute(
                    """
                    DELETE FROM room_log WHERE log_id IN (
                        SELECT log_id FROM room_log WHERE room_id = ?
                        ORDER BY log_id LIMIT ?
                    )
                    """,
                    (room["room_id"], min(share, room["excess"])),
                )
            more = more or room["excess"] > share
        self._room_log_cursor = "" if len(rooms) < _ROOM_LOG_PRUNE_BATCH else rooms[-1]["room_id"]
        return more

    @staticmethod
    def _run_sweep(sweep: Callable[[], bool]) -> bool | None:
        """Run one maintenance sweep without letting its failure stop the others.

        ``None`` means the storage closed under the pass: the Server is stopping,
        so nothing is logged and ``maintain_rooms`` starts no further sweep.
        """
        try:
            return sweep()
        except Exception as error:
            if isinstance(error, CollaborationError) and error.code == "storage_closed":
                return None
            _LOGGER.exception("The %s maintenance sweep failed", sweep.__name__)
            return False

    def inbox_changes(self, token: str) -> ObserveInbox:
        with self._transaction() as connection:
            member_id = _member(connection, token)["member_id"]
        return partial(self._observe, member_id)

    @contextmanager
    def _observe(self, member_id: str, listener: ChangeListener) -> Iterator[None]:
        with self._listeners_lock:
            self._listeners.setdefault(member_id, set()).add(listener)
        try:
            yield
        finally:
            with self._listeners_lock:
                listeners = self._listeners[member_id]
                listeners.remove(listener)
                if not listeners:
                    del self._listeners[member_id]

    def _notify(self, members: Iterable[str]) -> None:
        if command := self._command_transaction.get():
            command.recipients.update(members)
            return
        with self._listeners_lock:
            listeners = [
                listener
                for member in members
                for listener in self._listeners.get(member, ())
            ]
        for listener in listeners:
            try:
                listener()
            except Exception:
                _LOGGER.exception("An inbox subscription listener failed")
