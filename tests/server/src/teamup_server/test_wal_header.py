"""A damaged WAL header must not hide committed data at startup (#554).

The contract is "Damaged WAL header" in docs/modules/server-backup.md.
"""

import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tracemalloc
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_core import _wal_header
from teamup_core._wal_header import wal_header_problem
from teamup_server.collaboration import Collaboration, CollaborationError

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env
from tests._source import SERVER_PYTHONPATH

REFUSAL = "database_wal_header_damaged"

# Each writer creates ``base``, keeps a second connection open so that the WAL
# outlives the transactions, and leaves without closing anything.
WRITER = """
import os
import sqlite3
import sys
from teamup_core.collaboration import Collaboration

database, mode = sys.argv[1:]
collaboration = Collaboration(database, {})
collaboration.create_account("base", "correct horse battery staple 1")
keeper = sqlite3.connect(database)
keeper.execute("SELECT COUNT(*) FROM sqlite_master").fetchall()
if mode == "restarted":
    # Everything is in the main file, and the WAL stays as a restart finds it.
    collaboration.create_account("second", "correct horse battery staple 2")
    print(*keeper.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone(), flush=True)
    os._exit(0)
keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
# This commit exists only in the WAL.
collaboration.create_account("second", "correct horse battery staple 2")
if mode == "interrupted":
    os._exit(0)
print("ready", flush=True)
sys.stdin.readline()
keeper.close()
"""

# One byte in each field of the 32-byte header.
HEADER_FIELDS = {
    "magic": 0,
    "format version": 7,
    "page size": 10,
    "checkpoint sequence": 15,
    "salt 1": 16,
    "salt 2": 20,
    "checksum 1": 24,
    "checksum 2": 31,
}


def wal_of(database):
    return Path(f"{database}-wal")


def writer(database, mode, **pipes):
    return subprocess.Popen(
        [sys.executable, "-c", WRITER, str(database), mode],
        env=minimal_env({"PYTHONPATH": SERVER_PYTHONPATH}),
        text=True,
        **pipes,
    )


def interrupted(tmp_path):
    """A database whose second account is committed only in the WAL."""
    database = tmp_path / "teamup.sqlite3"
    assert writer(database, "interrupted").wait(allow(PROCESS_START_TIMEOUT)) == 0
    assert wal_of(database).stat().st_size > 32
    return database


def flip(path, offset):
    with open(path, "r+b") as handle:
        handle.seek(offset)
        byte = handle.read(1)
        handle.seek(offset)
        handle.write(bytes([byte[0] ^ 0xFF]))


def contents(database):
    return database.read_bytes(), wal_of(database).read_bytes()


def usernames(database):
    collaboration = Collaboration(database, {})
    try:
        return [account["username"] for account in collaboration.list_accounts()]
    finally:
        collaboration.close()


def refused(database):
    """The refusal code, or a failure that says what the open served instead."""
    try:
        served = usernames(database)
    except CollaborationError as refusal:
        return refusal.code
    pytest.fail(
        f"the damaged WAL was accepted: served {served}, "
        f"WAL still present: {wal_of(database).exists()}"
    )


def test_an_interrupted_writer_keeps_its_commits(tmp_path):
    database = interrupted(tmp_path)

    assert usernames(database) == ["base", "second"]


@pytest.mark.parametrize("wal", [None, b"", b"\x37\x7f\x06\x82" + b"\0" * 20])
def test_an_absent_empty_or_headerless_wal_opens(tmp_path, wal):
    database = tmp_path / "teamup.sqlite3"
    collaboration = Collaboration(database, {})
    collaboration.create_account("base", "correct horse battery staple 1")
    collaboration.close()
    assert not wal_of(database).exists()
    if wal is not None:
        wal_of(database).write_bytes(wal)

    assert usernames(database) == ["base"]


