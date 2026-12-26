"""Take a validated SQLite snapshot as a database host operator."""

import argparse
import math
import os
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

DEFAULT_TIMEOUT_SECONDS = 60
RETAINED_STAGING_NOTE = "private_path_staging_retained"


class PublishedUnconfirmed(Exception):
    """The destination was published but cannot be re-verified."""


def _copy_retained_note(source, target) -> None:
    if RETAINED_STAGING_NOTE in getattr(source, "__notes__", []):
        target.add_note(RETAINED_STAGING_NOTE)


def _warn_retained(error) -> None:
    if RETAINED_STAGING_NOTE in getattr(error, "__notes__", []):
        print(
            "Private staging was retained and could not be removed",
            file=sys.stderr,
        )


def entry_mode(path: str | Path) -> int | None:
    """The mode of what has this name on POSIX, a link included; None if nothing has.

    Any other failure to look is raised, so it cannot pass for absent (#844).
    Windows uses ``teamup_server.private_paths.name_is_absent`` instead, which
    a standalone POSIX install does not have.
    """
    try:
        return os.lstat(path).st_mode
    except FileNotFoundError:
        return None


def copy_database(source: Path, snapshot: Path, timeout_seconds: float) -> None:
    deadline = monotonic() + timeout_seconds

    def expired() -> int:
        return int(monotonic() >= deadline)

    def check_deadline(status: int, _remaining: int, _total: int) -> None:
        if status != sqlite3.SQLITE_DONE and expired():
            raise TimeoutError("SQLite snapshot deadline exceeded")

    if not source.is_file():
        raise ValueError("source database must be an existing regular file")
    live_uri = source.absolute().as_uri() + "?mode=ro"
    busy_timeout = min(timeout_seconds, 5)
    snapshot.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(snapshot, timeout=busy_timeout)) as copy:
        with closing(sqlite3.connect(live_uri, uri=True, timeout=busy_timeout)) as live:
            if live.execute("PRAGMA page_count").fetchone() == (0,):
                raise ValueError("source database is empty")
            if live.execute("PRAGMA journal_mode").fetchone() == ("wal",):
                # SQLite starts the copy over at every commit of another connection, unless
                # the source is held at one moment. In WAL mode that blocks no writer.
                live.execute("BEGIN")
                live.execute("SELECT 1 FROM sqlite_schema").fetchone()
            live.backup(copy, pages=256, progress=check_deadline, sleep=0.05)
        if expired():
            raise TimeoutError("SQLite snapshot deadline exceeded")
        copy.set_progress_handler(expired, 1000)
        try:
            if copy.execute("PRAGMA journal_mode = DELETE").fetchone() != ("delete",):
                raise ValueError("could not create a standalone snapshot")
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("integrity check failed")
            if copy.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("foreign key check failed")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                raise TimeoutError("SQLite snapshot deadline exceeded") from None
            raise


def snapshot_database(
    source: Path,
    destination: Path,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    before_publish=None,
) -> None:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("SQLite snapshot timeout must be a positive finite number")
    parent = destination.parent
    if sys.platform == "win32":
        from teamup_server.private_paths import (
            PrivatePathError,
            WindowsStorageGuard,
            name_is_absent,
            open_windows_parent,
            open_windows_publish_file,
            private_identity,
            require_windows_private,
        )

        source_guard = None
        parent_guard = None
        publish_file = None
        staging = None
        staged_identity = None
        published = False

        def cleanup_staging() -> bool:
            if staging is None or published:
                return True
            try:
                if name_is_absent(staging):
                    return True
                require_windows_private(staging, directory=False)
                if (
                    staged_identity is not None
                    and private_identity(staging) != staged_identity
                ):
                    return False
                staging.unlink()
                return name_is_absent(staging)
            except (OSError, PrivatePathError):
                return False

        try:
            require_windows_private(parent)
            if not name_is_absent(source):
                require_windows_private(source, directory=False)
                source_guard = WindowsStorageGuard().acquire(source, create=False)
            destination = parent / destination.name
            if not name_is_absent(destination):
                raise FileExistsError("destination already exists")
            if any(
                not name_is_absent(str(destination) + suffix)
                for suffix in ("-journal", "-wal", "-shm")
            ):
                raise FileExistsError("destination has an existing SQLite sidecar")
            parent_guard = open_windows_parent(parent)
            staging = parent / f".teamup-snapshot-{uuid4().hex}.sqlite3"
            try:
                copy_database(source, staging, timeout_seconds)
                with staging.open("rb+") as file:
                    os.fsync(file.fileno())
                if source_guard is not None:
                    source_guard.verify()
                require_windows_private(staging, directory=False)
                staged_identity = private_identity(staging)
                publish_file = open_windows_publish_file(staging, staged_identity)
                if before_publish is not None:
                    before_publish()
                parent_guard.verify()
                publish_file.rename_into(parent_guard, destination.name)
                published = True
                try:
                    publish_file.verify()
                    parent_guard.verify()
                except (PrivatePathError, OSError, ValueError) as exc:
                    raise PublishedUnconfirmed(
                        "destination published but could not be re-verified"
                    ) from exc
            except BaseException as exc:
                if publish_file is not None:
                    publish_file.close()
                if not cleanup_staging():
                    exc.add_note("private_path_staging_retained")
                raise
            return
        except PrivatePathError as exc:
            error = ValueError(exc.category)
            _copy_retained_note(exc, error)
            raise error from None
        finally:
            if publish_file is not None:
                publish_file.close()
            if parent_guard is not None:
                parent_guard.close()
            if source_guard is not None:
                source_guard.close()
    parent = parent.resolve(strict=True)
    info = parent.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise ValueError(
            "destination directory must be private and owned by the current user"
        )
    destination = parent / destination.name
    if entry_mode(destination) is not None:
        raise FileExistsError("destination already exists")

    if any(
        entry_mode(str(destination) + suffix) is not None
        for suffix in ("-journal", "-wal", "-shm")
    ):
        raise FileExistsError("destination has an existing SQLite sidecar")

    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    published = False
    try:
        with TemporaryDirectory(prefix=".teamup-snapshot-", dir=parent) as staging:
            snapshot = Path(staging) / "snapshot.sqlite3"
            copy_database(source, snapshot, timeout_seconds)
            with snapshot.open("rb") as file:
                os.fsync(file.fileno())
            try:
                os.link(snapshot, destination.name, dst_dir_fd=directory)
            except FileExistsError:
                raise FileExistsError("destination already exists") from None
            published = True
        os.fsync(directory)
    except OSError:
        if published:
            os.unlink(destination.name, dir_fd=directory)
        raise
    finally:
        os.close(directory)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="live database path")
    parser.add_argument(
        "destination", type=Path, help="new snapshot path in private staging"
    )
    parser.add_argument(
        "--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS
    )
    args = parser.parse_args()
    try:
        snapshot_database(
            args.source, args.destination, timeout_seconds=args.timeout_seconds
        )
    except PublishedUnconfirmed as exc:
        _warn_retained(exc)
        print(f"Snapshot published unconfirmed: {exc}", file=sys.stderr)
        return 4
    except (OSError, ValueError, sqlite3.Error) as exc:
        _warn_retained(exc)
        print(f"Snapshot failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
