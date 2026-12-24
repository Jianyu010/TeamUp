"""A damaged WAL header must not hide committed data at startup (#554).

The contract is "Damaged WAL header" in docs/modules/server-backup.md.
"""

import subprocess
import sys
from pathlib import Path

import pytest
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
