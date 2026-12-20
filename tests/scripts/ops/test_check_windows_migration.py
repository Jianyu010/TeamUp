import sqlite3
import subprocess
import sys
from pathlib import Path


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
