"""A damaged WAL header must not hide committed data at startup (#554).

The contract is "Damaged WAL header" in docs/modules/server-backup.md.
"""

import errno
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tracemalloc
from contextlib import closing
from pathlib import Path
from threading import Barrier, Thread
from time import sleep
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


ORPHANED = "database_uninitialized_with_wal"


@pytest.mark.parametrize("main", [b"", None], ids=["empty", "absent"])
def test_a_wal_without_its_main_file_is_refused_and_not_started_afresh(tmp_path, main):
    """SQLite would delete that WAL and Collaboration would create a new deployment."""
    database = interrupted(tmp_path)
    kept = wal_of(database).read_bytes()
    database.unlink()
    if main is not None:
        database.write_bytes(main)

    assert wal_header_problem(database) == ORPHANED
    with pytest.raises(CollaborationError) as refused:
        Collaboration(database, {})
    assert refused.value.code == ORPHANED
    assert wal_of(database).read_bytes() == kept
    assert not database.exists() or database.read_bytes() == b""


MID_CREATION = """
import os
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1], isolation_level=None)
connection.execute("PRAGMA journal_mode = WAL")
connection.execute("BEGIN IMMEDIATE")
connection.execute("CREATE TABLE unfinished (value)")
os._exit(0)
"""


@pytest.mark.parametrize("left", ["nothing", "an empty main file", "empty files", "sqlite"])
def test_a_new_database_still_initializes(tmp_path, left):
    """Whatever a first start can leave behind when it is interrupted, the next one works."""
    database = tmp_path / "teamup.sqlite3"
    if left in ("an empty main file", "empty files"):
        database.write_bytes(b"")
    if left == "empty files":
        wal_of(database).write_bytes(b"")
    if left == "sqlite":
        subprocess.run(
            [sys.executable, "-c", MID_CREATION, str(database)],
            env=minimal_env(),
            check=True,
            timeout=allow(PROCESS_START_TIMEOUT),
        )
        assert database.stat().st_size > 0 and wal_of(database).stat().st_size == 0

    collaboration = Collaboration(database, {})
    try:
        collaboration.create_account("base", "correct horse battery staple 1")
    finally:
        collaboration.close()
    assert usernames(database) == ["base"]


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


class BusyThenFree:
    """Stands in for SQLite: the checkpoint lock is taken ``busy`` times, then free."""

    def __init__(self, busy, free=(0, 0, 0)):
        self.busy = busy
        self.free = free
        self.asked = 0

    def __call__(self, *_arguments, **_options):
        return self

    def setconfig(self, *_arguments):
        pass

    def execute(self, _statement):
        self.asked += 1
        return self

    def fetchone(self):
        return (1, -1, -1) if self.asked <= self.busy else self.free

    def close(self):
        pass


def test_a_checkpoint_lock_that_stays_taken_is_busy_and_never_an_open(tmp_path, monkeypatch):
    """Another inspection holds that lock too, so it says nothing about a live connection."""
    database = state(tmp_path, "pending")
    flip(wal_of(database), 24)
    before = contents(database)
    sqlite = BusyThenFree(busy=10**9)
    monkeypatch.setattr(_wal_header.sqlite3, "connect", sqlite)
    monkeypatch.setattr(_wal_header, "_PAUSE", 0)

    assert wal_header_problem(database) == "database_busy"
    assert sqlite.asked == _wal_header._TRIES
    assert contents(database) == before


def test_a_checkpoint_lock_that_is_released_leads_to_the_comparison(tmp_path, monkeypatch):
    database = state(tmp_path, "pending")
    flip(wal_of(database), 24)
    sqlite = BusyThenFree(busy=2)
    monkeypatch.setattr(_wal_header.sqlite3, "connect", sqlite)
    monkeypatch.setattr(_wal_header, "_PAUSE", 0)

    assert wal_header_problem(database) == REFUSAL
    assert sqlite.asked == 3


