"""A join that waits on a slow write fails cleanly, and a retry adds one membership (#737).

A held write lock on the Server's database is the portable stand-in for a slow
disk: the write on the join's path has to wait, exactly as it would behind a
slow flush or checkpoint, and the test controls how long. Injecting a delay into
``fsync`` itself would not reach SQLite's own writes, and a real slow disk is
not reproducible on CI.

What this pins, from the measurements on issue #737:

* the call fails while the write is still blocked, at the room-command timeout
  (about 5.6 s) rather than at the agent's 15 s limit;
* nothing is applied behind the caller's back, not even after the block is
  released and the Client has had time to finish;
* a retry afterwards adds exactly one membership.
"""

import asyncio
import json
import tempfile
from contextlib import closing
from pathlib import Path
from sqlite3 import connect

from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import isolated_home
from tests.scenarios._stack import allow


def memberships(database, room_id):
    with closing(connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT COUNT(*) FROM room_members WHERE room_id = ?", (room_id,)
        ).fetchone()[0]


async def run(root, port):
    owner, joiner = Developer(root, "owner", port), Developer(root, "joiner", port)
    database = private_data_dir(root) / "server.db"
    keys = json.dumps({"owner": owner.enrollment_key, "joiner": joiner.enrollment_key})
    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", database, "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys}, home=isolated_home(),
        ) as server,
        owner.daemon(), joiner.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with owner.agent() as creator, joiner.agent() as member:
            await tool(creator, "register", name="Owner", description="Creates the room.")
            await tool(member, "register", name="Joiner", description="Joins the room.")
            room = (await tool(creator, "create_room", name="Slow write"))["room_id"]
            assert memberships(database, room) == 1

            with closing(connect(database)) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                # The room-command timeout answers while the write is still blocked.
                await tool(member, "join_room", room_id=room, error="command_outcome_unknown")
                assert memberships(database, room) == 1, "the join applied while blocked"
                blocker.rollback()

            # The Client had the whole blocked window and a little more: the join
            # must not have taken effect behind the caller's back.
            await asyncio.sleep(allow(2.0))
            assert memberships(database, room) == 1, "the join applied after the failure"

            await tool(member, "join_room", room_id=room)
            assert memberships(database, room) == 2, "the retry must add exactly one member"


def test_a_join_blocked_on_a_slow_write_fails_cleanly_and_retries_once():
    with tempfile.TemporaryDirectory(prefix="tu-737-") as directory:
        asyncio.run(run(Path(directory), available_port()))
