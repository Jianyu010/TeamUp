"""Deployment-scoped out-of-band reconciliation ledger for backup restores (#316)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import sys
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any, Literal

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

LEDGER_SCHEMA_VERSION = 1
VALID_DECISION_KINDS = frozenset(
    {
        "private_room_closed",
        "account_disabled",
        "membership_revoked",
        "invitation_finalized",
        "visible_to_revoked",
        "visible_to_fenced",
        "visible_to_trusted",
    }
)


class ReconciliationLedgerError(ValueError):
    """Raised when reconciliation state is missing, corrupted, or deployment-mismatched."""


@dataclass(frozen=True)
class LedgerEntry:
    seq: int
    deployment_id: str
    recorded_at: str
    kind: str
    payload: dict[str, Any]
    digest: str


@dataclass(frozen=True)
class UnterminatedLine:
    """The last line of a ledger if it lacks its newline."""

    line: int
    offset: int
    data: bytes
    sha256: str
    # "part" of a record; a whole "record"; or a whole entry that only a "newer" version knows.
    content: Literal["part", "record", "newer"]


def _entry_digest(
    *,
    schema: int,
    deployment_id: str,
    seq: int,
    recorded_at: str,
    kind: str,
    payload: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "schema": schema,
            "deployment_id": deployment_id,
            "seq": seq,
            "recorded_at": recorded_at,
            "kind": kind,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


@contextmanager
def _locked(path: Path, *, append: bool) -> Iterator[int]:
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND if append else os.O_RDONLY
    if sys.platform == "win32":
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ReconciliationLedgerError("Reconciliation requires a regular file")
        if sys.platform == "win32":
            # Lock byte zero even on an empty ledger. Both readers and writers
            # take an exclusive lock. Contention past the CRT timeout fails closed.
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX if append else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)  # Releases the lock, including on verification or sync errors.


def _sync_creation(path: Path) -> None:
    # Persist the file name and its ancestors, including legacy paths.
    # A racing creator may have made these entries but not yet synced them.
    # The caller marks this descriptor identity synced only after all succeed.
    if sys.platform != "win32":
        for directory in path.resolve(strict=True).parents:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        try:
            written = os.write(fd, remaining)
        except InterruptedError:
            continue
        if not written:
            raise OSError(errno.EIO, "Ledger append made no progress")
        remaining = remaining[written:]
    os.fsync(fd)


def _cut_back(fd: int, size: int, line: bytes) -> None:
    """Take back what a failed append of ``line`` wrote after the first ``size`` bytes."""
    end = os.fstat(fd).st_size
    if end == size:
        return
    written = b""
    if size < end <= size + len(line):
        os.lseek(fd, size, os.SEEK_SET)
        while chunk := os.read(fd, end - size - len(written)):
            written += chunk
    if not written or len(written) != end - size or not line.startswith(written):
        raise OSError(errno.EIO, "the end of the file is not what this append wrote")
    os.ftruncate(fd, size)
    os.fsync(fd)


def _undo_append(
    fd: int, size: int, data: bytes, path: Path, error: BaseException
) -> None:
    """Cut the file back to ``size`` bytes after ``error``; if that fails, name both errors."""
    try:
        _cut_back(fd, size, data)
    except BaseException as failure:
        problem = (
            f"Ledger append failed ({error!r}) and could not be undone ({failure!r}): "
            f"verify {path}"
        )
        for stop in (error, failure):
            if not isinstance(stop, Exception):  # An interrupt stays an interrupt.
                stop.add_note(problem)
                raise stop
        raise OSError(getattr(error, "errno", None) or errno.EIO, problem) from failure


class ReconciliationLedger:
    """Append-only, fsynced JSONL ledger of minimal security decisions outside SQLite."""

    def __init__(self, path: Path, deployment_id: str) -> None:
        if not isinstance(deployment_id, str):
            raise ReconciliationLedgerError("Invalid ledger deployment identity")
        self._synced_file: tuple[int, int] | None = None
        self._path = Path(path)
        self._deployment_id = deployment_id
        if self._path.exists():
            load_and_verify_ledger(self._path, expected_deployment_id=deployment_id)

    @property
    def path(self) -> Path:
        return self._path

    def append(self, kind: str, payload: dict[str, Any], recorded_at: str) -> LedgerEntry:
        if (
            not isinstance(kind, str)
            or kind not in VALID_DECISION_KINDS
            or not isinstance(recorded_at, str)
            or not isinstance(payload, dict)
        ):
            raise ReconciliationLedgerError("Invalid reconciliation decision")
        # Snapshot caller-owned data before taking the lock. Reject lossy JSON
        # conversions such as integer keys (including nested ones) and tuples.
        try:
            snapshot = json.loads(json.dumps(payload, allow_nan=False))
            if snapshot != payload:
                raise ValueError
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise ReconciliationLedgerError("Invalid reconciliation payload") from None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(self._path, append=True) as fd:
            # Verify the entire prefix under the lock without retaining its payloads.
            length = sum(1 for _ in _verified_entries(fd, self._path, self._deployment_id))
            info = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if self._synced_file != identity or not length:
                _sync_creation(self._path)
                self._synced_file = identity
            return self._append_locked(
                fd, info.st_size, length + 1, kind, snapshot, recorded_at
            )

    def _append_locked(
        self, fd: int, size: int, seq: int, kind: str, payload: dict[str, Any], recorded_at: str
    ) -> LedgerEntry:
        digest = _entry_digest(
            schema=LEDGER_SCHEMA_VERSION,
            deployment_id=self._deployment_id,
            seq=seq,
            recorded_at=recorded_at,
            kind=kind,
            payload=payload,
        )
        record = {
            "schema": LEDGER_SCHEMA_VERSION,
            "deployment_id": self._deployment_id,
            "seq": seq,
            "recorded_at": recorded_at,
            "kind": kind,
            "payload": payload,
            "digest": digest,
        }
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        # Validate the actual line with the restore reader before writing it.
        entry = _verify_entry(line, self._path, seq, self._deployment_id)
        data = line.encode("ascii")
        try:
            _write_all(fd, data)
            return entry
        except BaseException as error:
            # The caller refuses this decision, so not even a complete line may stay (#904).
            _undo_append(fd, size, data, self._path, error)
            raise


def load_and_verify_ledger(
    path: Path, *, expected_deployment_id: str
) -> list[LedgerEntry]:
    """Read and cryptographically verify every entry in a reconciliation ledger."""
    ledger_path = Path(path)
    if not ledger_path.is_file():
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: ledger file is missing ({ledger_path})"
        )
    try:
        with _locked(ledger_path, append=False) as fd:
            return list(_verified_entries(fd, ledger_path, expected_deployment_id))
    except OSError as exc:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: could not read ledger ({exc})"
        ) from exc


def unterminated_line(
    path: Path, *, expected_deployment_id: str, applied: AbstractSet[str]
) -> UnterminatedLine | None:
    """The unterminated last line of a ledger that is otherwise whole; None without one.

    ``applied`` holds the digests of the decisions that the database has applied. Any other
    damage, or a ledger that lacks one of them, is refused (server-backup.md, #904).
    """
    path = _existing_ledger(path)
    with _locked(path, append=False) as fd:
        return _find_unterminated(fd, path, expected_deployment_id, applied)


def remove_unterminated_line(
    path: Path, *, expected_deployment_id: str, applied: AbstractSet[str], sha256: str
) -> tuple[UnterminatedLine, Path] | None:
    """Save the unterminated last line with this SHA-256 beside the ledger, then cut it off.

    Return the line and its new file; None without such a line.
    """
    path = _existing_ledger(path)
    with _locked(path, append=True) as fd:
        line = _find_shown(fd, path, expected_deployment_id, applied, sha256)
        if line is None:
            return None
        if line.content == "record":
            raise ReconciliationLedgerError(
                "The line is a complete record, and its decision may have been committed. "
                "It is not removed; finish it instead. Nothing was changed"
            )
        saved = _save_beside(path, f"{path.name}.removed-{line.offset}-{sha256[:12]}", line.data)
        _cut_back(fd, line.offset, line.data)
        return line, saved


def finish_unterminated_line(
    path: Path, *, expected_deployment_id: str, applied: AbstractSet[str], sha256: str
) -> UnterminatedLine | None:
    """Append the newline that the complete last record with this SHA-256 lacks.

    Return the line; None without an unterminated line.
    """
    path = _existing_ledger(path)
    with _locked(path, append=True) as fd:
        line = _find_shown(fd, path, expected_deployment_id, applied, sha256)
        if line is None:
            return None
        if line.content == "part":
            raise ReconciliationLedgerError(
                "The line is only a part of a record and cannot be finished. Nothing was changed"
            )
        try:
            _write_all(fd, b"\n")
            return line
        except BaseException as error:
            _undo_append(fd, line.offset + len(line.data), b"\n", path, error)
            raise


def _find_shown(
    fd: int, path: Path, deployment_id: str, applied: AbstractSet[str], sha256: str
) -> UnterminatedLine | None:
    """The unterminated line, if it is the one that was shown and this version knows it."""
    line = _find_unterminated(fd, path, deployment_id, applied)
    if line is None:
        return None
    if line.sha256 != sha256:
        raise ReconciliationLedgerError(
            f"The unterminated line has the SHA-256 {line.sha256}, not the one given. "
            "Nothing was changed"
        )
    if line.content == "newer":
        raise ReconciliationLedgerError(
            "The line was written by a newer version. Install that version again and run its "
            "repair-ledger. Nothing was changed"
        )
    return line


def _existing_ledger(path: Path) -> Path:
    path = Path(path).resolve()
    if not path.is_file():
        raise ReconciliationLedgerError(f"The ledger file is missing ({path})")
    return path


def _find_unterminated(
    fd: int, path: Path, deployment_id: str, applied: AbstractSet[str]
) -> UnterminatedLine | None:
    os.lseek(fd, 0, os.SEEK_SET)
    offset, digests, tail = 0, set(), b""
    number = 0
    with open(fd, "rb", closefd=False) as stream:
        for number, data in enumerate(stream, start=1):
            if not data.endswith(b"\n"):
                tail = data  # Only the last line of a file can lack its newline.
                break
            digests.add(_verify_line(data, path, number, deployment_id).digest)
            offset += len(data)
    content: Literal["part", "record", "newer"] = "part"
    entry = _json_object(tail)
    if entry is not None:
        # Every record ends with its closing brace, so a part of one is never an object.
        schema, kind = entry.get("schema"), entry.get("kind")
        if type(schema) is int and (schema > LEDGER_SCHEMA_VERSION or (
            schema == LEDGER_SCHEMA_VERSION
            and isinstance(kind, str) and kind not in VALID_DECISION_KINDS
        )):
            content = "newer"
        else:
            _verify_line(tail + b"\n", path, number, deployment_id)  # Or it is damaged.
            content = "record"
        digests.add(str(entry.get("digest")))
    if applied - digests:
        raise ReconciliationLedgerError(
            f"{path} lacks a decision that the database has applied, so more than its last "
            "line is damaged. Use a complete copy of the ledger"
        )
    if not tail:
        return None
    return UnterminatedLine(
        line=number, offset=offset, data=tail, sha256=hashlib.sha256(tail).hexdigest(),
        content=content,
    )


def _json_object(data: bytes) -> dict[str, Any] | None:
    try:
        found = json.loads(data)
    except ValueError:  # Also for bytes that are not UTF-8.
        return None
    return found if isinstance(found, dict) else None


def _save_beside(path: Path, name: str, data: bytes) -> Path:
    """Write a new owner-only file in the ledger's directory; never overwrite one."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if sys.platform == "win32":
        flags |= os.O_BINARY
    for attempt in count():
        saved = path.with_name(f"{name}.{attempt}" if attempt else name)
        with suppress(FileExistsError):
            fd = os.open(saved, flags, 0o600)
            break
    try:
        try:
            _write_all(fd, data)
        finally:
            os.close(fd)
        _sync_creation(saved)
    except BaseException:
        saved.unlink(missing_ok=True)
        raise
    return saved


def _verified_entries(
    fd: int, ledger_path: Path, expected_deployment_id: str
) -> Iterator[LedgerEntry]:
    os.lseek(fd, 0, os.SEEK_SET)
    with open(fd, "rb", closefd=False) as stream:
        for line_no, data in enumerate(stream, start=1):
            if not data.endswith(b"\n"):
                raise ReconciliationLedgerError(
                    f"Reconciliation blocked: unterminated entry at {ledger_path}:{line_no}. "
                    "To inspect it, stop the Server and run teamup-server repair-ledger"
                )
            yield _verify_line(data, ledger_path, line_no, expected_deployment_id)


def _verify_line(
    data: bytes, ledger_path: Path, line_no: int, expected_deployment_id: str
) -> LedgerEntry:
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: invalid UTF-8 at {ledger_path}:{line_no}"
        ) from exc
    return _verify_entry(raw, ledger_path, line_no, expected_deployment_id)


