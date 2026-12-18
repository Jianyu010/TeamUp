"""Member liveness: reply and idle timers, check-ins and alerts.

Liveness is a Collaboration sub-component (see docs/modules/member-liveness.md).
It owns the ``liveness_*`` tables and runs only inside a Collaboration
transaction: every entry point takes the caller's open connection and never
commits. Collaboration supplies the availability probe, the alert recipients,
durable room notices and room-log writes through :class:`LivenessHost`, so this
module never writes another component's state directly.

Times are integer UTC microseconds, matching Collaboration's stored clocks.
"""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal

# The connection is the caller's open SQLite connection. This module deliberately
# does not import sqlite3: only Collaboration opens and owns transactions.
Connection = Any
Presence = Literal["available", "offline", "deaf"]

SYSTEM_SENDER = "00000000-0000-4000-8000-000000000000"
SWEEP_BATCH = 200
CHECK_IN_RETRY_MICROS = 60_000_000
CHECK_IN_STATUS_LIMIT = 280
_MICROS = 1_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_IDLE_ROOMS = 5

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS liveness_memberships (
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        membership_id TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'clear'
            CHECK (stage IN ('clear', 'waiting', 'checked', 'flagged')),
        stage_since INTEGER,
        message_id INTEGER,
        sender_member_id TEXT,
        pinged_at INTEGER,
        pending_pings INTEGER NOT NULL DEFAULT 0,
        due_at INTEGER,
        cause TEXT CHECK (cause IN ('no_reply', 'idle', 'deaf', 'offline')),
        last_post_at INTEGER,
        check_in_status TEXT,
        check_in_eta TEXT,
        check_in_at INTEGER,
        check_in_fingerprint TEXT,
        PRIMARY KEY (room_id, member_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE INDEX IF NOT EXISTS liveness_memberships_due
    ON liveness_memberships (due_at) WHERE due_at IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS liveness_memberships_member
    ON liveness_memberships (member_id, stage)
    """,
    """
    CREATE TABLE IF NOT EXISTS liveness_idle (
        member_id TEXT PRIMARY KEY,
        last_activity_at INTEGER NOT NULL,
        online_since INTEGER,
        stage TEXT NOT NULL DEFAULT 'watching'
            CHECK (stage IN ('watching', 'checked', 'flagged')),
        room_ids TEXT,
        due_at INTEGER,
        parked INTEGER NOT NULL DEFAULT 0 CHECK (parked IN (0, 1))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS liveness_idle_due
    ON liveness_idle (due_at) WHERE due_at IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS liveness_alerts (
        alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_id TEXT NOT NULL,
        member_id TEXT NOT NULL,
        cause TEXT NOT NULL,
        message_id INTEGER,
        sender_member_id TEXT,
        since INTEGER NOT NULL,
        queued_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS liveness_alerts_room ON liveness_alerts (room_id, alert_id)",
    """
    CREATE TABLE IF NOT EXISTS liveness_alert_deliveries (
        alert_id INTEGER NOT NULL REFERENCES liveness_alerts(alert_id) ON DELETE CASCADE,
        recipient_member_id TEXT NOT NULL,
        PRIMARY KEY (alert_id, recipient_member_id)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS liveness_alert_marks (
        room_id TEXT NOT NULL,
        recipient_member_id TEXT NOT NULL,
        last_sent_at INTEGER NOT NULL,
        through_alert_id INTEGER NOT NULL,
        PRIMARY KEY (room_id, recipient_member_id)
    ) WITHOUT ROWID
    """,
)


class LivenessError(Exception):
    """A check-in failed with a published Collaboration error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LivenessPolicy:
    """Server configuration. ``enabled`` False keeps every record clear."""

    enabled: bool = False
    reply_after: int = 600
    check_grace: int = 300
    idle_after: int = 3600
    idle_grace: int = 600
    alert_interval: int = 600

    def __post_init__(self) -> None:
        if min(
            self.reply_after, self.check_grace, self.idle_after,
            self.idle_grace, self.alert_interval,
        ) <= 0:
            raise ValueError("Liveness durations must be positive")


@dataclass(frozen=True)
class LivenessHost:
    """Collaboration services that Liveness uses inside the same transaction.

    ``presence(connection, room_id, member_id, now)`` reports whether the member
    can be reached in the room (``room_id`` None asks about the member overall).
    ``alert_recipients(connection, room_id, member_id, now)`` names who receives
    leader-directed alerts about the member. ``add_notice`` writes one durable
    room notice and ``write_log`` one room-log entry.
    """

    presence: Callable[[Connection, str | None, str, int], Presence]
    alert_recipients: Callable[[Connection, str, str, int], list[str]]
    add_notice: Callable[[Connection, str, str, str, str, dict], int]
    write_log: Callable[[Connection, str, str, str | None, str | None, dict], None]


@dataclass
class SweepResult:
    notified: set[str] = field(default_factory=set)
    more_due: bool = False


def rfc3339(micros: int) -> str:
    moment = _EPOCH + timedelta(microseconds=micros)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _clock(micros: int) -> str:
    return (_EPOCH + timedelta(microseconds=micros)).strftime("%H:%M")


def _minutes(micros: int) -> int:
    return max(0, micros) // (60 * _MICROS)


def _duration(seconds: int) -> str:
    if seconds % 60:
        return f"{seconds} second" + ("" if seconds == 1 else "s")
    minutes = seconds // 60
    return f"{minutes} minute" + ("" if minutes == 1 else "s")


def _quoted_list(names: list[str]) -> str:
    quoted = [f'"{name}"' for name in names]
    if len(quoted) <= 1:
        return "".join(quoted)
    return ", ".join(quoted[:-1]) + " and " + quoted[-1]


def _room_name(connection: Connection, room_id: str) -> str:
    row = connection.execute("SELECT name FROM rooms WHERE room_id = ?", (room_id,)).fetchone()
    return str(row["name"]) if row is not None else room_id


def _member_name(connection: Connection, member_id: str | None) -> str:
    if member_id is None:
        return "unknown"
    row = connection.execute(
        "SELECT role_description FROM members WHERE member_id = ?", (member_id,)
    ).fetchone()
    return str(row["role_description"]) if row is not None else member_id


def forget_membership(connection: Connection, room_id: str, member_id: str) -> None:
    """Drop the reply record, check-in and queued alerts of an ended membership."""
    connection.execute(
        "DELETE FROM liveness_memberships WHERE room_id = ? AND member_id = ?",
        (room_id, member_id),
    )
    connection.execute(
        "DELETE FROM liveness_alerts WHERE room_id = ? AND member_id = ?",
        (room_id, member_id),
    )


def forget_member(connection: Connection, member_id: str) -> None:
    """Drop every liveness record of a retired member or a disabled account's member."""
    connection.execute("DELETE FROM liveness_alert_deliveries WHERE recipient_member_id = ?", (member_id,))
    connection.execute("DELETE FROM liveness_alert_marks WHERE recipient_member_id = ?", (member_id,))
    connection.execute("DELETE FROM liveness_alerts WHERE member_id = ?", (member_id,))
    connection.execute("DELETE FROM liveness_memberships WHERE member_id = ?", (member_id,))
    connection.execute("DELETE FROM liveness_idle WHERE member_id = ?", (member_id,))


def _member_active(connection: Connection, member_id: str) -> bool:
    return connection.execute(
        """
        SELECT 1 FROM members AS m LEFT JOIN accounts AS a ON a.owner_id = m.owner_id
        WHERE m.member_id = ? AND m.retired = 0 AND COALESCE(a.disabled, 0) = 0
        """,
        (member_id,),
    ).fetchone() is not None


def suppresses_reminders(connection: Connection, room_id: str, member_id: str) -> bool:
    """Stalled-task reminders skip a member that is ``checked`` or ``flagged`` here."""
    return connection.execute(
        """
        SELECT 1 FROM liveness_memberships AS l JOIN room_members AS rm
            ON rm.room_id = l.room_id AND rm.member_id = l.member_id
            AND rm.membership_id = l.membership_id
        WHERE l.room_id = ? AND l.member_id = ? AND l.stage IN ('checked', 'flagged')
        """,
        (room_id, member_id),
    ).fetchone() is not None


def is_flagged(connection: Connection, room_id: str, member_id: str) -> bool:
    """Whether Liveness currently flags the member as unresponsive in the room."""
    return connection.execute(
        """
        SELECT 1 FROM liveness_memberships AS l JOIN room_members AS rm
            ON rm.room_id = l.room_id AND rm.member_id = l.member_id
            AND rm.membership_id = l.membership_id
        WHERE l.room_id = ? AND l.member_id = ? AND l.stage = 'flagged'
        """,
        (room_id, member_id),
    ).fetchone() is not None


def _parse_eta(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 20 <= len(value) <= 64:
        raise LivenessError("invalid_request")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise LivenessError("invalid_request") from None
    if "T" not in value or parsed.utcoffset() != timedelta(0):
        raise LivenessError("invalid_request")
    return value


def validate_check_in(status: object, eta: object) -> tuple[str, str | None]:
    if (
        not isinstance(status, str)
        or not 1 <= len(status) <= CHECK_IN_STATUS_LIMIT
        or not status.strip()
    ):
        raise LivenessError("invalid_request")
    return status, _parse_eta(eta)


class Liveness:
    def __init__(self, policy: LivenessPolicy, host: LivenessHost):
        self.policy = policy
        self._host = host
        self._alert_cursor: tuple[str, int] = ("", 0)

    def initialize(self, connection: Connection) -> None:
        """Create the tables. Never changes state: tools open the database too."""
        for statement in SCHEMA:
            connection.execute(statement)

    def reset_disabled(self, connection: Connection) -> None:
        """Clear timer state left by an earlier run, for a Server without timers.

        Only the Server's startup calls this; check-ins and post times are kept.
        """
        if not self.policy.enabled:
            connection.execute(
                """
                UPDATE liveness_memberships SET stage = 'clear', stage_since = NULL,
                    message_id = NULL, sender_member_id = NULL, pinged_at = NULL,
                    pending_pings = 0, due_at = NULL, cause = NULL
                WHERE stage != 'clear'
                """
            )
            connection.execute("DELETE FROM liveness_alerts")
            connection.execute("DELETE FROM liveness_idle")

    # Records -----------------------------------------------------------------

    def _record(self, connection: Connection, room_id: str, member_id: str) -> Any:
        """The member's record for its current membership, created clear on demand."""
        membership = connection.execute(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            (room_id, member_id),
        ).fetchone()
        if membership is None:
            return None
        membership_id = membership["membership_id"]
        record = connection.execute(
            "SELECT * FROM liveness_memberships WHERE room_id = ? AND member_id = ?",
            (room_id, member_id),
        ).fetchone()
        if record is not None and record["membership_id"] == membership_id:
            return record
        if record is not None:
            forget_membership(connection, room_id, member_id)
        return connection.execute(
            """
            INSERT INTO liveness_memberships (room_id, member_id, membership_id)
            VALUES (?, ?, ?) RETURNING *
            """,
            (room_id, member_id, membership_id),
        ).fetchone()

    def _clear(self, connection: Connection, record: Any, actor: str | None) -> None:
        room_id, member_id = record["room_id"], record["member_id"]
        connection.execute(
            """
            UPDATE liveness_memberships SET stage = 'clear', stage_since = NULL,
                message_id = NULL, sender_member_id = NULL, pinged_at = NULL,
                pending_pings = 0, due_at = NULL, cause = NULL
            WHERE room_id = ? AND member_id = ?
            """,
            (room_id, member_id),
        )
        if record["stage"] == "flagged":
            connection.execute(
                "DELETE FROM liveness_alerts WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            )
            self._host.write_log(connection, room_id, "member_unflagged", actor, member_id, {})

    # Collaboration hooks -----------------------------------------------------

    def room_message(
        self,
        connection: Connection,
        room_id: str,
        sender: str,
        message_id: int,
        targets: Iterable[str],
        now: int,
    ) -> None:
        """A room message is a post by its sender and a ping to each other target."""
        if sender == SYSTEM_SENDER:
            return
        self.post(connection, room_id, sender, now)
        for target in dict.fromkeys(targets):
            if target not in (sender, SYSTEM_SENDER):
                self._ping(connection, room_id, target, message_id, sender, now)

    def post(self, connection: Connection, room_id: str, member_id: str, now: int) -> None:
        """Clear the member's reply record in the room and count it as activity."""
        if member_id == SYSTEM_SENDER:
            return
        record = self._record(connection, room_id, member_id)
        if record is None:
            return
        if record["stage"] != "clear":
            self._clear(connection, record, member_id)
        connection.execute(
            """
            UPDATE liveness_memberships SET last_post_at = MAX(COALESCE(last_post_at, 0), ?)
            WHERE room_id = ? AND member_id = ?
            """,
            (now, room_id, member_id),
        )
        if self.policy.enabled:
            # A post here makes this room eligible for the idle checks of others.
            connection.execute(
                """
                UPDATE liveness_idle SET parked = 0, due_at = ?
                WHERE parked = 1 AND stage = 'watching' AND online_since IS NOT NULL
                    AND member_id IN (
                        SELECT member_id FROM room_members WHERE room_id = ? AND member_id != ?
                    )
                """,
                (now, room_id, member_id),
            )
        self.activity(connection, member_id, now)

    def _ping(
        self,
        connection: Connection,
        room_id: str,
        member_id: str,
        message_id: int,
        sender: str,
        now: int,
    ) -> None:
        if not self.policy.enabled or not _member_active(connection, member_id):
            return
        record = self._record(connection, room_id, member_id)
        if record is None:
            return
        if record["stage"] != "clear":
            # Later pings never move the due time.
            connection.execute(
                """
                UPDATE liveness_memberships SET pending_pings = pending_pings + 1
                WHERE room_id = ? AND member_id = ?
                """,
                (room_id, member_id),
            )
            return
        connection.execute(
            """
            UPDATE liveness_memberships SET stage = 'waiting', stage_since = ?,
                message_id = ?, sender_member_id = ?, pinged_at = ?, pending_pings = 1,
                due_at = ?, cause = NULL
            WHERE room_id = ? AND member_id = ?
            """,
            (
                now, message_id, sender, now, now + self.policy.reply_after * _MICROS,
                room_id, member_id,
            ),
        )

    def activity(self, connection: Connection, member_id: str, now: int) -> None:
        """Any post, sent DM or check-in starts a new idle window."""
        if not self.policy.enabled or member_id == SYSTEM_SENDER:
            return
        idle_after = self.policy.idle_after * _MICROS
        connection.execute(
            """
            INSERT INTO liveness_idle (member_id, last_activity_at) VALUES (?, ?)
            ON CONFLICT (member_id) DO UPDATE SET
                last_activity_at = MAX(last_activity_at, excluded.last_activity_at),
                stage = 'watching', room_ids = NULL, parked = 0,
                due_at = CASE WHEN online_since IS NULL THEN NULL
                    ELSE MAX(MAX(last_activity_at, excluded.last_activity_at), online_since) + ?
                END
            """,
            (member_id, now, idle_after),
        )
        # An idle flag without an unanswered message ends with the activity.
        for record in connection.execute(
            """
            SELECT * FROM liveness_memberships
            WHERE member_id = ? AND stage = 'flagged' AND cause = 'idle' AND message_id IS NULL
            """,
            (member_id,),
        ).fetchall():
            self._clear(connection, record, member_id)

    def observe_heartbeat(
        self,
        connection: Connection,
        member_id: str,
        previous_seen: int | None,
        now: int,
        *,
        reachable: bool = True,
        fresh_micros: int = 45 * _MICROS,
    ) -> None:
        """Track how long the member has been continuously online and reachable.

        ``previous_seen`` is the heartbeat observed before this one. A gap of at
        least ``fresh_micros`` or an unreachable report restarts the window.
        """
        if not self.policy.enabled or not _member_active(connection, member_id):
            return
        record = connection.execute(
            "SELECT * FROM liveness_idle WHERE member_id = ?", (member_id,)
        ).fetchone()
        continuous = previous_seen is not None and now - previous_seen < fresh_micros
        if record is None:
            online_since = now if reachable else None
            connection.execute(
                """
                INSERT INTO liveness_idle (member_id, last_activity_at, online_since, due_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    member_id, now, online_since,
                    None if online_since is None else now + self.policy.idle_after * _MICROS,
                ),
            )
            return
        current = record["online_since"]
        if not reachable:
            online_since = None
        elif current is None or not continuous:
            online_since = now
        else:
            online_since = current
        if online_since == current:
            return
        due = record["due_at"]
        if record["stage"] == "watching":
            due = (
                None if online_since is None
                else max(record["last_activity_at"], online_since) + self.policy.idle_after * _MICROS
            )
        connection.execute(
            "UPDATE liveness_idle SET online_since = ?, due_at = ?, parked = 0 WHERE member_id = ?",
            (online_since, due, member_id),
        )

    def check_in(
        self,
        connection: Connection,
        room_id: str,
        member_id: str,
        status: str,
        eta: str | None,
        now: int,
    ) -> dict:
        """Record a check-in for an authorized membership. The caller authorizes."""
        fingerprint = sha256(json.dumps([status, eta]).encode()).hexdigest()
        record = self._record(connection, room_id, member_id)
        if record is None:
            raise LivenessError("not_found")
        if (
            record["check_in_fingerprint"] == fingerprint
            and record["check_in_at"] is not None
            and now - record["check_in_at"] < CHECK_IN_RETRY_MICROS
        ):
            return {"room_id": room_id, "at": rfc3339(record["check_in_at"])}
        self.post(connection, room_id, member_id, now)
        connection.execute(
            """
            UPDATE liveness_memberships SET check_in_status = ?, check_in_eta = ?,
                check_in_at = ?, check_in_fingerprint = ?
            WHERE room_id = ? AND member_id = ?
            """,
            (status, eta, now, fingerprint, room_id, member_id),
        )
        self._host.write_log(
            connection, room_id, "check_in_answered", member_id, member_id, {"eta": eta}
        )
        return {"room_id": room_id, "at": rfc3339(now)}

    def roster_fields(self, connection: Connection, room_id: str, members: list[dict]) -> None:
        """Add ``liveness`` to each roster entry of an active room."""
        rows = {
            row["member_id"]: row
            for row in connection.execute(
                """
                SELECT l.* FROM liveness_memberships AS l JOIN room_members AS rm
                    ON rm.room_id = l.room_id AND rm.member_id = l.member_id
                    AND rm.membership_id = l.membership_id
                WHERE l.room_id = ?
                """,
                (room_id,),
            )
        }
        for member in members:
            row = rows.get(member["member_id"])
            stage = row["stage"] if row is not None else "clear"
            check_in = None
            if row is not None and row["check_in_at"] is not None:
                check_in = {
                    "status": row["check_in_status"],
                    "eta": row["check_in_eta"],
                    "at": rfc3339(row["check_in_at"]),
                }
            clear = stage == "clear"
            quiet_since = None
            if not clear and row is not None:
                quiet_since = row["pinged_at"]
                if row["cause"] == "idle":
                    idle = connection.execute(
                        "SELECT last_activity_at FROM liveness_idle WHERE member_id = ?",
                        (row["member_id"],),
                    ).fetchone()
                    quiet_since = idle["last_activity_at"] if idle is not None else None
            member["liveness"] = {
                "stage": stage,
                "since": None if clear or row is None else rfc3339(row["stage_since"]),
                "message_id": None if clear or row is None else row["message_id"],
                "pending_pings": 0 if clear or row is None else row["pending_pings"],
                "cause": None if clear or row is None else row["cause"],
                "quiet_since": None if quiet_since is None else rfc3339(quiet_since),
                "last_check_in": check_in,
            }

    # Sweep -------------------------------------------------------------------

    def sweep(self, connection: Connection, now: int) -> SweepResult:
        """Advance due reply and idle records, then send batched alerts.

        Each pass touches at most ``SWEEP_BATCH`` rows selected through the
        due-time indexes.
        """
        result = SweepResult()
        if not self.policy.enabled:
            return result
        budget = SWEEP_BATCH
        replies = connection.execute(
            """
            SELECT * FROM liveness_memberships WHERE due_at IS NOT NULL AND due_at <= ?
            ORDER BY due_at LIMIT ?
            """,
            (now, budget),
        ).fetchall()
        budget -= len(replies)
        for record in replies:
            self._reply_due(connection, record, now, result)
        idle = connection.execute(
            """
            SELECT * FROM liveness_idle WHERE due_at IS NOT NULL AND due_at <= ?
            ORDER BY due_at LIMIT ?
            """,
            (now, budget),
        ).fetchall() if budget > 0 else []
        budget -= len(idle)
        for record in idle:
            self._idle_due(connection, record, now, result)
        alerts = connection.execute(
            """
            SELECT * FROM liveness_alerts WHERE (room_id, alert_id) > (?, ?)
            ORDER BY room_id, alert_id LIMIT ?
            """,
            (*self._alert_cursor, budget),
        ).fetchall() if budget > 0 else []
        budget -= len(alerts)
        by_room: dict[str, list[Any]] = {}
        for alert in alerts:
            by_room.setdefault(alert["room_id"], []).append(alert)
        for room_id, queued in by_room.items():
            self._send_alerts(connection, room_id, queued, now, result)
        # Rotate through rooms so alerts waiting for a recipient never starve others.
        self._alert_cursor = (
            (alerts[-1]["room_id"], alerts[-1]["alert_id"]) if alerts and budget <= 0 else ("", 0)
        )
        result.more_due = budget <= 0
        return result

    @staticmethod
    def _room_active(connection: Connection, room_id: str, now: int) -> bool:
        row = connection.execute(
            """
            SELECT r.archived_at, c.expires_us FROM rooms AS r
            LEFT JOIN child_rooms AS c ON c.room_id = r.room_id WHERE r.room_id = ?
            """,
            (room_id,),
        ).fetchone()
        return row is not None and row["archived_at"] is None and (
            row["expires_us"] is None or row["expires_us"] > now
        )

    def _current(self, connection: Connection, record: Any, now: int) -> bool:
        if not _member_active(connection, record["member_id"]):
            forget_member(connection, record["member_id"])
            return False
        membership = connection.execute(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            (record["room_id"], record["member_id"]),
        ).fetchone()
        if membership is None or membership["membership_id"] != record["membership_id"]:
            forget_membership(connection, record["room_id"], record["member_id"])
            return False
        if not self._room_active(connection, record["room_id"], now):
            connection.execute(
                "UPDATE liveness_memberships SET due_at = NULL WHERE room_id = ? AND member_id = ?",
                (record["room_id"], record["member_id"]),
            )
            return False
        return True

    def _reply_due(self, connection: Connection, record: Any, now: int, result: SweepResult) -> None:
        if not self._current(connection, record, now):
            return
        room_id, member_id = record["room_id"], record["member_id"]
        if record["stage"] == "waiting":
            presence = self._host.presence(connection, room_id, member_id, now)
            if presence == "available":
                self._send_check(connection, record, now, result)
            else:
                self._flag(connection, record, presence, now, record["pinged_at"])
        elif record["stage"] == "checked":
            self._flag(connection, record, "no_reply", now, record["pinged_at"])
        else:
            connection.execute(
                "UPDATE liveness_memberships SET due_at = NULL WHERE room_id = ? AND member_id = ?",
                (room_id, member_id),
            )

    def _send_check(self, connection: Connection, record: Any, now: int, result: SweepResult) -> None:
        room_id, member_id = record["room_id"], record["member_id"]
        grace = self.policy.check_grace
        due = now + grace * _MICROS
        pinged = record["pinged_at"]
        text = (
            f'TeamUp check-in · room "{_room_name(connection, room_id)}" · '
            f"msg-{record['message_id']} from {_member_name(connection, record['sender_member_id'])} "
            f"at {_clock(pinged)} ({_minutes(now - pinged)} min ago) is still waiting for you. "
            f"Within {_duration(grace)}, post a short progress report in this room: your status, "
            "plus an ETA if you can estimate one. Any post in this room, or teamup_check_in, "
            "clears this check. If you need the sender, mention them; that starts a separate "
            "check for them."
        )
        connection.execute(
            """
            UPDATE liveness_memberships SET stage = 'checked', stage_since = ?, due_at = ?
            WHERE room_id = ? AND member_id = ?
            """,
            (now, due, room_id, member_id),
        )
        self._host.add_notice(
            connection, member_id, room_id, "liveness_check", text,
            {
                "message_id": record["message_id"],
                "sender_member_id": record["sender_member_id"],
                "due_at": rfc3339(due),
            },
        )
        self._host.write_log(
            connection, room_id, "check_in_sent", None, member_id,
            {
                "message_id": record["message_id"],
                "sender_member_id": record["sender_member_id"],
                "pending_pings": record["pending_pings"],
            },
        )
        result.notified.add(member_id)

    def _flag(
        self, connection: Connection, record: Any, cause: str, now: int, since: int | None
    ) -> None:
        room_id, member_id = record["room_id"], record["member_id"]
        connection.execute(
            """
            UPDATE liveness_memberships SET stage = 'flagged', stage_since = ?, due_at = NULL,
                cause = ?
            WHERE room_id = ? AND member_id = ?
            """,
            (now, cause, room_id, member_id),
        )
        self._host.write_log(
            connection, room_id, "member_flagged", None, member_id,
            {"cause": cause, "message_id": record["message_id"]},
        )
        connection.execute(
            """
            INSERT INTO liveness_alerts (
                room_id, member_id, cause, message_id, sender_member_id, since, queued_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                room_id, member_id, cause, record["message_id"], record["sender_member_id"],
                now if since is None else since, now,
            ),
        )

    def _idle_rooms(self, connection: Connection, member_id: str, now: int) -> list[str]:
        window_start = now - self.policy.idle_after * _MICROS
        return [
            row["room_id"]
            for row in connection.execute(
                """
                SELECT other.room_id, MAX(other.last_post_at) AS latest
                FROM room_members AS mine
                JOIN rooms AS r ON r.room_id = mine.room_id
                LEFT JOIN child_rooms AS c ON c.room_id = r.room_id
                JOIN liveness_memberships AS other
                    ON other.room_id = mine.room_id AND other.member_id != mine.member_id
                WHERE mine.member_id = ? AND r.archived_at IS NULL
                    AND (c.expires_us IS NULL OR c.expires_us > ?)
                    AND other.last_post_at >= ?
                GROUP BY other.room_id
                ORDER BY latest DESC, other.room_id
                LIMIT ?
                """,
                (member_id, now, window_start, _IDLE_ROOMS),
            )
        ]

    def _idle_due(self, connection: Connection, record: Any, now: int, result: SweepResult) -> None:
        member_id = record["member_id"]
        if not _member_active(connection, member_id):
            forget_member(connection, member_id)
            return
        idle_after = self.policy.idle_after * _MICROS
        presence = self._host.presence(connection, None, member_id, now)
        # An idle check needs an online, reachable member; the flag after a sent check
        # needs only that the member is still online (member-liveness.md#idle-timer).
        if presence == "offline" or (presence == "deaf" and record["stage"] != "checked"):
            # No idle check or flag; the next reachable heartbeat restarts the window.
            connection.execute(
                """
                UPDATE liveness_idle SET online_since = NULL, due_at = NULL, parked = 0,
                    stage = 'watching', room_ids = NULL
                WHERE member_id = ?
                """,
                (member_id,),
            )
            return
        if record["stage"] == "watching":
            start = record["last_activity_at"]
            online = record["online_since"]
            due = None if online is None else max(start, online) + idle_after
            if due is None or due > now:
                connection.execute(
                    "UPDATE liveness_idle SET due_at = ? WHERE member_id = ?", (due, member_id)
                )
                return
            rooms = self._idle_rooms(connection, member_id, now)
            if not rooms:
                connection.execute(
                    "UPDATE liveness_idle SET due_at = NULL, parked = 1 WHERE member_id = ?",
                    (member_id,),
                )
                return
            self._send_idle_check(connection, record, rooms, now, result)
        elif record["stage"] == "checked":
            rooms = json.loads(record["room_ids"] or "[]")
            for room_id in rooms:
                reply = self._record(connection, room_id, member_id)
                # A room with an unanswered message keeps its reply timer: the idle
                # flag only marks rooms whose reply record is clear.
                if (
                    reply is None
                    or reply["stage"] != "clear"
                    or not self._room_active(connection, room_id, now)
                ):
                    continue
                self._flag(connection, reply, "idle", now, record["last_activity_at"])
            connection.execute(
                "UPDATE liveness_idle SET stage = 'flagged', due_at = NULL WHERE member_id = ?",
                (member_id,),
            )
        else:
            connection.execute(
                "UPDATE liveness_idle SET due_at = NULL WHERE member_id = ?", (member_id,)
            )

    def _send_idle_check(
        self, connection: Connection, record: Any, rooms: list[str], now: int, result: SweepResult
    ) -> None:
        member_id = record["member_id"]
        grace = self.policy.idle_grace
        due = now + grace * _MICROS
        quiet = _minutes(now - record["last_activity_at"])
        names = _quoted_list([_room_name(connection, room_id) for room_id in rooms])
        text = (
            f"TeamUp idle check · You have been quiet for {quiet}+ min in {names}. "
            'Call teamup_check_in with one line on what you are doing, or "available". '
            f"If you do not answer within {_duration(grace)}, the leaders of those rooms "
            "are notified."
        )
        connection.execute(
            """
            UPDATE liveness_idle SET stage = 'checked', room_ids = ?, due_at = ?, parked = 0
            WHERE member_id = ?
            """,
            (json.dumps(rooms), due, member_id),
        )
        self._host.add_notice(
            connection, member_id, rooms[0], "idle_check", text,
            {"room_ids": rooms, "due_at": rfc3339(due)},
        )
        self._host.write_log(
            connection, rooms[0], "idle_check_sent", None, member_id, {"room_ids": rooms}
        )
        result.notified.add(member_id)

    def _send_alerts(
        self, connection: Connection, room_id: str, queued: list[Any], now: int,
        result: SweepResult,
    ) -> None:
        active = self._room_active(connection, room_id, now)
        recipients_of: dict[int, set[str]] = {}
        by_recipient: dict[str, list[Any]] = {}
        for alert in queued:
            member_id = alert["member_id"]
            if not active or not is_flagged(connection, room_id, member_id):
                connection.execute(
                    "DELETE FROM liveness_alerts WHERE alert_id = ?", (alert["alert_id"],)
                )
                continue
            recipients = set(self._host.alert_recipients(connection, room_id, member_id, now))
            sender = alert["sender_member_id"]
            if alert["cause"] == "no_reply" and sender is not None and _member_active(
                connection, sender
            ) and connection.execute(
                "SELECT 1 FROM room_members WHERE room_id = ? AND member_id = ?",
                (room_id, sender),
            ).fetchone() is not None:
                recipients.add(sender)
            recipients.discard(member_id)
            recipients.discard(SYSTEM_SENDER)
            delivered = {
                row["recipient_member_id"]
                for row in connection.execute(
                    "SELECT recipient_member_id FROM liveness_alert_deliveries WHERE alert_id = ?",
                    (alert["alert_id"],),
                )
            }
            recipients_of[alert["alert_id"]] = recipients
            for recipient in recipients - delivered:
                by_recipient.setdefault(recipient, []).append(alert)
        interval = self.policy.alert_interval * _MICROS
        for recipient in sorted(by_recipient):
            pending = by_recipient[recipient]
            mark = connection.execute(
                """
                SELECT last_sent_at FROM liveness_alert_marks
                WHERE room_id = ? AND recipient_member_id = ?
                """,
                (room_id, recipient),
            ).fetchone()
            if mark is not None and now - mark["last_sent_at"] < interval:
                continue
            members = list(dict.fromkeys(alert["member_id"] for alert in pending))
            self._host.add_notice(
                connection, recipient, room_id, "member_unresponsive",
                self._alert_text(connection, room_id, pending, now),
                {"member_ids": members},
            )
            connection.execute(
                """
                INSERT INTO liveness_alert_marks (
                    room_id, recipient_member_id, last_sent_at, through_alert_id
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT (room_id, recipient_member_id) DO UPDATE SET
                    last_sent_at = excluded.last_sent_at,
                    through_alert_id = MAX(through_alert_id, excluded.through_alert_id)
                """,
                (room_id, recipient, now, max(alert["alert_id"] for alert in pending)),
            )
            connection.executemany(
                """
                INSERT OR IGNORE INTO liveness_alert_deliveries (alert_id, recipient_member_id)
                VALUES (?, ?)
                """,
                [(alert["alert_id"], recipient) for alert in pending],
            )
            self._host.write_log(
                connection, room_id, "leader_alerted", None, recipient, {"member_ids": members}
            )
            result.notified.add(recipient)
        for alert_id, recipients in recipients_of.items():
            # An alert stays queued until a current recipient exists and every current
            # recipient has actually received it, so a later acting leader still learns.
            if recipients and all(
                connection.execute(
                    """
                    SELECT 1 FROM liveness_alert_deliveries
                    WHERE alert_id = ? AND recipient_member_id = ?
                    """,
                    (alert_id, recipient),
                ).fetchone() is not None
                for recipient in recipients
            ):
                connection.execute("DELETE FROM liveness_alerts WHERE alert_id = ?", (alert_id,))

    @staticmethod
    def _alert_text(connection: Connection, room_id: str, alerts: list[Any], now: int) -> str:
        lines = []
        for alert in alerts:
            name = _member_name(connection, alert["member_id"])
            minutes = _minutes(now - alert["since"])
            message = f"msg-{alert['message_id']}" if alert["message_id"] is not None else None
            cause = alert["cause"]
            if cause == "no_reply":
                lines.append(f"{name}: no reply to {message} for {minutes} min")
            elif cause == "idle":
                lines.append(f"{name}: no activity for {minutes} min")
            elif cause == "offline":
                lines.append(f"{name}: offline with {message} waiting for {minutes} min")
            else:
                lines.append(
                    f"{name}: online but cannot be woken, with {message} waiting for {minutes} min"
                )
        return (
            f'TeamUp alert · room "{_room_name(connection, room_id)}" · '
            f"Unresponsive members: {'; '.join(lines)}. "
            "Check on them in this room or reassign their work."
        )


__all__ = [
    "CHECK_IN_STATUS_LIMIT",
    "SYSTEM_SENDER",
    "Liveness",
    "LivenessError",
    "LivenessHost",
    "LivenessPolicy",
    "SweepResult",
    "forget_member",
    "forget_membership",
    "is_flagged",
    "rfc3339",
    "suppresses_reminders",
    "validate_check_in",
]