def test_a_checkpoint_without_a_count_leads_to_the_comparison(tmp_path, monkeypatch):
    """SQLite answers -1 where it has no WAL open: that is not a served frame either."""
    database = state(tmp_path, "pending")
    flip(wal_of(database), 24)
    monkeypatch.setattr(_wal_header.sqlite3, "connect", BusyThenFree(busy=0, free=(0, -1, -1)))

    assert wal_header_problem(database) == REFUSAL


def test_a_main_file_cut_short_by_an_interrupted_checkpoint_is_still_named_damaged(tmp_path):
    """The main file's header already claims pages that the checkpoint never wrote."""
    database = state(tmp_path, "pending")
    found = frames(database, 4096)
    size = database.stat().st_size
    first_page = [frame for frame in found if frame[1] == 1]
    copy_into_main(database, 4096, first_page[-1:])
    assert database.stat().st_size == size
    flip(wal_of(database), 24)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        with pytest.raises(sqlite3.DatabaseError, match="malformed"):
            connection.execute("SELECT COUNT(*) FROM probe").fetchone()
    before = contents(database)

    assert wal_header_problem(database) == REFUSAL
    assert contents(database) == before


OTHER_PROCESS = """
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    print(connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0])
except sqlite3.OperationalError:
    print("locked")
"""


def test_the_check_leaves_the_locks_of_other_connections_in_the_process(tmp_path):
    """On POSIX, closing a descriptor of the main file would drop this connection's lock.

    Another process could then take the database out of WAL mode, which deletes the WAL.
    """
    database = state(tmp_path, "pending")
    flip(wal_of(database), 24)
    before = contents(database)
    with closing(sqlite3.connect(database)) as neighbour:
        neighbour.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        assert neighbour.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)

        # Nothing in this block may read the main file itself: that would drop the lock too.
        assert wal_header_problem(database) == REFUSAL
        result = subprocess.run(
            [sys.executable, "-c", OTHER_PROCESS, str(database)],
            env=minimal_env(),
            check=True,
            capture_output=True,
            text=True,
            timeout=allow(PROCESS_START_TIMEOUT),
        )

        assert result.stdout.strip() in ("wal", "locked")
    assert contents(database) == before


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


def test_the_guard_verifies_storage_on_both_sides_of_the_inspection(tmp_path, monkeypatch):
    """As for every other open under the guard: what was inspected is what was verified."""
    from teamup_core import collaboration as core

    database = tmp_path / "teamup.sqlite3"
    Collaboration(database, {}).close()
    events = []

    class Recording:
        def acquire(self, path, *, create):
            return SimpleNamespace(
                path=path, verify=lambda: events.append("verify"), close=lambda: None
            )

    def inspect(_path):
        events.append("inspect")
        return REFUSAL

    monkeypatch.setattr(core, "wal_header_problem", inspect)

    assert refusal(database, Recording()) == REFUSAL
    assert events == ["verify", "inspect", "verify"]


POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows locks belong to a handle; nothing is kept there"
)