@pytest.mark.parametrize("offset", HEADER_FIELDS.values(), ids=HEADER_FIELDS.keys())
def test_a_damaged_header_is_refused_and_both_files_are_kept(tmp_path, offset):
    database = interrupted(tmp_path)
    flip(wal_of(database), offset)
    before = contents(database)

    assert refused(database) == REFUSAL
    assert contents(database) == before

    # The kept pair still holds the commit: undo the damage and it is served.
    flip(wal_of(database), offset)
    assert usernames(database) == ["base", "second"]


def test_a_header_torn_by_an_interrupted_restart_is_not_refused(tmp_path):
    """Every frame is already in the main file, so the bad header hides nothing."""
    database = tmp_path / "teamup.sqlite3"
    process = writer(database, "restarted", stdout=subprocess.PIPE)
    busy, frames, moved = map(int, process.communicate(timeout=allow(PROCESS_START_TIMEOUT))[0].split())
    assert (busy, moved) == (0, frames) and frames > 0
    # A restart rewrites the sequence, the salts and the checksum in place.
    for offset in range(12, 32):
        flip(wal_of(database), offset)

    assert usernames(database) == ["base", "second"]


def test_a_command_beside_a_running_holder_is_not_refused(tmp_path):
    """A live connection serves the WAL through its index, not through the header."""
    database = tmp_path / "teamup.sqlite3"
    process = writer(database, "held", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline().strip() == "ready"
        flip(wal_of(database), 24)

        assert usernames(database) == ["base", "second"]
    finally:
        process.communicate("\n", timeout=allow(PROCESS_START_TIMEOUT))
    assert process.returncode == 0
    assert usernames(database) == ["base", "second"]


def test_server_startup_names_the_category_without_a_path(tmp_path):
    database = interrupted(tmp_path)
    flip(wal_of(database), 0)
    before = contents(database)

    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "--db", str(database), "--port", "0"],
        env=minimal_env({"PYTHONPATH": SERVER_PYTHONPATH}),
        check=False,
        capture_output=True,
        text=True,
        timeout=allow(PROCESS_START_TIMEOUT),
    )

    assert result.returncode == 2
    assert result.stderr.strip().endswith(f"error: {REFUSAL}")
    assert str(tmp_path) not in result.stderr + result.stdout
    assert contents(database) == before


# The tests below build WAL states with SQLite alone and call the check directly.

# After a first row and a TRUNCATE checkpoint, each state is left without a close:
# ``pending`` has two commits only in the WAL, ``backfilled`` has them in the
# main file too, ``shrunk`` ends with a commit that makes the database smaller,
# and ``held`` keeps the connections of ``pending`` open until told to leave.
STATE = """
import os
import sqlite3
import sys

database, mode = sys.argv[1], sys.argv[3]
page, first, later = map(int, (sys.argv[2], sys.argv[4], sys.argv[5]))
writer = sqlite3.connect(database, isolation_level=None)
writer.execute(f"PRAGMA page_size = {page}")
writer.execute("PRAGMA journal_mode = WAL")
writer.execute("PRAGMA wal_autocheckpoint = 0")
writer.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, value BLOB)")
writer.execute("INSERT INTO probe (value) VALUES (zeroblob(?))", (first,))
keeper = sqlite3.connect(database)
keeper.execute("SELECT COUNT(*) FROM probe").fetchall()
keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
writer.execute("INSERT INTO probe (value) VALUES (randomblob(?))", (later,))
if mode == "shrunk":
    writer.execute("DELETE FROM probe")
    writer.execute("VACUUM")
else:
    writer.execute("INSERT INTO probe (value) VALUES (randomblob(?))", (later,))
if mode in ("backfilled", "shrunk"):
    print(*keeper.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone(), flush=True)
if mode == "held":
    print("ready", flush=True)
    sys.stdin.readline()
os._exit(0)
"""

PAGE_SIZES = [512, 4096, 65536]


