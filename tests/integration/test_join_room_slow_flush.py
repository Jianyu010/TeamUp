"""Slow flushes time the caller out, the join still applies, and a retry adds one (#737).

This is the fault the issue reported: not a locked database, but writes that
take time. Waiting for a lock ends after about five seconds, so it can never
show what several slow flushes inside one call do. Here every ``commit()`` in
the Server and in both Clients takes a controlled time while the control file
exists (see ``_slow_flush/sitecustomize.py``), and no lock is held.

What this pins:

* the call ends at the agent's 15 s limit, not at a room-command timeout;
* the join still takes effect afterwards, because the Client finishes the
  request the caller gave up on — which is what the error already says;
* a retry adds the member only once.

Choosing the delay: it has to stay under the room-command timeout (about
5.7 s), or the call fails early and this becomes the locked-database test
instead. That timeout was measured to apply to waiting for a lock, not to a
commit's own duration — a 6 s commit still took the 15 s path — but the margin
was too thin to rely on, so the test uses 4 s. The join window sees about ten
commits, so the total still passes the agent's fixed 15 s limit, which is not
scaled by ``allow()``. Anyone tuning this must keep both sides: under the
room-command timeout per step, over 15 s in total.
"""

import asyncio
import json
import os
import tempfile
import time
from contextlib import closing
from pathlib import Path
from sqlite3 import connect

from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import isolated_home
from tests._source import CLIENT_PYTHONPATH, SERVER_PYTHONPATH
from tests.scenarios._stack import allow

INJECT = Path(__file__).parent / "_slow_flush"
# Under the room-command timeout (about 5.7 s) per step, and over the agent's
# fixed 15 s limit in total across the join window's ten commits. See the
# module docstring before changing either side.
FLUSH_SECONDS = 4.0


def memberships(database, room_id):
    with closing(connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT COUNT(*) FROM room_members WHERE room_id = ?", (room_id,)
        ).fetchone()[0]


async def run(root, port, control):
    owner, joiner = Developer(root, "owner", port), Developer(root, "joiner", port)
    database = private_data_dir(root) / "server.db"
    keys = json.dumps({"owner": owner.enrollment_key, "joiner": joiner.enrollment_key})
    slow = {"TEAMUP_TEST_SLOW_FLUSH_FILE": str(control)}
    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", database, "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys,
             "PYTHONPATH": f"{INJECT}{os.pathsep}{SERVER_PYTHONPATH}", **slow},
            home=isolated_home(),
        ) as server,
        process(
            "teamup_client.main", "client/shared/src",
            ["serve", "--config", str(owner.config_path)], owner.log,
            {"PYTHONPATH": f"{INJECT}{os.pathsep}{CLIENT_PYTHONPATH}", **slow},
            home=owner.config_path.parent,
        ) as owner_daemon,
        process(
            "teamup_client.main", "client/shared/src",
            ["serve", "--config", str(joiner.config_path)], joiner.log,
            {"PYTHONPATH": f"{INJECT}{os.pathsep}{CLIENT_PYTHONPATH}", **slow},
            home=joiner.config_path.parent,
        ) as joiner_daemon,
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        wait_for_start(lambda: client_is_ready(owner.socket_path, owner_daemon), owner_daemon)
        wait_for_start(lambda: client_is_ready(joiner.socket_path, joiner_daemon), joiner_daemon)
        async with owner.agent() as creator, joiner.agent() as member:
            await tool(creator, "register", name="Owner", description="Creates the room.")
            await tool(member, "register", name="Joiner", description="Joins the room.")
            room = (await tool(creator, "create_room", name="Slow flush"))["room_id"]
            assert memberships(database, room) == 1

            control.write_text(str(FLUSH_SECONDS), encoding="ascii")
            started = time.monotonic()
            answer = await member.call_tool("teamup_join_room", {"room_id": room})
            waited = time.monotonic() - started
            control.unlink(missing_ok=True)

            # 1. the caller is told the Client did not answer, at its own limit.
            assert answer.isError, answer.content
            assert "did not answer in time" in answer.content[0].text
            assert waited >= 15.0, f"the call ended after {waited:.2f}s, before the limit"

            # 2. the join still takes effect: the Client finishes the request.
            deadline = time.monotonic() + allow(20.0)
            while memberships(database, room) == 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.2)
            assert memberships(database, room) == 2, "the join never took effect"

            # 3. a retry adds the member only once.
            await tool(member, "join_room", room_id=room)
            assert memberships(database, room) == 2, "the retry added a second membership"


def test_slow_flushes_time_the_caller_out_and_the_join_still_applies_once():
    with tempfile.TemporaryDirectory(prefix="tu-737-flush-") as directory:
        root = Path(directory)
        asyncio.run(run(root, available_port(), root / "slow-flush.control"))
