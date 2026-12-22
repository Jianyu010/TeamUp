"""Real Server, Client and stdio peers. No harness automation or real credentials."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)


def test_offline_arrival_reconnect_and_generation_fence():
    async def exercise(root):
        port = available_port()
        a = Developer(root, "alice", port)
        b = Developer(root, "bob", port)
        keys = json.dumps({"alice": a.enrollment_key, "bob": b.enrollment_key})
        with process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with a.daemon():
                async with a.agent() as leader:
                    await tool(
                        leader, "register", name="Lead", description="Leads work"
                    )
                    room = (
                        await tool(leader, "create_room", name="Test", rules="Test")
                    )["room_id"]
                    await tool(leader, "get_board", room_id=room)
                    await tool(leader, "ack_board", room_id=room, version=1)
            with b.daemon():
                async with b.agent() as peer:
                    member = await tool(
                        peer, "register", name="Peer", description="Tests"
                    )
                    await tool(peer, "join_room", room_id=room)
                    await tool(peer, "join_room", room_id=room)
            a.socket_path.unlink(missing_ok=True)
            with a.daemon():
                async with a.agent() as leader:
                    async with asyncio.timeout(15):
                        while not (rows := await arrivals(leader)):
                            await asyncio.sleep(0.1)
                    (row,) = rows
                    assert row == {
                        "kind": "member_joined",
                        "event_id": row["event_id"],
                        "room_id": room,
                        "member_id": member["member_id"],
                        "role_description": "Peer",
                    }
                    assert a.desktop_notices() == []
            a.socket_path.unlink(missing_ok=True)
            with a.daemon():
                async with a.agent() as leader:
                    assert await arrivals(leader) == [row]
                    await tool(leader, "leave_room", room_id=room)
                    assert not await arrivals(leader)
                    await tool(leader, "join_room", room_id=room)
                    await tool(leader, "get_board", room_id=room)
                    await tool(leader, "ack_board", room_id=room, version=1)
                    assert not await arrivals(leader)

    async def arrivals(peer):
        page = await tool(peer, "notifications")
        return [n for n in page["notifications"] if n.get("kind") == "member_joined"]

    with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as tmp:
        asyncio.run(exercise(Path(tmp)))