def state(tmp_path, mode, page=4096, first=None, later=None, **pipes):
    database = tmp_path / "state.sqlite3"
    first = 3 * page if first is None else first
    later = 3 * page if later is None else later
    process = subprocess.Popen(
        [sys.executable, "-c", STATE, str(database), str(page), mode, str(first), str(later)],
        env=minimal_env(),
        text=True,
        **{"stdout": subprocess.PIPE, **pipes},
    )
    if mode == "held":
        assert process.stdout.readline().strip() == "ready"
        return database, process
    output = process.communicate(timeout=allow(PROCESS_START_TIMEOUT))[0]
    assert process.returncode == 0
    if mode in ("backfilled", "shrunk"):
        busy, frames, moved = map(int, output.split())
        assert (busy, moved) == (0, frames) and frames > 0
    return database


def checksum(order, data, seed):
    """SQLite's WAL checksum, written out again so that the tests do not trust the check's own."""
    first, second = seed
    words = struct.unpack(f"{order}{len(data) // 4}I", data)
    for left, right in zip(words[::2], words[1::2], strict=True):
        first = (first + left + second) % 2**32
        second = (second + right + first) % 2**32
    return first, second


def word_order(wal):
    return ">" if wal[3] & 1 else "<"


def frames(database, page):
    """Each frame as (offset of its header, page number, database size if it commits)."""
    wal = wal_of(database).read_bytes()
    size = 24 + page
    assert (len(wal) - 32) % size == 0
    return [
        (offset, *struct.unpack(">II", wal[offset : offset + 8]))
        for offset in range(32, len(wal), size)
    ]


def copy_into_main(database, page, chosen):
    """Do what a checkpoint does for the chosen frames."""
    wal = wal_of(database).read_bytes()
    with open(database, "r+b") as main:
        for offset, number, _commit in chosen:
            main.seek((number - 1) * page)
            main.write(wal[offset + 24 : offset + 24 + page])


def append_frame(database, page, *, commit, salts=True, chained=True):
    """Add a frame for page 2 after the last one, with content no file holds."""
    wal = wal_of(database).read_bytes()
    last = frames(database, page)[-1][0]
    head = struct.pack(">II", 2, commit)
    data = b"\xa5" * page
    sums = checksum(word_order(wal), head + data, struct.unpack(">II", wal[last + 16 : last + 24]))
    if not chained:
        sums = (sums[0] ^ 1, sums[1])
    with open(wal_of(database), "ab") as handle:
        handle.write(head + (wal[last + 8 : last + 16] if salts else bytes(8)))
        handle.write(struct.pack(">II", *sums) + data)


def scramble(database):
    """What an interrupted restart can leave: a new sequence and salts, the old checksum."""
    for offset in range(12, 32):
        flip(wal_of(database), offset)


@pytest.mark.parametrize("page", PAGE_SIZES)
def test_commits_only_in_the_wal_are_refused_at_every_page_size(tmp_path, page):
    database = state(tmp_path, "pending", page)
    assert [commit > 0 for _, _, commit in frames(database, page)].count(True) == 2
    flip(wal_of(database), 24)
    before = contents(database)

    assert wal_header_problem(database) == REFUSAL
    assert contents(database) == before


@pytest.mark.parametrize("page", PAGE_SIZES)
def test_commits_already_in_the_main_file_open_at_every_page_size(tmp_path, page):
    database = state(tmp_path, "backfilled", page)
    scramble(database)
    before = contents(database)

    assert wal_header_problem(database) is None
    assert contents(database) == before


def test_one_missing_page_among_many_is_refused(tmp_path):
    """An interrupted checkpoint: every committed page but the last is in the main file."""
    database = state(tmp_path, "pending")
    found = frames(database, 4096)
    copy_into_main(database, 4096, found)
    missing = found[-1][1]
    assert missing != found[0][1]
    with open(database, "r+b") as main:
        main.seek((missing - 1) * 4096)
        main.write(bytes(4096))
    flip(wal_of(database), 24)

    assert wal_header_problem(database) == REFUSAL


def test_a_second_commit_missing_from_the_main_file_is_refused(tmp_path):
    database = state(tmp_path, "pending")
    found = frames(database, 4096)
    first_commit = next(index for index, frame in enumerate(found) if frame[2])
    assert first_commit < len(found) - 1
    copy_into_main(database, 4096, found[: first_commit + 1])
    flip(wal_of(database), 24)

    assert wal_header_problem(database) == REFUSAL


