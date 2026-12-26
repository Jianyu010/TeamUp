"""Restore a TeamUp SQLite backup verified against its SHA-256 receipt."""

import argparse
import hashlib
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from snapshot_sqlite import (
    DEFAULT_TIMEOUT_SECONDS,
    PublishedUnconfirmed,
    entry_mode,
    snapshot_database,
)


class RestoreError(Exception):
    """A restore failure with a safe message for the operator."""


class PublishedStagingRetained(Exception):
    """The destination was published but private staging could not be removed."""


_RETAINED_WARNING = (
    "Restore published; private staging retained and could not be removed"
)
RETAINED_STAGING_NOTE = "private_path_staging_retained"


def _copy_retained_note(source, target) -> None:
    if RETAINED_STAGING_NOTE in getattr(source, "__notes__", []):
        target.add_note(RETAINED_STAGING_NOTE)


def _restore_error(message: str, source=None) -> RestoreError:
    error = RestoreError(message)
    if source is not None:
        _copy_retained_note(source, error)
    return error


def _warn_retained(error) -> None:
    if RETAINED_STAGING_NOTE in getattr(error, "__notes__", []):
        print(_RETAINED_WARNING, file=sys.stderr)


def copy_verified_snapshot(source: Path, staged: Path, expected_digest: str) -> None:
    digest = hashlib.sha256()
    # A named pipe must fail the regular-file check without waiting for a writer.
    with os.fdopen(os.open(source, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), "rb") as stored:
        if not stat.S_ISREG(os.fstat(stored.fileno()).st_mode):
            raise RestoreError("snapshot must be an existing regular file")
        staged.touch(mode=0o600, exist_ok=False)
        with staged.open("wb") as copy:
            while chunk := stored.read(1024 * 1024):
                copy.write(chunk)
                digest.update(chunk)
    if digest.hexdigest() != expected_digest:
        raise RestoreError("checksum mismatch. Check the backup receipt and snapshot")


def restore_database(
    source: Path, destination: Path, expected_digest: str, timeout_seconds: float
) -> None:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise RestoreError("SHA-256 must be 64 lowercase hexadecimal characters")
    parent = destination.parent
    if sys.platform == "win32":
        from teamup_server.private_paths import (
            PrivatePathError,
            consume_first_setup_marker,
            private_tempdir,
            require_windows_private,
        )
        published = False
        try:
            require_windows_private(parent)
            require_windows_private(source, directory=False)
            with private_tempdir(parent) as staging:
                staged = staging / "verified.sqlite3"
                copy_verified_snapshot(source, staged, expected_digest)
                try:
                    with closing(sqlite3.connect(staged)) as check:
                        if check.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                            raise RestoreError(
                                "snapshot failed SQLite validation. Choose a different backup"
                            )
                except sqlite3.Error as exc:
                    raise RestoreError(
                        "snapshot failed SQLite validation. Choose a different backup"
                    ) from exc
                def consume_marker():
                    try:
                        consume_first_setup_marker(parent)
                    except PrivatePathError as exc:
                        raise RestoreError(exc.category) from None

                snapshot_database(
                    staged,
                    parent / destination.name,
                    timeout_seconds=timeout_seconds,
                    before_publish=consume_marker,
                )
                published = True
        except PrivatePathError as exc:
            if exc.category == "private_path_staging_retained" and published:
                raise PublishedStagingRetained() from None
            raise _restore_error(exc.category, exc) from None
        except ValueError as exc:
            if str(exc).startswith("private_path_"):
                raise _restore_error(str(exc), exc) from None
            raise _restore_error(
                "snapshot failed SQLite validation. Choose a different backup",
                exc,
            ) from None
        except sqlite3.Error as exc:
            raise _restore_error(
                "snapshot failed SQLite validation. Choose a different backup",
                exc,
            ) from None
        return
    parent = parent.resolve(strict=True)
    info = parent.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise RestoreError(
            "destination directory must be private and owned by the current user"
        )

    with TemporaryDirectory(prefix=".teamup-restore-", dir=parent) as staging:
        staged = Path(staging) / "verified.sqlite3"
        copy_verified_snapshot(source, staged, expected_digest)
        try:
            snapshot_database(
                staged, parent / destination.name, timeout_seconds=timeout_seconds
            )
        except (ValueError, sqlite3.Error) as exc:
            raise RestoreError(
                "snapshot failed SQLite validation. Choose a different backup"
            ) from exc


def _identity(path: Path) -> tuple[int, int]:
    info = os.lstat(path)
    return info.st_dev, info.st_ino


def _withdraw(destination: Path, created: tuple[int, int] | None) -> None:
    """Delete the published ledger again, if it is the file that this run created."""
    with suppress(OSError):
        if created is not None and _identity(destination) == created:
            destination.unlink()


