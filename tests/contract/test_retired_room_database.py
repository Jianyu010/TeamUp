"""Files written by the retired Slack and Feishu backends can remain on users' machines."""

import sqlite3
from contextlib import closing

import pytest
from teamup_core import Collaboration

# The marker in those files. It is a literal so that the check outlives the code
# that wrote them.
MARKER = 1413893169


def test_native_refuses_a_marked_database_and_leaves_it_unchanged(tmp_path):
    path = tmp_path / "room.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"PRAGMA application_id = {MARKER}")
        db.execute("CREATE TABLE history (entry TEXT)")
        db.execute("INSERT INTO history VALUES ('kept')")
    before = path.read_bytes()

    with pytest.raises(ValueError, match="Fold database cannot serve Native commands"):
        Collaboration(path, {})

    assert path.read_bytes() == before


def test_native_opens_an_unmarked_database(tmp_path):
    path = tmp_path / "room.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE history (entry TEXT)")
    Collaboration(path, {})
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'rooms'").fetchone()
