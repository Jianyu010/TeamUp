"""Temporary local authority and independent stdio MCP peers for release tests."""

import asyncio
import sys
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.integration.test_loop import (
    Developer,
    available_port,
    process,
    provision_private_root,
    seed_accounts,
    tcp_is_ready,
    tool,
    trust_room_accounts,
    wait_for_start,
)

from .private_release_helpers import Harness


@contextmanager
def _preserve_failure(resource):
    """Keep the body error first if releasing a fixture also fails."""
    original = None
    try:
        with resource as value:
            try:
                yield value
            except BaseException as error:
                original = error
                raise
    except BaseException as cleanup:
        if original is None or cleanup is original:
            raise
        raise BaseExceptionGroup("fixture and teardown failed", [original, cleanup]) from None


@asynccontextmanager
async def _successor_environment(harness):
    """Expose the successor session to the fixture agents.

    Windows cannot open the Unix messaging socket, so the Client polls instead.
    Tests inject startup failures through this seam on both platforms.
    """
    if needs_polled_successor():
        yield {"CLAUDE_CODE_SESSION_ID": harness.session_id}
        return
    async with harness.listening() as env:
        yield env


@asynccontextmanager
async def native_room(provider, count, *, successor=False):
    assert provider == "native"
    temporary = TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp")
    with (_preserve_failure(temporary) if sys.platform == "win32" else temporary) as directory:
        root = Path(directory)
        port = available_port()
        users = ("alice", "bob", "carol", "dan")[:count]
        developers = [Developer(root, user, port) for user in users]
        harness = Harness(developers[1]) if successor else None
        storage = (
            provision_private_root(root / "data")
            if sys.platform == "win32"
            else root
        )
        db = storage / "server.db"
        accounts = seed_accounts(db, *developers)
        async with AsyncExitStack() as stack:
            service = process(
                "teamup_server.main",
                "server/src",
                ["--db", db, "--port", port],
                root / "server.log",
            )
            server = stack.enter_context(service)
            wait_for_start(lambda: tcp_is_ready(port), server)
            if harness:
                env = await stack.enter_async_context(_successor_environment(harness))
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


def needs_polled_successor():
    return sys.platform == "win32" and not hasattr(asyncio, "open_unix_connection")
