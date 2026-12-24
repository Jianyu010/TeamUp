"""Pre-open check for a damaged SQLite WAL header (server-backup.md, "Damaged WAL header").

SQLite treats a WAL whose 32-byte header fails its own checks as empty, serves
the main file alone and deletes the WAL at the last close. Commits that were
only in the WAL are then gone. ``wal_header_hides_commits`` looks before any
writable open and reports that case, so the caller can refuse and leave both
files as they are.

A bad header alone is not damage: a power loss while SQLite rewrites the header
at a WAL restart leaves one too, and then every frame in the file is already in
the main file. So a bad header is reported only when the frames behind it hold
a commit that SQLite does not already serve.
"""

import sqlite3
import struct
from contextlib import closing
from pathlib import Path

_HEADER = 32
_FRAME_HEADER = 24
_MAGIC = (0x377F0682, 0x377F0683)  # the low bit selects big-endian checksum words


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


def _committed_pages(wal: bytes, page: int, order: str) -> tuple[int, dict[int, int], int]:
    """Frames chained from the first one: (chain length, page -> offset, page count).

    The first frame's checksum is seeded by the header, so it cannot be
    verified here and is taken as written. Each later frame must carry the
    first frame's salts and continue its checksum, as SQLite requires. Only
    frames up to the last commit frame count.
    """
    size = _FRAME_HEADER + page
    salts = wal[_HEADER + 8 : _HEADER + 16]
    seed = (0, 0)
    committed: dict[int, int] = {}
    pending: dict[int, int] = {}
    pages = 0
    length = 0
    for offset in range(_HEADER, len(wal) - size + 1, size):
        number, commit, sum0, sum1 = struct.unpack(
            ">II8xII", wal[offset : offset + _FRAME_HEADER]
        )
        if not number or wal[offset + 8 : offset + 16] != salts:
            break
        if length:
            data = wal[offset : offset + 8] + wal[offset + _FRAME_HEADER : offset + size]
            if _checksum(order, data, seed) != (sum0, sum1):
                break
        seed = (sum0, sum1)
        length += 1
        pending[number] = offset + _FRAME_HEADER
        if commit:
            committed.update(pending)
            pending.clear()
            pages = commit
    return length, committed, pages


def _served_image(db_path: Path) -> bytes:
    """The database as SQLite serves it now, read without changing either file.

    Reading the main file directly would drop this process's POSIX locks on it
    when the descriptor closed, so SQLite reads it. A read-only connection
    that does not checkpoint on close leaves the main file and the WAL alone.
    """
    with closing(sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True)) as view:
        view.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        return view.serialize()


def _read(path: Path, limit: int = -1) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(limit)
    except OSError:
        # Absent, or unreadable: SQLite then fails loudly itself, it discards nothing.
        return b""


def wal_header_hides_commits(db_path: Path) -> bool:
    """Whether opening ``db_path`` would make SQLite discard commits held in its WAL."""
    db_path = Path(db_path)
    wal_path = Path(str(db_path) + "-wal")
    try:
        if not db_path.stat().st_size:
            return False
    except OSError:
        return False
    header = _read(wal_path, _HEADER)
    if len(header) < _HEADER or _header_readable(header):
        return False
    wal = _read(wal_path)
    image = _served_image(db_path)
    page = int.from_bytes(image[16:18], "big")
    page = 65536 if page == 1 else page
    if not 512 <= page <= 65536 or page & (page - 1):
        return True
    _, committed, pages = max(
        (_committed_pages(wal, page, order) for order in "<>"), key=lambda found: found[0]
    )
    hidden = any(
        image[(number - 1) * page : number * page] != wal[offset : offset + page]
        for number, offset in committed.items()
        if number <= pages
    )
    # A WAL that changed while we looked belongs to a live connection, whose
    # wal-index SQLite uses instead of this header.
    return hidden and _read(wal_path) == wal
