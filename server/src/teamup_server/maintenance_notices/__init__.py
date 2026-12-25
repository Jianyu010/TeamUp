"""Owns the durable window and outcome for planned Server maintenance."""

import os
import re
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast, get_args

from ..private_paths import (
    PrivatePathError,
    WindowsStorageGuard,
    name_is_absent,
    require_windows_private,
    require_windows_sidecar,
)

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
_JOURNAL_SUFFIXES = ("-journal", "-wal", "-shm")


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


class _StorageGuard(Protocol):
    def verify(self) -> None: ...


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


def _trusted_directory(path: Path, user: int) -> Path:
    links = 0

    def resolve(absolute: Path) -> Path:
        nonlocal links
        directory = Path(absolute.anchor)
        for part in absolute.parts[1:]:
            if part == "..":
                directory = directory.parent
                continue
            child = directory / part
            info = child.lstat()
            if info.st_uid not in (0, user):
                raise MaintenanceNoticesUnavailable("Maintenance notice directory has an untrusted owner.")
            if stat.S_ISLNK(info.st_mode):
                links += 1
                if links > 40:
                    raise MaintenanceNoticesUnavailable("Maintenance notice directory has too many aliases.")
                directory = resolve(directory / os.readlink(child))
            elif not stat.S_ISDIR(info.st_mode) or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise MaintenanceNoticesUnavailable("Maintenance notice path includes an unsafe directory.")
            else:
                directory = child
        return directory

    directory = resolve(path)
    info = directory.lstat()
    if info.st_uid != user or info.st_mode & 0o022:
        raise MaintenanceNoticesUnavailable(
            "The maintenance notice directory must be writable only by the Server service identity."
        )
    return directory


def _private_entry(path: Path, user: int) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != user
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise MaintenanceNoticesUnavailable(
            "Maintenance notice storage must use service-owned regular files with mode 0600 and one link."
        )
    return True


@contextmanager
def _plain_path(path: Path | None) -> Iterator[tuple[Path | None, None]]:
    yield path, None


class MaintenanceNotices:
    """Publish, finish, and read notices for one configured Server data path."""

    def __init__(
        self, db_path: str | Path, *, clock: Callable[[], datetime] | None = None
    ):
        db_path = Path(db_path)
        self._path = db_path.parent.absolute() / f"{db_path.name}.maintenance-notices.sqlite3"
        self._clock = clock or (lambda: datetime.now(UTC))

    def _storage_path(self, *, create: bool) -> Path | None:
        if sys.platform == "win32":
            try:
                require_windows_private(self._path.parent)
                for suffix in _JOURNAL_SUFFIXES:
                    sidecar = self._path.with_name(self._path.name + suffix)
                    # A dangling link is still storage: refuse it rather than
                    # letting SQLite open a path that may resolve outside.
                    # The check itself lets an absent sidecar pass (#844).
                    require_windows_sidecar(sidecar)
                if not name_is_absent(self._path):
                    require_windows_private(self._path, directory=False)
                    return self._path
                if not create:
                    return None
                try:
                    os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                except FileExistsError:
                    pass
                require_windows_private(self._path, directory=False)
                return self._path
            except PrivatePathError as exc:
                raise MaintenanceNoticesUnavailable(
                    f"Maintenance notice storage refused: {exc.category}"
                ) from None
        if not hasattr(os, "geteuid"):
            raise MaintenanceNoticesUnavailable("Maintenance notice storage requires a POSIX service identity.")
        user = os.geteuid()
        parent = _trusted_directory(self._path.parent, user)
        path = parent / self._path.name
        for suffix in _JOURNAL_SUFFIXES:
            _private_entry(path.with_name(path.name + suffix), user)
        if not _private_entry(path, user):
            if not create:
                return None
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
            if not _private_entry(path, user):
                raise MaintenanceNoticesUnavailable("Maintenance notice storage disappeared during creation.")
        return path

    @contextmanager
    def _guarded_path(
        self, *, create: bool
    ) -> Iterator[tuple[Path | None, _StorageGuard | None]]:
        guard = None
        try:
            require_windows_private(self._path.parent)
            for suffix in _JOURNAL_SUFFIXES:
                sidecar = self._path.with_name(self._path.name + suffix)
                # A dangling link is still storage: refuse it rather than
                # letting SQLite open a path that may resolve outside.
                # The check itself lets an absent sidecar pass (#844).
                require_windows_sidecar(sidecar)
            if not name_is_absent(self._path):
                guard = WindowsStorageGuard().acquire(self._path, create=False)
            elif not create:
                yield None, None
                return
            else:
                try:
                    guard = WindowsStorageGuard().acquire(self._path, create=True)
                except PrivatePathError as exc:
                    if exc.category != "private_path_identity_changed":
                        raise
                    # Another owner won the create race. Fall back once to the
                    # full check on the file that now exists; a swapped file
                    # still fails that check, and a second failure stays
                    # unavailable. POSIX gets the same outcome from O_EXCL.
                    guard = WindowsStorageGuard().acquire(self._path, create=False)
            guard.verify()
            yield self._path, guard
        except PrivatePathError as exc:
            raise MaintenanceNoticesUnavailable(
                f"Maintenance notice storage refused: {exc.category}"
            ) from None
        finally:
            if guard is not None:
                guard.close()

    @contextmanager
    def _write(self, *, create: bool) -> Iterator[sqlite3.Connection | None]:
        try:
            paths = (
                self._guarded_path(create=create)
                if sys.platform == "win32"
                else _plain_path(self._storage_path(create=create))
            )
            with paths as (path, guard):
                if path is None:
                    yield None
                    return
                with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("BEGIN IMMEDIATE")
                    try:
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
                        if guard is not None:
                            guard.verify()
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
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

    def _current_at(self, path: Path) -> Notice | None:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            # The first writer can create the file before committing its schema.
            table = connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'maintenance_notices'"
            ).fetchone()
            if table is None:
                return None
            latest = self._latest(connection)
            return latest if latest and latest["expires_at"] > _stamp(self._clock()) else None

    def current(self) -> Notice | None:
        try:
            paths = (
                self._guarded_path(create=False)
                if sys.platform == "win32"
                else _plain_path(self._storage_path(create=False))
            )
            with paths as (path, guard):
                if path is None:
                    return None
                notice = self._current_at(path)
                if guard is not None:
                    guard.verify()
                return notice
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
        with self._write(create=True) as connection:
            assert connection is not None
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

    def finish(self, notice_id: str, outcome: str, *, if_present: bool = False) -> Notice | None:
        _validate_id(notice_id)
        if outcome not in OUTCOMES:
            raise ValueError("Unknown maintenance outcome.")
        with self._write(create=False) as connection:
            existing = self._by_id(connection, notice_id) if connection is not None else None
            if existing is None:
                if if_present:
                    return None
                raise ValueError("Unknown maintenance notice ID.")
            assert connection is not None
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
