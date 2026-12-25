"""A database file that SQLite cannot read is refused with a category (#781).

The contract is "A database file that cannot be read" in docs/modules/server-backup.md.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_core import collaboration as core
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.private_paths import FIRST_SETUP_MARKER

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env
from tests._source import SERVER_PYTHONPATH

PAGE = 4096


def text(valid):
    return b"These are meeting notes, not a database.\n" * 40


def cut_short(valid):
    return valid[:300]


def zeros(valid):
    return bytes(PAGE)


def first_page(valid):
    """The 100-byte database header is intact; the rest of its page is not."""
    return valid[:100] + b"\xa5" * (PAGE - 100) + valid[PAGE:]


def second_page(valid):
    return valid[:PAGE] + b"\xa5" * PAGE + valid[2 * PAGE :]


SHAPES = pytest.mark.parametrize("shape", [text, cut_short, zeros, first_page, second_page])


class Guard:
    """A storage guard that approves everything and counts how often it is closed."""

    def __init__(self):
        self.closed = 0

    def acquire(self, path, *, create):
        return SimpleNamespace(path=path, verify=lambda: None, close=self.close)

    def close(self):
        self.closed += 1


# What the Windows ``tmp_path`` fixture plants beside the database.
MARKER = {FIRST_SETUP_MARKER} if sys.platform == "win32" else set()

# Whether a file's mode keeps this process from it: not on Windows, where a
# mode is only the read-only flag, and not for root, whom no mode binds.
MODES_BIND = sys.platform != "win32" and os.geteuid() != 0


GUARDS = pytest.mark.parametrize(
    ("guard", "prefix"), [(None, ""), (Guard(), "private_path_")], ids=["plain", "guarded"]
)


def valid_database(tmp_path):
    database = tmp_path / "teamup.sqlite3"
    Collaboration(database, {}).close()
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA page_size").fetchone()[0] == PAGE
    assert not os.path.exists(f"{database}-wal")
    return database


def unreadable(tmp_path, shape):
    database = valid_database(tmp_path)
    database.write_bytes(shape(database.read_bytes()))
    return database


def state(database, *, guarded=False):
    """The file's bytes and its directory's entries, so a sidecar counts as a change.

    Every shape comes from a database in WAL mode, so nothing may change in the
    file. The guarded read-only inspection may leave SQLite's shared index and
    an empty WAL beside a database whose header it could read. On Windows the
    ``tmp_path`` fixture plants the first-setup marker, which the Server
    consumes at every start (server-backup.md, "Windows host"), refused or not.
    """
    entries = set(os.listdir(database.parent)) - {FIRST_SETUP_MARKER}
    wal = f"{database}-wal"
    if guarded and (not os.path.exists(wal) or not os.path.getsize(wal)):
        entries -= {f"{database.name}-wal", f"{database.name}-shm"}
    return database.read_bytes(), sorted(entries)


def refusal(database, guard):
    with pytest.raises(CollaborationError) as refused:
        Collaboration(database, {}, storage_guard=guard)
    return refused.value.code


def cause(database):
    """The primary SQLite result code behind a refusal."""
    with pytest.raises(CollaborationError) as refused:
        Collaboration(database, {})
    assert refused.value.code == "database_unreadable"
    return refused.value.__cause__.sqlite_errorcode & 0xFF


def run(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "teamup_server.main", *arguments],
        env=minimal_env({"PYTHONPATH": SERVER_PYTHONPATH}),
        check=False,
        capture_output=True,
        text=True,
        timeout=allow(PROCESS_START_TIMEOUT),
    )


# The Server composes a storage guard on Windows, which keeps the guarded name.
GUARDED_SERVER = sys.platform == "win32"
STARTUP_REFUSAL = ("private_path_" if GUARDED_SERVER else "") + "database_unreadable"


@SHAPES
@GUARDS
def test_an_unreadable_file_is_refused_and_left_as_it_is(tmp_path, shape, guard, prefix):
    database = unreadable(tmp_path, shape)
    before = state(database)

    assert refusal(database, guard) == f"{prefix}database_unreadable"
    assert state(database, guarded=guard is not None) == before


@GUARDS
def test_a_database_that_stays_locked_is_busy_and_opens_once_released(
    tmp_path, monkeypatch, guard, prefix
):
    database = valid_database(tmp_path)
    with closing(sqlite3.connect(database, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patched:
            # SQLite's own lock wait, cut from five seconds.
            patched.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0.05))
            assert refusal(database, guard) == f"{prefix}database_busy"
        writer.execute("ROLLBACK")

    Collaboration(database, {}, storage_guard=guard).close()


@SHAPES
def test_server_startup_names_the_category_without_a_traceback_or_a_path(tmp_path, shape):
    database = unreadable(tmp_path, shape)
    before = state(database)

    result = run("--db", str(database), "--port", "0")

    assert result.returncode == 2, result.stderr
    assert result.stderr.strip().endswith(f"error: {STARTUP_REFUSAL}")
    assert "Traceback" not in result.stderr + result.stdout
    assert str(tmp_path) not in result.stderr + result.stdout
    assert state(database, guarded=GUARDED_SERVER) == before


def test_an_offline_command_names_the_category_without_a_traceback_or_a_path(tmp_path):
    database = unreadable(tmp_path, text)
    before = state(database)

    result = run("accounts", "--db", str(database), "list")

    assert result.returncode == 2, result.stderr
    assert result.stderr.strip().endswith(f"error: {STARTUP_REFUSAL}")
    assert "Traceback" not in result.stderr + result.stdout
    assert str(tmp_path) not in result.stderr + result.stdout
    assert state(database, guarded=GUARDED_SERVER) == before


def beside_a_wal(tmp_path, contents):
    """A main file made by ``contents`` beside a WAL that holds a commit of a real database."""
    source = tmp_path / "source"
    source.mkdir()
    valid = valid_database(source)
    database = tmp_path / "teamup.sqlite3"
    with closing(sqlite3.connect(valid, isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("CREATE TABLE only_in_the_wal (x)")
        # The pair is copied while the writer is open, so the copy keeps its WAL.
        shutil.copyfile(f"{valid}-wal", f"{database}-wal")
        database.write_bytes(contents(valid.read_bytes()))
    assert Path(f"{database}-wal").stat().st_size > 32
    return database


def test_a_file_that_is_not_a_database_keeps_the_wal_beside_it(tmp_path):
    database = beside_a_wal(tmp_path, text)
    wal = Path(f"{database}-wal").read_bytes()

    assert refusal(database, None) == "database_unreadable"
    assert database.read_bytes() == text(b"")
    assert Path(f"{database}-wal").read_bytes() == wal


def test_sqlite_may_merge_the_wal_into_a_wrong_file_of_database_size(tmp_path):
    def padded(valid):
        return (text(valid) * (len(valid) // len(text(valid)) + 1))[: len(valid)]

    database = beside_a_wal(tmp_path, padded)
    before = database.read_bytes(), Path(f"{database}-wal").read_bytes()

    assert refusal(database, None) == "database_unreadable"
    if os.path.exists(f"{database}-wal"):
        assert (database.read_bytes(), Path(f"{database}-wal").read_bytes()) == before
    else:
        # SQLite read the header from the WAL and checkpointed at the close: the
        # WAL is gone because its commit is in the main file, not because it was dropped.
        assert b"CREATE TABLE only_in_the_wal" in database.read_bytes()


def test_what_sqlite_cannot_open_or_remove_is_unreadable(tmp_path):
    # Not a regular file: refused by its type, before any open, with no path.
    directory = tmp_path / "directory" / "teamup.sqlite3"
    directory.mkdir(parents=True)
    with pytest.raises(CollaborationError) as refused:
        Collaboration(directory, {})
    assert (str(refused.value), refused.value.__cause__) == ("database_unreadable", None)
    assert os.listdir(directory) == []
    assert os.listdir(directory.parent) == [directory.name]
    if hasattr(os, "mkfifo"):
        pipe = tmp_path / "pipe" / "teamup.sqlite3"
        pipe.parent.mkdir()
        os.mkfifo(pipe)
        assert refusal(pipe, None) == "database_unreadable"
        assert os.listdir(pipe.parent) == [pipe.name]
    if not MODES_BIND:
        return

    closed = tmp_path / "closed"
    closed.mkdir()
    database = valid_database(closed)
    before = database.read_bytes()
    os.chmod(database, 0)
    assert cause(database) == sqlite3.SQLITE_CANTOPEN
    os.chmod(database, 0o600)
    assert database.read_bytes() == before

    # A healthy database beside a sidecar of another account's: the database
    # is not damaged, and it opens once the sidecar can be opened.
    sidecar = tmp_path / "sidecar"
    sidecar.mkdir()
    database = valid_database(sidecar)
    before = database.read_bytes()
    wal = f"{database}-wal"
    open(wal, "wb").close()
    os.chmod(wal, 0)
    assert cause(database) == sqlite3.SQLITE_CANTOPEN
    assert database.read_bytes() == before
    os.chmod(wal, 0o600)
    Collaboration(database, {}).close()

    # A real I/O error: an interrupted writer's journal is played back, and
    # then cannot be deleted from a directory that does not allow it.
    locked = tmp_path / "locked"
    locked.mkdir()
    database = valid_database(locked)
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA journal_mode = DELETE")
    subprocess.run(
        [sys.executable, "-c", INTERRUPTED_WRITER, str(database)],
        env=minimal_env(),
        check=True,
        timeout=allow(PROCESS_START_TIMEOUT),
    )
    journal = Path(f"{database}-journal").read_bytes()
    assert journal
    os.chmod(locked, 0o500)
    try:
        assert cause(database) == sqlite3.SQLITE_IOERR
    finally:
        os.chmod(locked, 0o700)
    assert Path(f"{database}-journal").read_bytes() == journal


# Leaves a transaction that reached the main file with its rollback journal.
INTERRUPTED_WRITER = """
import os
import sqlite3
import sys

