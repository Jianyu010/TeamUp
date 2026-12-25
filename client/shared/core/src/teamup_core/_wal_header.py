"""Pre-open check for a damaged SQLite WAL header (server-backup.md, "Damaged WAL header").

SQLite treats a WAL whose 32-byte header fails its own checks as empty, serves
the main file alone and deletes the WAL at the last close. Commits that were
only in the WAL are then gone. ``wal_header_problem`` looks before the caller
opens the database and names that case, so the caller can refuse and leave
both files as they are.

A bad header alone is not damage: a power loss while SQLite rewrites the header
at a WAL restart leaves one too, and then every frame in the file is already in
the main file. So a bad header is reported only when the frames behind it hold
a commit that the main file lacks, and no live connection serves the WAL
through its shared index.

Memory is bounded by one page from each file plus one small entry per WAL
frame, whatever the size of the database.
"""

import os
import sqlite3
import struct
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock
from time import sleep
from typing import BinaryIO

DAMAGED = "database_wal_header_damaged"
ORPHANED = "database_uninitialized_with_wal"
REPLACED = "database_replaced_during_inspection"
BUSY = "database_busy"
UNREADABLE = "database_unreadable"

_HEADER = 32
_FRAME_HEADER = 24
_MAGIC = (0x377F0682, 0x377F0683)  # the low bit selects big-endian checksum words

# How long to wait for another process's checkpoint, or for Windows to finish
# deleting a WAL: about five seconds, as SQLite waits for a lock by default.
_TRIES = 100
_LOOKS = 3
_PAUSE = 0.05

# POSIX drops every lock a process holds on a file when it closes any
# descriptor for that file, including the locks of SQLite connections in this
# process. A descriptor opened on a main file is therefore kept for the life of
# the process: one per database file that ever had an unreadable WAL header.
# For the same reason a descriptor is never closed once it is open, not even a
# second one on a file that already has one: those wait in ``_SPARE``.
_KEPT: dict[tuple[int, int], int] = {}
_SPARE: list[int] = []
_KEPT_LOCK = Lock()


def _checksum(order: str, data: bytes, seed: tuple[int, int]) -> tuple[int, int]:
    s0, s1 = seed
    words = struct.unpack(f"{order}{len(data) // 4}I", data)
    for index in range(0, len(words), 2):
        s0 = (s0 + words[index] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[index + 1] + s0) & 0xFFFFFFFF
    return s0, s1


def _header_readable(header: bytes) -> bool:
    """Whether SQLite would read frames behind this header rather than discard them."""
    magic, _version, page, _sequence, _salt1, _salt2, sum0, sum1 = struct.unpack(
        ">8I", header
    )
    if magic not in _MAGIC or not 512 <= page <= 65536 or page & (page - 1):
        return False
    return _checksum(">" if magic & 1 else "<", header[:24], (0, 0)) == (sum0, sum1)


def _read_header(wal_path: Path) -> bytes:
    # Windows denies access to a file that another process is deleting, which is
    # what the last connection does to its WAL. Wait for the file to go.
    for _ in range(_TRIES if os.name == "nt" else 1):
        try:
            with open(wal_path, "rb") as wal:
                return wal.read(_HEADER)
        except PermissionError:
            sleep(_PAUSE)
    with open(wal_path, "rb") as wal:
        return wal.read(_HEADER)


def _served_frames(db_path: Path) -> int | None:
    """How many WAL frames SQLite serves, or ``None`` if it stays too busy to say.

    Without a live connection SQLite rebuilds its index from the unreadable
    header and counts no frames. A count above zero comes from the shared index
    of a live connection, which serves those frames whatever the header says. A
    passive checkpoint reports the count. It moves nothing when the count is
    zero, and the connection does not checkpoint or delete the WAL on close.

    A busy checkpoint reports no count. It only means that another process
    holds the checkpoint lock, which another inspection does as well, so it is
    never taken for a live connection. A main file too corrupt for SQLite to
    read serves no frames; the comparison with the WAL then decides.
    """
    uri = f"{db_path.absolute().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as probe:
        probe.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        for _ in range(_TRIES):
            if not _size(db_path):
                # SQLite deletes the WAL of an empty main file: do not be the one to ask.
                raise FileNotFoundError(db_path)
            try:
                busy, frames, _moved = probe.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            except sqlite3.DatabaseError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_CORRUPT:
                    raise
                return 0
            if not busy:
                return max(frames, 0)
            sleep(_PAUSE)
    return None


@contextmanager
def _main_file(db_path: Path) -> Iterator[Callable[[int, int], bytes]]:
    """A function that reads ``size`` bytes at ``offset`` of the main file."""
    if os.name == "nt":
        with open(db_path, "rb", buffering=0) as handle:

            def read(offset: int, size: int) -> bytes:
                handle.seek(offset)
                return handle.read(size)

            yield read
        return
    with _KEPT_LOCK:
        named = os.stat(db_path)
        descriptor = _KEPT.get((named.st_dev, named.st_ino), -1)
        if descriptor < 0:
            # The path may name another file by now, so the key is what was opened.
            opened = os.open(db_path, os.O_RDONLY | os.O_CLOEXEC)
            status = os.fstat(opened)
            descriptor = _KEPT.setdefault((status.st_dev, status.st_ino), opened)
            if descriptor != opened:
                _SPARE.append(opened)
    yield lambda offset, size: os.pread(descriptor, size, offset)


