import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ops import check_windows_migration


def test_archive_check_blocks_only_when_a_path_is_recorded(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    database = tmp_path / "teamup.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
        connection.execute(
            "CREATE TABLE private_room_archives(room_id TEXT, artifact_path TEXT)"
        )
        connection.execute(
            "INSERT INTO private_room_archives VALUES('one', NULL)"
        )
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert '"recorded_archive_paths": 0' in result.stdout

    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO private_room_archives VALUES('two', 'C:/private/archive')"
        )
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert '"status": "migration_blocked"' in result.stdout
    assert "C:/private/archive" not in result.stdout


def test_unknown_schema_is_inconclusive(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    database = tmp_path / "unknown.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE other(x)")
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert '"status": "unknown_schema"' in result.stdout


def _run(script, database):
    return subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_zero_length_and_journal_and_wal_are_inconclusive(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    empty = tmp_path / "empty.sqlite3"
    empty.touch()
    result = _run(script, empty)
    assert result.returncode == 2
    assert '"status": "database_uninitialized"' in result.stdout

    with_journal = tmp_path / "journal.sqlite3"
    with sqlite3.connect(with_journal) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    Path(str(with_journal) + "-journal").write_bytes(b"journal")
    result = _run(script, with_journal)
    assert result.returncode == 2
    assert '"status": "inconclusive_journal"' in result.stdout

    with_wal = tmp_path / "wal.sqlite3"
    with sqlite3.connect(with_wal) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    Path(str(with_wal) + "-wal").write_bytes(b"wal")
    result = _run(script, with_wal)
    assert result.returncode == 2
    assert '"status": "inconclusive_wal"' in result.stdout


def test_symlinked_database_wal_is_still_inconclusive(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    target = tmp_path / "real.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    link = tmp_path / "link.sqlite3"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unavailable")
    Path(str(target) + "-wal").write_bytes(b"wal")
    result = _run(script, link)
    assert result.returncode == 2
    assert '"status": "inconclusive_wal"' in result.stdout


def _database(tmp_path):
    database = tmp_path.resolve() / "teamup.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    connection.close()
    assert check_windows_migration.check(database)["status"] == "ok"
    return database


def test_an_empty_journal_stops_the_check_and_an_empty_wal_does_not(tmp_path):
    database = _database(tmp_path)
    Path(f"{database}-wal").touch()
    assert check_windows_migration.check(database)["status"] == "ok"
    Path(f"{database}-journal").touch()
    assert check_windows_migration.check(database) == {"status": "inconclusive_journal"}


@pytest.mark.parametrize("name", ["journal", "wal"])
def test_a_link_without_a_target_is_inconclusive(tmp_path, name):
    database = _database(tmp_path)
    Path(f"{database}-{name}").symlink_to(tmp_path / "missing")
    assert check_windows_migration.check(database) == {"status": f"inconclusive_{name}"}


@pytest.mark.parametrize("error", ["EACCES", "EIO", 5, 1450, 53, 21])
@pytest.mark.parametrize("name", ["journal", "wal"])
def test_a_file_that_cannot_be_looked_at_is_inconclusive(
    tmp_path, failed_look, name, error
):
    database = _database(tmp_path)
    sidecar = Path(f"{database}-{name}")
    sidecar.write_bytes(b"left over")
    failed_look(sidecar, error)
    assert check_windows_migration.check(database) == {"status": f"inconclusive_{name}"}
    assert sidecar.read_bytes() == b"left over"
