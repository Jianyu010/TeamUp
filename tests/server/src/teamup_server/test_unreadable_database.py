"""A database file that SQLite cannot read is refused with a category (#781).

The contract is "A database file that cannot be read" in docs/modules/server-backup.md.
"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from functools import partial
from types import SimpleNamespace

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError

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
    """A storage guard that approves everything, to reach the guarded categories."""

    def acquire(self, path, *, create):
        return SimpleNamespace(path=path, verify=lambda: None, close=lambda: None)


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
    an empty WAL beside a database whose header it could read.
    """
    entries = set(os.listdir(database.parent))
    wal = f"{database}-wal"
    if guarded and (not os.path.exists(wal) or not os.path.getsize(wal)):
        entries -= {f"{database.name}-wal", f"{database.name}-shm"}
    return database.read_bytes(), sorted(entries)


def refusal(database, guard):
    with pytest.raises(CollaborationError) as refused:
        Collaboration(database, {}, storage_guard=guard)
    return refused.value.code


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
