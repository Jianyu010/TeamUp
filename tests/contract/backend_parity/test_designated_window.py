"""Real single-host projection, bounded history after a lost receipt."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests.integration.test_loop import tool

from .authority_peers import authority_peers


@pytest.mark.parametrize(("provider", "window"), [("slack", 100), ("feishu", 50)])
def test_only_first_history_page_can_confirm_delivery(provider, window):
    async def exercise(root):
        async with authority_peers(provider, root) as peers:
            await peers.assert_locked()
            agent = peers.a
            await tool(agent, "register", name="Lead", description="Window test")
            room = peers.room_id
            await tool(agent, "join_room", room_id=room)
            board = await tool(agent, "get_board", room_id=room)
            await tool(agent, "ack_board", room_id=room, version=board["version"])
            wire = peers.wire
            wire.lose_ack = True
            first = await tool(
                agent,
                "send_message",
                room_id=room,
                client_message_id="first",
                text="first",
            )
            wire.lose_ack = False
            assert len(wire.posts) == 1
            for _ in range(window):
                wire.inject("later", author="human")
            before = len(wire.reads)
            status = await peers.project()
            assert status["pending"] == first["message_id"]
            assert status["state"] == "uncertain"
            assert len(wire.reads) == before + 1
            assert len(wire.posts) == 1
            # Put the pinned observation at the last visible position.
            wire.inject(wire.posts[0])
            for _ in range(window - 1):
                wire.inject("later", author="human")
            assert (await peers.project())["cursor"] == first["message_id"]
            assert len(wire.posts) == 1

    with TemporaryDirectory(dir="/tmp") as directory:
        asyncio.run(exercise(Path(directory) / "authority"))
