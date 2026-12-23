"""#336: a leader whose wake is connected but not granted learns the real blocker."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from test_loop import (
    Developer,
    available_port,
    dump_if_slow,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import wake_receiver, wake_session


async def at_risk_notice(agent, room_id):
    """The leader's `leadership_at_risk` notice, once the Server's sweep writes it."""
    with dump_if_slow("the leadership_at_risk notice"):
        async with asyncio.timeout(45):
            while True:
                page = await tool(agent, "notifications")
                for notice in page["notifications"]:
                    if notice.get("kind") == "leadership_at_risk" and notice.get("room_id") == room_id:
                        return notice
                await asyncio.sleep(0.5)


async def run(root, port):
    leader = Developer(root, "alice", port)
    harness = wake_session(root, "leader")
    config = json.loads(leader.config_path.read_text())
    config["bindings"][0].update(harness=harness.kind, session_key=harness.session_id)
    leader.config_path.write_text(json.dumps(config))
    leader.harness = harness  # The owner CLI addresses this session.
    # A real account makes the creator the room leader; plain `serve` has no
    # signed-in console, so no console default grants wake either.
    seed_accounts(private_data_dir(root) / "server.db", leader)

    with (
        wake_receiver(leader, harness) as receiver,
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
        ) as server,
        leader.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with harness.running(), leader.agent(harness.env()) as agent:
            await tool(
                agent, "register", name="Contract Reviewer",
                description="Reviews contracts and reports findings.",
            )
            room_id = (await tool(agent, "create_room", name="Review room"))["room_id"]
            board = await tool(agent, "get_board", room_id=room_id)
            await tool(agent, "ack_board", room_id=room_id, version=board["version"])

            # Every membership has wake by default: with no owner record the
            # leader is wakeable in its new room without any connect_wake call.
            with dump_if_slow("wake readiness"):
                async with asyncio.timeout(30):
                    while True:
                        status = await tool(agent, "binding_status")
                        if status["wake_readiness"]["state"] == "ready":
                            break
                        await asyncio.sleep(0.2)
            assert status["wake_connected"] is True
            assert status["wake_readiness"] == {
                "state": "ready", "rooms": None, "blocker": None, "action": None, "poll": None,
            }
            # The owner revokes it: wake stays connected, but nothing grants room wake.
            if receiver is not None:
                attempts = receiver.attempts
            await asyncio.to_thread(leader.grant_wake)
            receipt = await tool(agent, "connect_wake")
            assert receipt["wake_connected"] is True
            readiness = receipt["wake_readiness"]
            assert readiness["state"] == "disabled"
            assert readiness["blocker"] == "no_permitted_rooms"
            status = await tool(agent, "binding_status")
            assert status["wake_connected"] is True
            assert status["wake_readiness"]["blocker"] == "no_permitted_rooms"

            notice = await at_risk_notice(agent, room_id)
            text = notice["text"]
            assert "wake is turned off for this session or its wake permission admits no rooms" in text
            assert f"teamup-client wake --room {room_id}" in text
            assert "teamup_connect_wake alone does not grant room wake permission" in text
            assert harness.received == []
            if receiver is not None:
                assert receiver.attempts == attempts


def test_connected_but_ungranted_leader_gets_a_notice_naming_the_blocker(monkeypatch):
    # Arm the stall watcher so a failed or slow tool call leaves stacks behind (#640).
    monkeypatch.setenv("TEAMUP_TEST_SERVER_STALL_DUMP", "1")
    with tempfile.TemporaryDirectory(prefix="tu-ready-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def scenario():
            async with asyncio.timeout(90):
                await run(Path(directory), available_port())

        asyncio.run(scenario())