def _verify_entry(
    raw: str, ledger_path: Path, line_no: int, expected_deployment_id: str
) -> LedgerEntry:
    if not raw.strip():
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: blank or truncated line at {ledger_path}:{line_no}"
        )
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: corrupt JSON at {ledger_path}:{line_no}"
        ) from exc
    if not isinstance(obj, dict):
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: invalid record at {ledger_path}:{line_no}"
        )
    if type(obj.get("schema")) is not int or obj.get("schema") != LEDGER_SCHEMA_VERSION:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: unsupported schema at {ledger_path}:{line_no}"
        )
    dep_id = obj.get("deployment_id")
    if dep_id != expected_deployment_id:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: ledger deployment_id mismatch at {ledger_path}:{line_no}"
        )
    seq = obj.get("seq")
    if type(seq) is not int or seq != line_no:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: expected seq {line_no} at {ledger_path}:{line_no}, got {seq}"
        )
    kind = obj.get("kind")
    payload = obj.get("payload")
    recorded_at = obj.get("recorded_at")
    digest = obj.get("digest")
    if (
        not isinstance(kind, str)
        or not isinstance(payload, dict)
        or not isinstance(recorded_at, str)
        or not isinstance(digest, str)
    ):
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: malformed entry at {ledger_path}:{line_no}"
        )
    computed = _entry_digest(
        schema=LEDGER_SCHEMA_VERSION,
        deployment_id=dep_id,
        seq=seq,
        recorded_at=recorded_at,
        kind=kind,
        payload=payload,
    )
    if digest != computed:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: digest mismatch at {ledger_path}:{line_no}"
        )
    if kind not in VALID_DECISION_KINDS:
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: {ledger_path}:{line_no} holds a decision of the kind {kind[:64]!r}, "
            "which this release does not know and cannot replay. If a later release wrote this "
            "ledger, use that release or a newer one."
        )
    if kind == "visible_to_trusted" and payload.get("before") != []:
        # Only the first entry of a room is known here. A later change of trust must not be
        # skipped in silence (room-visibility.md#the-first-entry-of-a-hidden-room).
        raise ReconciliationLedgerError(
            f"Reconciliation blocked: {ledger_path}:{line_no} holds a change of trust that only a newer "
            "release can replay. Use the release that wrote this ledger, or a later one."
        )
    return LedgerEntry(
        seq=seq,
        deployment_id=dep_id,
        recorded_at=recorded_at,
        kind=kind,
        payload=payload,
        digest=digest,
    )
