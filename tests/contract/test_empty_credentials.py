"""An empty credential never identifies an account or a member."""

import sqlite3
from contextlib import closing
from uuid import UUID

import pytest
from teamup_core import Collaboration, CollaborationError


def test_empty_credentials_never_resolve(tmp_path):
    path = tmp_path / "native.db"
    db = Collaboration(path, {})
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(
            "INSERT INTO accounts(owner_id,username,password_digest) VALUES('member','alice','')"
        )
    for call in (
        lambda: db.login("alice", "test password for fixture"),
        lambda: db.create_room("", "demo", None, None),
        lambda: db.read_board("", str(UUID(int=1))),
        lambda: db.list_rooms(""),
        lambda: db.get_member(""),
    ):
        with pytest.raises(CollaborationError, match="unauthorized"):
            call()
