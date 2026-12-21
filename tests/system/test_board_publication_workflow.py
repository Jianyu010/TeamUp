"""A leader revises the Board over MCP stdio, real Clients and a real Server."""

import asyncio
import json

from _stack import deploy, tool


def test_leader_publishes_the_board_over_mcp(ws):
    from teamup_server.collaboration import Collaboration

    server, developers = deploy(ws, names=("leader", "worker"), notify=False, start=False)
    store = Collaboration(server.db, {})
    for dev in developers:
        # Room leadership authority requires a human account.
        store.create_account(dev.name, "a sufficiently long password")
        config = json.loads(dev.config_path.read_text())
        config.pop("enrollment_key", None)
        config["account_token"] = store.login(dev.name, "a sufficiently long password")[
            "access_token"
        ]
        dev.config_path.write_text(json.dumps(config))
    server.start()
    for dev in developers:
        dev.start()

    async def scenario():
        async with developers[0].agent() as leader, developers[1].agent() as worker:
            for agent, name in ((leader, "Leader"), (worker, "Worker")):
                await tool(agent, "register", name=name, description="Tests the Board.")
            room = (await tool(leader, "create_room", name="Board", rules="Old"))["room_id"]
            await tool(worker, "join_room", room_id=room)
            for agent in (leader, worker):
                board = await tool(agent, "get_board", room_id=room)
                await tool(agent, "ack_board", room_id=room, version=board["version"])

            edit = {"room_id": room, "rules": "New rules", "protocol": "New protocol"}
            await tool(worker, "publish_board", error="forbidden", expected_version=1, **edit)
            published = await tool(leader, "publish_board", expected_version=1, **edit)
            assert published == {**edit, "version": 2, "can_edit": True}
            await tool(leader, "publish_board", error="conflict", expected_version=1, **edit)

            await tool(worker, "read_messages", error="board_ack_required", room_id=room)
            assert await tool(worker, "get_board", room_id=room) == {**edit, "version": 2}
            await tool(worker, "ack_board", room_id=room, version=2)
            [line] = [
                row["text"]
                for row in (await tool(worker, "read_messages", room_id=room))["messages"]
                if "Board version 2 published by Leader" in row["text"]
            ]
            assert "Read and acknowledge it." in line

    asyncio.run(asyncio.wait_for(scenario(), 50))