def _publish_windows_ledger(
    source: Path, destination: Path, expected_digest: str
) -> tuple[int, int]:
    """The same with the private storage rules of the database restore."""
    from teamup_server.private_paths import (
        PrivatePathError,
        open_windows_parent,
        open_windows_publish_file,
        private_identity,
        private_tempdir,
        require_windows_private,
    )

    parent, created = destination.parent, None
    try:
        require_windows_private(parent)
        require_windows_private(source, directory=False)
        with private_tempdir(parent) as staging:
            staged = staging / "verified.jsonl"
            copy_verified_snapshot(source, staged, expected_digest)
            with staged.open("rb+") as file:
                os.fsync(file.fileno())
            created = _identity(staged)
            with (
                closing(open_windows_parent(parent)) as guard,
                closing(open_windows_publish_file(staged, private_identity(staged))) as file,
            ):
                guard.verify()
                try:
                    file.rename_into(guard, destination.name)
                except FileExistsError:
                    raise RestoreError("choose a new ledger destination") from None
                file.verify()
                guard.verify()
        return created
    except BaseException as exc:
        _withdraw(destination, created)
        if isinstance(exc, PrivatePathError):
            raise _restore_error(exc.category, exc) from None
        raise


def publish_ledger(
    source: Path, destination: Path, expected_digest: str
) -> tuple[int, int]:
    """Publish the ledger copy of a backup under a new name, whole or not at all.

    Return the identity of the new file, for a restore that fails later.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise RestoreError("SHA-256 must be 64 lowercase hexadecimal characters")
    if sys.platform == "win32":
        return _publish_windows_ledger(source, destination, expected_digest)
    parent = destination.parent.resolve(strict=True)
    info = parent.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RestoreError(
            "destination directory must be private and owned by the current user"
        )
    destination, created = parent / destination.name, None
    try:
        with TemporaryDirectory(prefix=".teamup-restore-", dir=parent) as staging:
            staged = Path(staging) / "verified.jsonl"
            copy_verified_snapshot(source, staged, expected_digest)
            with staged.open("rb") as file:
                os.fsync(file.fileno())
            created = _identity(staged)
            try:
                os.link(staged, destination)
            except FileExistsError:
                raise RestoreError("choose a new ledger destination") from None
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return created
    except BaseException:
        _withdraw(destination, created)
        raise


def _is_absent(path: Path) -> bool:
    if sys.platform == "win32":
        from teamup_server.private_paths import PrivatePathError, name_is_absent

        try:
            return name_is_absent(path)
        except PrivatePathError as exc:
            raise _restore_error(exc.category, exc) from None
    return entry_mode(path) is None


def restore_pair(args: argparse.Namespace) -> None:
    """Restore the database, after the ledger that belongs to it if one is given.

    At every moment there is no database here, or both files. So the ledger comes first,
    and it goes only while the database is seen to be absent: an interruption can arrive
    after the database was published and before anybody has noted that.
    """
    if args.ledger is None:
        restore_database(
            args.snapshot, args.destination, args.sha256, args.timeout_seconds
        )
        return
    if not _is_absent(args.destination):
        raise FileExistsError("destination already exists")
    created = publish_ledger(args.ledger, args.ledger_destination, args.ledger_sha256)
    try:
        restore_database(
            args.snapshot, args.destination, args.sha256, args.timeout_seconds
        )
    except BaseException:
        # If the look itself fails, the ledger stays.
        with suppress(Exception):
            if _is_absent(args.destination):
                _withdraw(args.ledger_destination, created)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path, help="stored snapshot")
    parser.add_argument(
        "--sha256", required=True, help="SHA-256 from the backup receipt"
    )
    parser.add_argument(
        "--destination",
        required=True,
        type=Path,
        help="new path in a private directory",
    )
    parser.add_argument(
        "--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS
    )
    parser.add_argument("--ledger", type=Path, help="stored reconciliation ledger")
    parser.add_argument("--ledger-sha256", help="its SHA-256 from the manifest")
    parser.add_argument(
        "--ledger-destination", type=Path, help="new path in a private directory"
    )
    args = parser.parse_args()
    ledger_options = (args.ledger, args.ledger_sha256, args.ledger_destination)
    if any(ledger_options) and not all(ledger_options):
        parser.error("--ledger, --ledger-sha256 and --ledger-destination belong together")
    stored_ledger = args.snapshot.with_name(f"{args.snapshot.stem}.reconciliation.jsonl")
    if args.ledger is None and stored_ledger.exists():
        print(
            f"This backup holds a reconciliation ledger, {stored_ledger.name}. Run"
            " reconcile-restore with it, or with the live ledger if that survived,"
            " before the Server starts",
            file=sys.stderr,
        )
    try:
        restore_pair(args)
    except PublishedStagingRetained:
        print(_RETAINED_WARNING, file=sys.stderr)
        return 0
    except PublishedUnconfirmed as exc:
        _warn_retained(exc)
        print(f"Restore published unconfirmed: {exc}", file=sys.stderr)
        return 4
    except RestoreError as exc:
        _warn_retained(exc)
        message = str(exc)
    except FileExistsError as exc:
        _warn_retained(exc)
        message = "choose a new destination with no existing SQLite sidecars"
    except TimeoutError as exc:
        _warn_retained(exc)
        message = "SQLite backup timed out. Retry the restore"
    except OSError as exc:
        _warn_retained(exc)
        message = (
            "check snapshot access and free space in the private destination directory"
        )
    else:
        return 0
    print(f"Restore failed: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