@POSIX_ONLY
def test_two_threads_open_one_descriptor_for_one_main_file(tmp_path, monkeypatch):
    database = tmp_path / "main"
    database.write_bytes(b"main file")
    opened = []
    both = Barrier(2)
    real_open = os.open

    def slow_open(*arguments, **options):
        opened.append(arguments[0])
        sleep(0.2)
        return real_open(*arguments, **options)

    read_by = []

    def read():
        both.wait()
        with _wal_header._main_file(database) as main:
            read_by.append(main(0, 4))  # a thread that fails adds nothing

    monkeypatch.setattr(_wal_header.os, "open", slow_open)
    threads = [Thread(target=read) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert read_by == [b"main", b"main"]
    assert opened == [database]


@POSIX_ONLY
def test_a_file_replaced_between_the_lookup_and_the_open_is_kept_as_itself(tmp_path, monkeypatch):
    """A restore renames a new file into place: the descriptor is keyed by what it opened."""
    database = tmp_path / "main"
    database.write_bytes(b"old file")
    replacement = tmp_path / "restored"
    replacement.write_bytes(b"new file")
    old, new = (
        (status.st_dev, status.st_ino) for status in (database.stat(), replacement.stat())
    )
    closed = []
    real_open, real_close = os.open, os.close

    def replace_then_open(*arguments, **options):
        monkeypatch.setattr(_wal_header.os, "open", real_open)
        replacement.replace(database)
        return real_open(*arguments, **options)

    monkeypatch.setattr(_wal_header.os, "open", replace_then_open)
    monkeypatch.setattr(_wal_header.os, "close", lambda descriptor: closed.append(descriptor))
    try:
        with _wal_header._main_file(database) as main:
            assert main(0, 8) == b"new file"
        assert old not in _wal_header._KEPT and new in _wal_header._KEPT
        with _wal_header._main_file(database) as main:
            assert main(0, 8) == b"new file"
    finally:
        monkeypatch.setattr(_wal_header.os, "close", real_close)
    assert closed == []


@POSIX_ONLY
def test_a_second_descriptor_on_a_kept_file_is_never_closed(tmp_path, monkeypatch):
    """The lookup saw another file, the open found one that is kept already."""
    database = tmp_path / "main"
    database.write_bytes(b"main file")
    other = tmp_path / "other"
    other.write_bytes(b"other")
    with _wal_header._main_file(database) as main:
        assert main(0, 4) == b"main"
    kept, spare = dict(_wal_header._KEPT), list(_wal_header._SPARE)
    closed = []
    real_stat, real_close = os.stat, os.close

    def stale(path, **options):
        return real_stat(other if Path(path) == database else path, **options)

    monkeypatch.setattr(_wal_header.os, "stat", stale)
    monkeypatch.setattr(_wal_header.os, "close", lambda descriptor: closed.append(descriptor))
    try:
        with _wal_header._main_file(database) as main:
            assert main(0, 4) == b"main"
    finally:
        monkeypatch.setattr(_wal_header.os, "stat", real_stat)
        monkeypatch.setattr(_wal_header.os, "close", real_close)

    assert closed == []
    assert _wal_header._KEPT == kept
    assert len(_wal_header._SPARE) == len(spare) + 1


def test_a_main_file_that_goes_before_sqlite_opens_it_leaves_an_orphaned_wal(tmp_path, monkeypatch):
    """Without the refusal SQLite would create a new main file and delete the WAL."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    kept = wal_of(database).read_bytes()
    read_header = _wal_header._read_header

    def remove_then_read(path):
        database.unlink(missing_ok=True)
        return read_header(path)

    monkeypatch.setattr(_wal_header, "_read_header", remove_then_read)

    assert wal_header_problem(database) == ORPHANED
    assert not database.exists() and wal_of(database).read_bytes() == kept


def test_a_main_file_that_goes_before_the_comparison_leaves_an_orphaned_wal(tmp_path, monkeypatch):
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    kept = wal_of(database).read_bytes()

    def remove_then_none(path):
        path.unlink()
        return 0

    monkeypatch.setattr(_wal_header, "_served_frames", remove_then_none)

    assert wal_header_problem(database) == ORPHANED
    assert not database.exists() and wal_of(database).read_bytes() == kept


def test_a_wal_that_goes_during_the_inspection_is_a_go_ahead(tmp_path, monkeypatch):
    """A live connection removed it at its last close: there is nothing left to lose."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    before = database.read_bytes()

    def remove_then_none(path):
        wal_of(path).unlink()
        return 0

    monkeypatch.setattr(_wal_header, "_served_frames", remove_then_none)

    assert wal_header_problem(database) is None
    assert database.read_bytes() == before


def test_files_that_keep_going_and_coming_back_are_busy_after_three_looks(tmp_path, monkeypatch):
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    before = contents(database)
    looks = []

    def gone(path):
        looks.append(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(_wal_header, "_read_header", gone)

    assert wal_header_problem(database) == "database_busy"
    assert len(looks) == 3
    assert contents(database) == before


REPLACED = "database_replaced_during_inspection"


def truncate(database):
    os.truncate(database, 0)


def recreate_empty(database):
    database.unlink()
    database.write_bytes(b"")


@pytest.mark.parametrize("empty", [truncate, recreate_empty], ids=["same file", "another file"])
def test_a_main_file_emptied_before_the_probe_is_not_shown_to_sqlite(tmp_path, monkeypatch, empty):
    """SQLite deletes the WAL of an empty main file, so the probe must not ask about one."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    kept = wal_of(database).read_bytes()
    probe = _wal_header._served_frames

    def emptied_first(path):
        empty(path)
        return probe(path)

    monkeypatch.setattr(_wal_header, "_served_frames", emptied_first)

    assert wal_header_problem(database) == ORPHANED
    assert wal_of(database).read_bytes() == kept
    assert database.read_bytes() == b""


@pytest.mark.parametrize("empty", [truncate, recreate_empty], ids=["same file", "another file"])
def test_a_main_file_emptied_before_the_comparison_leaves_an_orphaned_wal(
    tmp_path, monkeypatch, empty
):
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    kept = wal_of(database).read_bytes()

    def emptied_then_none(path):
        empty(path)
        return 0

    monkeypatch.setattr(_wal_header, "_served_frames", emptied_then_none)

    assert wal_header_problem(database) == ORPHANED
    assert wal_of(database).read_bytes() == kept


def test_a_wal_that_sqlite_removed_from_an_emptied_main_file_is_never_a_go_ahead(
    tmp_path, monkeypatch
):
    """The main file is emptied after the last look at it: SQLite removes the WAL itself."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    size = _wal_header._size

    def emptied_after(path):
        found = size(path)
        if path == database:
            os.truncate(database, 0)
        return found

    monkeypatch.setattr(_wal_header, "_size", emptied_after)

    with pytest.raises(CollaborationError) as refused:
        Collaboration(database, {})
    assert refused.value.code == REPLACED
    assert not wal_of(database).exists()
    assert database.read_bytes() == b""


def other_file(database):
    replacement = database.with_name("replacement")
    replacement.write_bytes(database.read_bytes())
    replacement.replace(database)


@pytest.mark.parametrize("change", [truncate, recreate_empty, Path.unlink, other_file])
def test_a_wal_that_goes_while_the_main_file_changes_is_refused(tmp_path, monkeypatch, change):
    """Only beside the same main file does a vanished WAL mean a clean last close."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)

    def changed(path):
        change(path)
        wal_of(path).unlink()
        return 0

    monkeypatch.setattr(_wal_header, "_served_frames", changed)

    assert wal_header_problem(database) == REPLACED


def test_a_go_ahead_is_for_the_main_file_that_was_looked_at(tmp_path, monkeypatch):
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    probes = []

    def exchanged_and_live(path):
        probes.append(path)
        other_file(path)
        return 1

    monkeypatch.setattr(_wal_header, "_served_frames", exchanged_and_live)

    assert wal_header_problem(database) == "database_busy"
    assert len(probes) == 3


def vanishing_wal(monkeypatch, database):
    def gone(path):
        wal_of(path).unlink()
        return 0

    monkeypatch.setattr(_wal_header, "_served_frames", gone)


def failing_probe(monkeypatch, database):
    def fail(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(_wal_header, "_served_frames", fail)


def plain(monkeypatch, database):
    """A damaged pair that nothing else touches."""


COURSES = [(plain, REFUSAL), (vanishing_wal, None), (failing_probe, "database_unreadable")]


@pytest.mark.parametrize(("course", "expected"), COURSES)
@pytest.mark.parametrize("error", [errno.EIO, errno.EACCES], ids=["EIO", "PermissionError"])
def test_a_file_that_cannot_be_examined_is_a_category_at_every_look(
    tmp_path, monkeypatch, course, expected, error
):
    """Whichever look at the two files fails, the answer is a category and not a traceback."""
    pair = interrupted(tmp_path)
    flip(wal_of(pair), 24)
    real_stat = os.stat
    looks = 0
    for failing in range(1, 20):
        directory = tmp_path / str(failing)
        directory.mkdir()
        database = directory / pair.name
        shutil.copy(pair, database)
        shutil.copy(wal_of(pair), wal_of(database))
        ours = (str(database), str(wal_of(database)))
        seen = []

        def stat(path, *arguments, seen=seen, ours=ours, failing=failing, **options):
            if isinstance(path, (str, Path)) and str(path) in ours:
                seen.append(path)
                if len(seen) == failing:
                    raise OSError(error, os.strerror(error))
            return real_stat(path, *arguments, **options)

        with monkeypatch.context() as patch:
            course(patch, database)
            patch.setattr(_wal_header.os, "stat", stat)
            problem = wal_header_problem(database)
        if len(seen) < failing:
            assert problem == expected
            break
        looks += 1
        assert problem == "database_unreadable"
    assert looks >= 3


def emptied(database):
    os.truncate(database, 0)
    wal_of(database).unlink()


def exchanged(database):
    other_file(database)
    wal_of(database).unlink()


@pytest.mark.parametrize("change", [emptied, exchanged])
@pytest.mark.parametrize("after", [1, 2, 3])
def test_a_main_file_that_changes_between_two_looks_at_the_files_is_refused(
    tmp_path, monkeypatch, change, after
):
    """The WAL goes and the main file changes between one stat call and the next."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    ours = (str(database), str(wal_of(database)))
    real_stat = os.stat
    stats = []

    def look_again(path):
        monkeypatch.setattr(_wal_header.os, "stat", stat)  # the second look starts here
        raise FileNotFoundError(path)

    def stat(path, *arguments, **options):
        found = real_stat(path, *arguments, **options)
        if isinstance(path, (str, Path)) and str(path) in ours:
            stats.append(path)
            if len(stats) == after:
                change(database)
        return found

    monkeypatch.setattr(_wal_header, "_served_frames", look_again)

    assert wal_header_problem(database) == REPLACED
    assert len(stats) >= after


@pytest.mark.parametrize("change", [emptied, exchanged])
def test_a_main_file_that_changes_during_the_first_look_is_refused(tmp_path, monkeypatch, change):
    """Seen non-empty, then gone or exchanged together with its WAL: not a new database."""
    database = interrupted(tmp_path)
    flip(wal_of(database), 24)
    ours = (str(database), str(wal_of(database)))
    real_stat = os.stat
    stats = []

    def stat(path, *arguments, **options):
        found = real_stat(path, *arguments, **options)
        if isinstance(path, (str, Path)) and str(path) in ours:
            stats.append(path)
            if len(stats) == 1:
                change(database)
        return found

    monkeypatch.setattr(_wal_header.os, "stat", stat)

    assert wal_header_problem(database) == REPLACED


@pytest.mark.parametrize("start", [None, b""], ids=["absent", "empty"])
def test_a_database_being_created_during_the_look_is_not_a_lost_wal(tmp_path, monkeypatch, start):
    """Another process writes the first page between the two looks at the main file."""
    complete = tmp_path / "complete"
    Collaboration(complete, {}).close()
    database = tmp_path / "teamup.sqlite3"
    if start is not None:
        database.write_bytes(start)
    real_stat = os.stat
    stats = []

    def stat(path, *arguments, **options):
        try:
            return real_stat(path, *arguments, **options)
        finally:
            if isinstance(path, (str, Path)) and str(path) == str(database):
                stats.append(path)
                if len(stats) == 1:
                    shutil.copy(complete, database)

    monkeypatch.setattr(_wal_header.os, "stat", stat)

    assert wal_header_problem(database) is None
    assert len(stats) > 1


def test_a_main_file_exchanged_and_put_back_is_the_file_first_seen(tmp_path, monkeypatch):
    """What is remembered is the first main file seen, not the last one that changed."""
    database = tmp_path / "teamup.sqlite3"
    Collaboration(database, {}).close()
    aside = tmp_path / "aside"
    other = tmp_path / "other"
    other.write_bytes(database.read_bytes())
    real_stat = os.stat
    stats = []

    def stat(path, *arguments, **options):
        found = real_stat(path, *arguments, **options)
        if isinstance(path, (str, Path)) and str(path) == str(database):
            stats.append(path)
            if len(stats) == 1:
                database.replace(aside)
                other.replace(database)
            if len(stats) == 3:
                aside.replace(database)
        return found

    monkeypatch.setattr(_wal_header.os, "stat", stat)

    assert wal_header_problem(database) is None
    assert len(stats) >= 6
