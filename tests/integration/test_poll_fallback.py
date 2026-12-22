"""#341: a session TeamUp cannot wake is told to poll, and polling makes it reachable."""

import asyncio
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)


def server_report(db_path, member_id):
    """The reachability report the Server stored with the member's latest heartbeat."""
    with closing(sqlite3.connect(db_path)) as connection:
        row = connection.execute(
            "SELECT reachability FROM leadership_heartbeats WHERE member_id = ?", (member_id,)
        ).fetchone()
    return None if row is None or row[0] is None else json.loads(row[0])


async def run(root, port):
    leader = Developer(root, "alice", port)
    seed_accounts(private_data_dir(root) / "server.db", leader)
    with (
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
        ) as server,
        leader.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        # No harness plugin attaches, so nothing can wake this session.
        async with leader.agent() as agent:
            profile = await tool(
                agent, "register", name="Contract Reviewer",
                description="Reviews contracts and reports findings.",
            )
            assert "wake_readiness" not in profile  # register stays a plain profile.
            readiness = (await tool(agent, "binding_status"))["wake_readiness"]
            assert readiness["blocker"] == "no_driver"
            assert readiness["poll"]["interval_seconds"] == 60
            assert "teamup_notifications" in readiness["poll"]["instruction"]
            member_id = profile["member_id"]
            await tool(agent, "create_room", name="Review room")

            # Following the instruction: one poll makes the session report `polling`.
            await tool(agent, "notifications")
            status = await tool(agent, "binding_status")
            assert status["wake_readiness"]["state"] == "polling"
            assert status["wake_readiness"]["blocker"] == "no_driver"
            # The Server accepts the new state, so it counts the leader as reachable.
            async with asyncio.timeout(30):
                while (server_report(private_data_dir(root) / "server.db", member_id) or {}).get("state") != "polling":
                    await asyncio.sleep(0.2)


def test_an_unwakeable_session_is_told_to_poll_and_polling_reaches_the_server():
    with tempfile.TemporaryDirectory(prefix="tu-poll-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def scenario():
            async with asyncio.timeout(90):
                await run(Path(directory), available_port())

        asyncio.run(scenario())