def test_a_wal_with_big_endian_checksums_is_refused(tmp_path):
    database = state(tmp_path, "pending")
    found = frames(database, 4096)
    assert not found[0][2], "the first frame must not commit, so the chain is what decides"
    wal = bytearray(wal_of(database).read_bytes())
    wal[:4] = struct.pack(">I", 0x377F0683)
    seed = checksum(">", bytes(wal[:24]), (0, 0))
    wal[24:32] = struct.pack(">II", *seed)
    for offset, _number, _commit in found:
        seed = checksum(">", bytes(wal[offset : offset + 8] + wal[offset + 24 : offset + 4120]), seed)
        wal[offset + 16 : offset + 24] = struct.pack(">II", *seed)
    wal_of(database).write_bytes(bytes(wal))
    # SQLite reads the rewritten WAL: all three rows are there.
    control = tmp_path / "control"
    control.mkdir()
    for path in (database, wal_of(database)):
        shutil.copy(path, control)
    with closing(sqlite3.connect(control / database.name)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM probe").fetchone() == (3,)
    flip(wal_of(database), 24)

    assert wal_header_problem(database) == REFUSAL


@pytest.mark.parametrize(
    ("frame", "problem"),
    [
        ({"commit": True}, REFUSAL),
        ({"commit": True, "salts": False}, None),
        ({"commit": True, "chained": False}, None),
        ({"commit": False}, None),
    ],
    ids=["a commit", "another generation's salts", "a broken checksum", "no commit"],
)
def test_only_frames_sqlite_would_have_read_count(tmp_path, frame, problem):
    """After commits that are all in the main file, one more frame with new content."""
    database = state(tmp_path, "backfilled")
    pages = database.stat().st_size // 4096
    append_frame(database, 4096, **{**frame, "commit": pages if frame["commit"] else 0})
    scramble(database)

    assert wal_header_problem(database) == problem


def test_an_unfinished_transaction_after_a_missing_commit_is_refused(tmp_path):
    database = state(tmp_path, "pending")
    append_frame(database, 4096, commit=0)
    flip(wal_of(database), 24)

    assert wal_header_problem(database) == REFUSAL


@pytest.mark.parametrize(
    ("offset", "value"), [(0, 0x377F0680), (8, 1000), (8, 131072)], ids=["magic", "odd page", "huge page"]
)
def test_a_field_sqlite_rejects_is_refused_even_with_a_matching_checksum(tmp_path, offset, value):
    database = state(tmp_path, "pending")
    wal = bytearray(wal_of(database).read_bytes())
    order = word_order(wal)
    wal[offset : offset + 4] = struct.pack(">I", value)
    wal[24:32] = struct.pack(">II", *checksum(order, bytes(wal[:24]), (0, 0)))
    wal_of(database).write_bytes(bytes(wal))

    assert wal_header_problem(database) == REFUSAL


def test_an_empty_main_file_is_left_to_the_caller(tmp_path):
    database = state(tmp_path, "pending")
    flip(wal_of(database), 24)
    database.write_bytes(b"")
    before = wal_of(database).read_bytes()

    assert wal_header_problem(database) is None
    assert wal_of(database).read_bytes() == before


def test_pages_beyond_a_shrinking_commit_are_not_compared(tmp_path):
    database = state(tmp_path, "shrunk", later=40 * 4096)
    found = frames(database, 4096)
    final = [commit for _, _, commit in found if commit][-1]
    assert max(number for _, number, _ in found) > final == database.stat().st_size // 4096
    scramble(database)

    assert wal_header_problem(database) is None


def test_a_header_that_a_writer_finishes_meanwhile_is_not_refused(tmp_path, monkeypatch):
    database = state(tmp_path, "pending")
    flip(wal_of(database), 24)
    compare = _wal_header._hides_commits

    def finish_the_header(*paths):
        hidden = compare(*paths)
        flip(wal_of(database), 24)
        return hidden

    monkeypatch.setattr(_wal_header, "_hides_commits", finish_the_header)

    assert wal_header_problem(database) is None


def test_a_holder_in_the_middle_of_a_commit_is_not_refused(tmp_path):
    """The commit frame is in the WAL and the holder's shared index does not have it yet."""
    database, process = state(tmp_path, "held", stdin=subprocess.PIPE)
    try:
        flip(wal_of(database), 24)
        append_frame(database, 4096, commit=database.stat().st_size // 4096)

        assert wal_header_problem(database) is None
    finally:
        process.communicate("\n", timeout=allow(PROCESS_START_TIMEOUT))


def test_a_main_file_marked_for_a_rollback_journal_is_checked_all_the_same(tmp_path):
    """SQLite opens a WAL it finds whatever the main file's header says, so its commits count."""
    database = state(tmp_path, "pending")
    with open(database, "r+b") as main:
        main.seek(18)
        main.write(b"\x01\x01")
    control = tmp_path / "control"
    control.mkdir()
    for path in (database, wal_of(database)):
        shutil.copy(path, control)
    with closing(sqlite3.connect(control / database.name)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM probe").fetchone() == (3,)
    flip(wal_of(database), 24)

    assert wal_header_problem(database) == REFUSAL


def test_memory_does_not_grow_with_the_database_or_the_wal(tmp_path):
    database = state(tmp_path, "pending", first=16 * 2**20, later=2 * 2**20)
    assert database.stat().st_size > 16 * 2**20 and wal_of(database).stat().st_size > 4 * 2**20
    flip(wal_of(database), 24)
    tracemalloc.start()
    try:
        problem = wal_header_problem(database)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert problem == REFUSAL
    assert peak < 2**20


class Guard:
    """A storage guard that approves everything, to reach the guarded categories."""

    def acquire(self, path, *, create):
        return SimpleNamespace(path=path, verify=lambda: None, close=lambda: None)


GUARDS = pytest.mark.parametrize(
    ("guard", "prefix"), [(None, ""), (Guard(), "private_path_")], ids=["plain", "guarded"]
)


def refusal(database, guard):
    with pytest.raises(CollaborationError) as refused:
        Collaboration(database, {}, storage_guard=guard)
    return refused.value.code


@GUARDS
def test_a_main_file_sqlite_cannot_read_is_a_category(tmp_path, guard, prefix):
    database = tmp_path / "teamup.sqlite3"
    database.write_bytes(b"not a database " * 600)
    wal_of(database).write_bytes(bytes(32) + struct.pack(">II", 1, 1) + bytes(16 + 4096))
    before = contents(database)

    assert refusal(database, guard) == f"{prefix}database_unreadable"
    assert contents(database) == before


@GUARDS
def test_a_busy_database_is_a_category(tmp_path, monkeypatch, guard, prefix):
    database = interrupted(tmp_path)
    flip(wal_of(database), 0)
    before = contents(database)

    def busy(_path):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    monkeypatch.setattr(_wal_header, "_served_frames", busy)

    assert refusal(database, guard) == f"{prefix}database_busy"
    assert contents(database) == before


@GUARDS
def test_a_wal_that_cannot_be_read_is_a_category(tmp_path, monkeypatch, guard, prefix):
    database = interrupted(tmp_path)
    before = contents(database)

    def denied(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(_wal_header, "_read_header", denied)

    assert refusal(database, guard) == f"{prefix}database_unreadable"
    assert contents(database) == before


def test_a_shared_index_that_cannot_be_created_is_a_category(tmp_path):
    """SQLite needs the ``-shm`` file to read a WAL."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 0)
    shared = Path(f"{database}-shm")
    shared.unlink(missing_ok=True)
    before = contents(database)
    read_only = sys.platform != "win32" and os.geteuid() != 0
    if read_only:
        tmp_path.chmod(0o500)
    else:
        # Directory permissions do not stop Windows or root; a directory in the way does.
        shared.mkdir()
    try:
        assert refusal(database, None) == "database_unreadable"
    finally:
        if read_only:
            tmp_path.chmod(0o700)
    assert contents(database) == before
