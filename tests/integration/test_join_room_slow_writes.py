"""A join that waits on a slow write fails cleanly, and a retry adds one membership (#737).

A held write lock on the Server's database is the portable stand-in for a slow
disk: the write on the join's path has to wait, exactly as it would behind a
slow flush or checkpoint, and the test controls how long. Injecting a delay into
``fsync`` itself would not reach SQLite's own writes, and a real slow disk is
not reproducible on CI.

What this pins, from the measurements on issue #737:

* the call fails while the write is still blocked, at about 5.7 s rather than
  at the agent's 15 s limit. The Server's ``BEGIN IMMEDIATE`` gives up on
  SQLite's 5 s busy timeout (``database is locked`` in ``server.log``), and the
  caller gets ``command_outcome_unknown``;
* the join does not apply, then or after the block is released. That is a fact
  about this fault, not a promise of ``command_outcome_unknown``, which says
  only that the command may have been dispatched (room-sync.md): the Server's
  transaction never began, so it had nothing to finish, and an unknown command
  is never resent without a retry;
* a retry afterwards adds exactly one membership, and the join is recorded once.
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
from tests.integration._join_records import joins, memberships
from tests.scenarios._stack import allow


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
            joined = await tool(member, "register", name="Joiner", description="Joins the room.")
            joiner_id = joined["member_id"]
            room = (await tool(creator, "create_room", name="Slow write"))["room_id"]
            assert memberships(database, room) == 1

            with closing(connect(database)) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                # The Server's BEGIN IMMEDIATE waits out SQLite's busy timeout while the
                # lock is held, then fails: the caller gets command_outcome_unknown.
                await tool(member, "join_room", room_id=room, error="command_outcome_unknown")
                assert memberships(database, room) == 1, "the join applied while blocked"
                blocker.rollback()

            # Unknown does not mean "not applied". Here the Server's transaction
            # never began, so it has nothing to finish once the lock is gone, and
            # an unknown command is not resent without a retry.
            await asyncio.sleep(allow(2.0))
            assert memberships(database, room) == 1, "the join applied after the failure"

            await tool(member, "join_room", room_id=room)
            assert memberships(database, room) == 2, "the retry must add exactly one member"
            assert joins(database, room, joiner_id) == (1, 1, 1), (
                "the join is not recorded exactly once after the retry"
            )


def test_a_join_blocked_on_a_slow_write_fails_cleanly_and_retries_once():
    with tempfile.TemporaryDirectory(prefix="tu-737-") as directory:
        asyncio.run(run(Path(directory), available_port()))
