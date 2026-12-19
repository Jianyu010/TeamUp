"""Temporary local authority and independent stdio MCP peers for release tests."""

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.integration.test_loop import (
    Developer,
    available_port,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    trust_room_accounts,
    wait_for,
)

from .private_release_helpers import Harness


@asynccontextmanager
async def native_room(provider, count, *, successor=False):
    assert provider == "native"
    with TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp"
    ) as directory:
        root = Path(directory)
        port = available_port()
        users = ("alice", "bob", "carol", "dan")[:count]
        developers = [Developer(root, user, port) for user in users]
        harness = Harness(developers[1]) if successor else None
        db = root / "server.db"
        accounts = seed_accounts(db, *developers)
        async with AsyncExitStack() as stack:
            server = stack.enter_context(
                process(
                    "teamup_server.main",
                    "server/src",
                    ["--db", db, "--port", port],
                    root / "server.log",
                )
            )
            wait_for(lambda: tcp_is_ready(port), server)
            if harness:
                env = await stack.enter_async_context(harness.listening())
            peers, ids = [], []
            for index, dev in enumerate(developers):
                stack.enter_context(dev.daemon())
                agent = (
                    dev.agent(env, identity_source="claude-code")
                    if harness and index == 1
                    else dev.agent()
                )
                peer = await stack.enter_async_context(agent)
                member = await tool(
                    peer, "register", name=users[index], description="Parity fixture"
                )
                peers.append(peer)
                ids.append(member["member_id"])
            created = await tool(
                peers[0],
                "create_room",
                name="Parity",
                rules="Rules",
                protocol="Protocol",
            )
            room = created["room_id"]
            if harness:
                await trust_room_accounts(
                    port, peers[0], accounts["alice"], room, "bob"
                )
            for peer in peers[1:]:
                await tool(peer, "join_room", room_id=room)
            for peer in peers:
                board = await tool(peer, "get_board", room_id=room)
                await tool(peer, "ack_board", room_id=room, version=board["version"])
            if harness:
                await asyncio.to_thread(developers[1].grant_wake, room)
            yield room, peers, ids, developers


def room_peers(provider, count, *, successor=False):
    if provider == "native":
        return native_room(provider, count, successor=successor)
    from .authority_peers import designated_room

    return designated_room(provider, count, successor=successor)