def _committed_pages(wal: BinaryIO, page: int, order: str) -> tuple[int, dict[int, int], int]:
    """Frames chained from the first one: (chain length, page -> offset, page count).

    The first frame's checksum is seeded by the header, so it cannot be
    verified here and is taken as written. Each later frame must carry the
    first frame's salts and continue its checksum, as SQLite requires. Only
    frames up to the last commit frame count.
    """
    size = _FRAME_HEADER + page
    salts = b""
    seed = (0, 0)
    committed: dict[int, int] = {}
    pending: dict[int, int] = {}
    pages = 0
    length = 0
    offset = _HEADER
    wal.seek(offset)
    while len(frame := wal.read(size)) == size:
        number, commit, sum0, sum1 = struct.unpack(">II8xII", frame[:_FRAME_HEADER])
        if not number or (length and frame[8:16] != salts):
            break
        if length and _checksum(order, frame[:8] + frame[_FRAME_HEADER:], seed) != (sum0, sum1):
            break
        salts = frame[8:16]
        seed = (sum0, sum1)
        length += 1
        pending[number] = offset + _FRAME_HEADER
        if commit:
            committed.update(pending)
            pending.clear()
            pages = commit
        offset += size
    return length, committed, pages


def _hides_commits(db_path: Path, wal_path: Path) -> bool:
    """Whether a committed page in the WAL differs from the main file."""
    with _main_file(db_path) as main, open(wal_path, "rb") as wal:
        if not main(0, 1):
            raise FileNotFoundError(db_path)  # emptied since the look: look again
        page = int.from_bytes(main(16, 2), "big")
        page = 65536 if page == 1 else page
        if not 512 <= page <= 65536 or page & (page - 1):
            raise OSError("the main file has no SQLite page size")
        _, committed, pages = max(
            (_committed_pages(wal, page, order) for order in "<>"), key=lambda found: found[0]
        )
        for number, offset in committed.items():
            if number > pages:
                continue  # beyond the committed size: a checkpoint never copies it
            wal.seek(offset)
            if wal.read(page) != main((number - 1) * page, page):
                return True
    return False


def wal_header_problem(db_path: Path) -> str | None:
    """Why ``db_path`` must not be opened as it is, or ``None`` to go ahead.

    ``DAMAGED``: SQLite would discard commits held in the WAL. ``ORPHANED``: the
    main file is absent or empty beside a WAL that is not, which SQLite would
    delete to start a new database. ``REPLACED``: the main file was emptied,
    removed or exchanged during the inspection and the WAL is gone. ``BUSY``
    and ``UNREADABLE``: the inspection could not finish, so nothing is known.
    The probe is a SQLite connection. Without a live connection it writes
    neither file; beside one its passive checkpoint may copy committed frames
    into the main file and never truncates or deletes the WAL. If another
    process empties the main file under the probe, SQLite removes the WAL.
    ``REPLACED`` knows the main file by device and inode number, so a file
    rewritten in place in that instant passes for a clean last close.
    """
    db_path = Path(db_path)
    try:
        return _decide(db_path, Path(str(db_path) + "-wal"))
    except OSError:
        return UNREADABLE


def _decide(db_path: Path, wal_path: Path) -> str | None:
    # A main file with something to lose: the one that stood beside a WAL with
    # bytes in it at the last look, or the first one that changed during a look.
    # An absent or empty main file is never remembered: it had nothing to lose,
    # and a database that is being created changes from one into a real file.
    seen = None
    for look in range(_LOOKS + 1):
        before = _identity(db_path)
        wal = _size(wal_path)
        main = _identity(db_path)
        if main != before:
            # The two files were not seen together: remember and look again.
            seen = seen or before
            continue
        if not wal:
            # Nothing to lose, or a live connection removed its WAL at its last
            # close. Not so if the main file changed: then the WAL was lost.
            return None if seen is None or main == seen else REPLACED
        if main is None:
            return ORPHANED
        if look == _LOOKS:
            break
        seen = main
        try:
            problem = _inspect(db_path, wal_path)
        except FileNotFoundError:
            continue  # a file went away: look again
        except sqlite3.Error as error:
            if _identity(db_path) != seen or not _size(wal_path):
                continue
            busy = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            return BUSY if getattr(error, "sqlite_errorcode", 0) & 0xFF in busy else UNREADABLE
        if problem is not None or _identity(db_path) == seen:
            return problem
    return BUSY  # the files changed at every look: someone is at work on them


def _size(path: Path) -> int:
    """The file's size, 0 when there is no such file."""
    try:
        return os.stat(path).st_size
    except FileNotFoundError:
        return 0


def _identity(path: Path) -> tuple[int, int] | None:
    """Which file ``path`` names, ``None`` when it names none or an empty one."""
    try:
        status = os.stat(path)
    except FileNotFoundError:
        return None
    return (status.st_dev, status.st_ino) if status.st_size else None


def _inspect(db_path: Path, wal_path: Path) -> str | None:
    header = _read_header(wal_path)
    if len(header) < _HEADER or _header_readable(header):
        return None
    frames = _served_frames(db_path)
    if frames is None:
        return BUSY
    if frames or not _hides_commits(db_path, wal_path):
        return None
    # A writer that was rewriting the header has finished by now.
    header = _read_header(wal_path)
    return DAMAGED if len(header) == _HEADER and not _header_readable(header) else None