writer = sqlite3.connect(sys.argv[1], isolation_level=None)
writer.execute("PRAGMA cache_size = 5")
writer.execute("BEGIN")
writer.execute("CREATE TABLE unfinished (x)")
writer.executemany("INSERT INTO unfinished VALUES (?)", [("y" * 3000,) for _ in range(400)])
os._exit(0)
"""


def failing_connect(monkeypatch, error):
    def connect(*_arguments, **_options):
        raise error

    monkeypatch.setattr(sqlite3, "connect", connect)


def coded(kind, message, code):
    error = kind(message)
    if code is not None:
        error.sqlite_errorcode = code
    return error


MAPPED = [
    (sqlite3.SQLITE_NOTADB, "database_unreadable"),
    (sqlite3.SQLITE_CORRUPT, "database_unreadable"),
    (sqlite3.SQLITE_CANTOPEN, "database_unreadable"),
    (sqlite3.SQLITE_IOERR, "database_unreadable"),
    # Extended codes carry their primary code in the low byte.
    (sqlite3.SQLITE_CORRUPT_VTAB, "database_unreadable"),
    (sqlite3.SQLITE_CANTOPEN_ISDIR, "database_unreadable"),
    (sqlite3.SQLITE_IOERR_DELETE, "database_unreadable"),
    (sqlite3.SQLITE_BUSY, "database_busy"),
    (sqlite3.SQLITE_BUSY_SNAPSHOT, "database_busy"),
    (sqlite3.SQLITE_LOCKED, "database_busy"),
]


@pytest.mark.parametrize(("code", "category"), MAPPED, ids=[f"code{code}" for code, _ in MAPPED])
@pytest.mark.parametrize("guarded", [False, True], ids=["plain", "guarded"])
def test_the_result_code_names_the_category_whatever_the_message(
    tmp_path, monkeypatch, code, category, guarded
):
    guard = Guard() if guarded else None
    error = coded(sqlite3.DatabaseError, "a message SQLite never wrote", code)
    failing_connect(monkeypatch, error)

    with pytest.raises(CollaborationError) as refused:
        Collaboration(tmp_path / "teamup.sqlite3", {}, storage_guard=guard, allow_create=True)

    assert refused.value.code == ("private_path_" if guarded else "") + category
    assert str(refused.value) == refused.value.code
    assert refused.value.__cause__ is error
    assert guard is None or guard.closed == 1


UNMAPPED = [
    (sqlite3.OperationalError, "database disk image is malformed", sqlite3.SQLITE_READONLY),
    (sqlite3.OperationalError, "file is not a database", sqlite3.SQLITE_ERROR),
    (sqlite3.OperationalError, "disk I/O error", sqlite3.SQLITE_FULL),
    (sqlite3.DatabaseError, "unable to open database file", None),
    (sqlite3.OperationalError, "database is locked", None),
    (OSError, "file is not a database", None),
]


@pytest.mark.parametrize(
    ("kind", "message", "code"), UNMAPPED, ids=[f"{k.__name__}-{c}" for k, _, c in UNMAPPED]
)
@pytest.mark.parametrize("guarded", [False, True], ids=["plain", "guarded"])
def test_an_error_with_another_result_code_keeps_its_type_whatever_the_message(
    tmp_path, monkeypatch, kind, message, code, guarded
):
    guard = Guard() if guarded else None
    error = coded(kind, message, code)
    failing_connect(monkeypatch, error)

    with pytest.raises(kind) as raised:
        Collaboration(tmp_path / "teamup.sqlite3", {}, storage_guard=guard, allow_create=True)

    assert raised.value is error
    assert guard is None or guard.closed == 1


def no_such_table(connection, *_arguments):
    connection.execute("SELECT * FROM a_table_no_migration_made")


def not_sqlite(*_arguments):
    raise RuntimeError("database disk image is malformed")


@pytest.mark.parametrize(
    ("step", "kind"), [(no_such_table, sqlite3.OperationalError), (not_sqlite, RuntimeError)]
)
def test_a_failing_migration_is_not_relabelled(tmp_path, monkeypatch, step, kind):
    guard = Guard()
    database = valid_database(tmp_path)
    monkeypatch.setattr(core, "initialize_room_changes", step)

    with pytest.raises(kind) as raised:
        Collaboration(database, {}, storage_guard=guard)

    assert type(raised.value) is kind
    assert guard.closed == 1


class Elsewhere(Guard):
    """A guard that serves another path than the one requested, as it may."""

    def __init__(self, path):
        super().__init__()
        self.path = path

    def acquire(self, path, *, create):
        return SimpleNamespace(path=self.path, verify=lambda: None, close=self.close)


def test_a_guarded_path_that_is_not_a_regular_file_keeps_the_guarded_name(tmp_path):
    served = tmp_path / "served"
    if hasattr(os, "mkfifo"):
        os.mkfifo(served)
    else:
        served.mkdir()
    guard = Elsewhere(served)

    with pytest.raises(CollaborationError) as refused:
        Collaboration(tmp_path / "requested", {}, storage_guard=guard, allow_create=True)

    assert refused.value.code == "private_path_database_unreadable"
    assert guard.closed == 1
    assert sorted(os.listdir(tmp_path)) == sorted({"served", *MARKER})


def corrupt_in_a_migration(*_arguments):
    raise coded(sqlite3.DatabaseError, "a message SQLite never wrote", sqlite3.SQLITE_CORRUPT)


def test_a_mapped_result_code_inside_a_migration_names_the_category(tmp_path, monkeypatch):
    guard = Guard()
    database = valid_database(tmp_path)
    monkeypatch.setattr(core, "initialize_room_changes", corrupt_in_a_migration)

    assert refusal(database, guard) == "private_path_database_unreadable"
    assert guard.closed == 1
    monkeypatch.undo()
    Collaboration(database, {}).close()


def test_the_guard_is_closed_once_when_a_damaged_page_refuses_the_open(tmp_path):
    guard = Guard()

    assert refusal(unreadable(tmp_path, second_page), guard) == "private_path_database_unreadable"
    assert guard.closed == 1
