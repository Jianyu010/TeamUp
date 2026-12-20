"""Handoff refusals carry typed reasons through the bound MCP process."""

import asyncio
import json
import sys
from contextlib import AsyncExitStack
from uuid import uuid4

import pytest

from _stack import deploy, tool


async def registered(session, name):
    return (
        await tool(session, "register", name=name, description="Checks refusals.")
    )["member_id"]


async def acknowledge(session, room):
    board = await tool(session, "get_board", room_id=room)
    await tool(session, "ack_board", room_id=room, version=board["version"])


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="wake over a Unix socket is POSIX-only",
)
def test_handoff_refusal_reasons_over_mcp(ws):
    from teamup_server.collaboration import Collaboration

    server, developers = deploy(
        ws, names=("creator", "peer"), notify=False, start=False
    )
    store = Collaboration(server.db, {})
    for dev in developers:
        store.create_account(dev.name, "a sufficiently long password")
        token = store.login(dev.name, "a sufficiently long password")["access_token"]
        cfg = json.loads(dev.config_path.read_text())
        cfg.pop("enrollment_key", None)
        cfg["account_token"] = token
        dev.config_path.write_text(json.dumps(cfg))
    for dev in developers[1:]:
        dev.reachable()
    server.start()
    for dev in developers:
        dev.start()

    async def scenario():
        async with AsyncExitStack() as stack:
            for dev in developers[1:]:
                await stack.enter_async_context(dev.harnesses[0].running())
            owner = await stack.enter_async_context(developers[0].agent())
            peer = await stack.enter_async_context(developers[1].agent())
            owner_id = await registered(owner, "Coordinator")
            peer_id = await registered(peer, "Peer")
            room = (await tool(owner, "create_room", name="Reasons"))["room_id"]
            await tool(peer, "join_room", room_id=room)
            for agent in (owner, peer):
                await acknowledge(agent, room)
            members = (await tool(owner, "list_room_members", room_id=room))["members"]
            membership_id = next(
                row["membership_id"] for row in members if row["member_id"] == peer_id
            )
            epoch = (
                await tool(owner, "room_leadership_candidates", room_id=room)
            )["leadership_epoch"]

            async def refusal(**arguments):
                response = await owner.call_tool(
                    "teamup_handoff_room_leadership", arguments
                )
                assert response.isError, response.content
                return response.content[0].text

            text = await refusal(
                room_id=room, leadership_epoch=epoch + 1, mode="auto"
            )
            assert "reason: stale_epoch" in text, text

            text = await refusal(
                room_id=room,
                leadership_epoch=epoch,
                mode="choose",
                member_id=peer_id,
                membership_id=membership_id,
            )
            assert "reason: successor_unavailable" in text, text

            text = await refusal(
                room_id=room,
                leadership_epoch=epoch,
                mode="choose",
                member_id=str(uuid4()),
                membership_id="0" * 32,
            )
            assert "reason: not_a_member" in text, text

            pending = await tool(
                owner,
                "handoff_room_leadership",
                room_id=room,
                leadership_epoch=epoch,
                mode="defer",
                leave=True,
            )
            text = await refusal(
                room_id=room,
                leadership_epoch=pending["leadership_epoch"],
                mode="defer",
                leave=False,
            )
            assert "reason: defer_pending" in text, text
            assert owner_id != peer_id

    asyncio.run(asyncio.wait_for(scenario(), 65))
