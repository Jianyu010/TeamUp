"""Owns the durable window and outcome for planned Server maintenance."""

import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, TypedDict, cast, get_args

Outcome = Literal["completed", "rolled_back", "failed"]
OUTCOMES = get_args(Outcome)
_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
    re.IGNORECASE,
)
_COLUMNS = "id, starts_at, ends_at, message, outcome, finished_at, expires_at"
_SELECT = f"SELECT {_COLUMNS} FROM maintenance_notices"


class Notice(TypedDict):
    id: str
    starts_at: str
    ends_at: str
    message: str
    outcome: Outcome | None
    finished_at: str | None
    expires_at: str


class MaintenanceNoticesUnavailable(RuntimeError):
    """The local maintenance state could not be read or written."""


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _timestamp(value: str) -> str:
    if _TIMESTAMP.fullmatch(value):
        try:
            return _stamp(datetime.fromisoformat(value.upper()))
        except (ValueError, OverflowError):
            pass
    raise ValueError("Use an RFC 3339 timestamp with an explicit offset.")


def _validate_id(notice_id: str) -> None:
    if _ID.fullmatch(notice_id) is None:
        raise ValueError("Use 1–128 letters, digits, dots, underscores or hyphens for the notice ID.")


class MaintenanceNotices:
    """Publish, finish, and read notices for one configured Server data path."""

    def __init__(
        self, db_path: str | Path, *, clock: Callable[[], datetime] | None = None
    ):
        db_path = Path(db_path)
        self._path = db_path.parent.resolve() / f"{db_path.name}.maintenance-notices.sqlite3"
        self._clock = clock or (lambda: datetime.now(UTC))

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        try:
            try:
                os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
            with closing(sqlite3.connect(self._path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS maintenance_notices (
                        sequence INTEGER PRIMARY KEY,
                        id TEXT NOT NULL UNIQUE,
                        starts_at TEXT NOT NULL,
                        ends_at TEXT NOT NULL,
                        message TEXT NOT NULL,
                        outcome TEXT,
                        finished_at TEXT,
                        expires_at TEXT NOT NULL
                    )
                """)
                yield connection
        except (OSError, sqlite3.Error) as exc:
            raise MaintenanceNoticesUnavailable("Maintenance notice storage is unavailable.") from exc

    @staticmethod
    def _by_id(connection: sqlite3.Connection, notice_id: str) -> Notice | None:
        row = connection.execute(f"{_SELECT} WHERE id = ?", (notice_id,)).fetchone()
        return cast(Notice, dict(row)) if row is not None else None

    @staticmethod
    def _latest(connection: sqlite3.Connection) -> Notice | None:
        row = connection.execute(f"{_SELECT} ORDER BY sequence DESC LIMIT 1").fetchone()
        return cast(Notice, dict(row)) if row is not None else None

    def current(self) -> Notice | None:
        try:
            if not self._path.exists():
                return None
            with closing(sqlite3.connect(self._path.as_uri() + "?mode=ro", uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                # The first writer can create the file before committing its schema.
                table = connection.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'maintenance_notices'"
                ).fetchone()
                if table is None:
                    return None
                latest = self._latest(connection)
                return latest if latest and latest["expires_at"] > _stamp(self._clock()) else None
        except (OSError, sqlite3.Error) as exc:
            raise MaintenanceNoticesUnavailable("Maintenance notice storage is unavailable.") from exc

    def announce(self, notice_id: str, starts_at: str, ends_at: str, message: str) -> Notice:
        _validate_id(notice_id)
        starts_at, ends_at = _timestamp(starts_at), _timestamp(ends_at)
        message = message.strip()
        if not message or len(message) > 500 or "\x00" in message:
            raise ValueError("Use 1–500 characters of plain text describing the impact.")
        if starts_at >= ends_at:
            raise ValueError("The maintenance start must precede its end.")
        with self._write() as connection:
            existing = self._by_id(connection, notice_id)
            if existing is not None:
                if (existing["starts_at"], existing["ends_at"], existing["message"]) != (
                    starts_at, ends_at, message
                ):
                    raise ValueError("This notice ID was already announced with different details.")
                return existing
            now = _stamp(self._clock())
            if ends_at <= now:
                raise ValueError("The maintenance window must end in the future.")
            latest = self._latest(connection)
            if latest and latest["outcome"] is None and latest["expires_at"] > now:
                raise ValueError("A maintenance notice is already active.")
            connection.execute(
                """
                INSERT INTO maintenance_notices (id, starts_at, ends_at, message, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (notice_id, starts_at, ends_at, message, ends_at),
            )
            return {
                "id": notice_id, "starts_at": starts_at, "ends_at": ends_at, "message": message,
                "outcome": None, "finished_at": None, "expires_at": ends_at,
            }

    def finish(self, notice_id: str, outcome: str) -> Notice:
        _validate_id(notice_id)
        if outcome not in OUTCOMES:
            raise ValueError("Unknown maintenance outcome.")
        with self._write() as connection:
            existing = self._by_id(connection, notice_id)
            if existing is None:
                raise ValueError("Unknown maintenance notice ID.")
            if existing["outcome"] is not None:
                if existing["outcome"] != outcome:
                    raise ValueError("This notice already has a different outcome.")
                return existing
            now = self._clock()
            finished_at, expires_at = _stamp(now), _stamp(now + timedelta(days=1))
            connection.execute(
                """
                UPDATE maintenance_notices SET outcome = ?, finished_at = ?, expires_at = ?
                WHERE id = ?
                """,
                (outcome, finished_at, expires_at, notice_id),
            )
            existing["outcome"] = cast(Outcome, outcome)
            existing["finished_at"] = finished_at
            existing["expires_at"] = expires_at
            return existing
