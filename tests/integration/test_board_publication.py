"""An agent publishes the Board through its Client (mcp-client-v1.md#board-publication-590)."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client import _upstream
from teamup_client._config import Binding
from teamup_client._notices import open_store
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator

from tests.scenarios._focused_rooms import (
    FocusedApi,
    FocusedServer,
    RoomClock,
    room_path,
)
from tests.scenarios._leadership import Crew
from tests.scenarios._stack import Workspace

EDIT = {"rules": "New rules", "protocol": "New protocol"}


def run(scenario):
    async def main():
        ws, clock, keys = Workspace(), RoomClock(), Crew.accounts("lead", "peer")
        try:
            async with FocusedServer(ws, keys, clock, accounts=True) as server:
                crew = Crew(FocusedApi(server.client), server, clock, keys)
                leader = await crew.enroll("Leader", "lead")
                peer = await crew.enroll("Peer", "peer")
                await crew.beat(leader, peer)
                room = await crew.open_room(leader, "Board", [peer])
                await scenario(ws, crew, room, leader, peer)
        finally:
            ws.close()

    asyncio.run(asyncio.wait_for(main(), 60))


@asynccontextmanager
async def client(ws, crew, member, intercept=None):
    """Yield ``publish(version, error=None)`` for a real Client bound to ``member``.

    ``intercept(send, method, path)`` can act around each room-command request.
    """
    socket_path = ws.path(f"{member.member_id[:8]}.sock")
    config = SimpleNamespace(
        server_url=str(crew.server.client.base_url), server_socket=None, managed_ssh=None,
        tls=True, account_token=crew.keys[crew.account_of[member.member_id]],
        enrollment_key=None, installs=(),
        bindings=(
            Binding("key", member.token, "focused-scenarios", crew.names[member.member_id]),
        ),
    )
    async with _upstream.connect(config) as upstream:
        async def request(method, path, token, **options):
            async def send():
                return await upstream.request(method, path, token, **options)

            return await (intercept(send, method, path) if intercept else send())

        with open_store(socket_path) as notices, open_room_store(socket_path) as store:
            coordinator = build_coordinator(config, upstream, notices, None, None, {})
            coordinator.set_room_commands(
                RoomCommands(store, request, coordinator.binding_current)
            )

            async def publish(room, version, error=None):
                call = coordinator.execute("key", "publish_board", {
                    "room_id": room["room_id"], "expected_version": version, **EDIT,
                })
                if error is None:
                    return await call
                with pytest.raises(ClientError) as refused:
                    await call
                assert refused.value.code == error

            yield publish


async def version(crew, room, member):
    board = await crew.api.call("GET", f"{room_path(room)}/board/view", member.token)
    assert (board["rules"] == EDIT["rules"]) == (board["version"] > 1)
    return board["version"]


def test_leader_publishes_once_per_version_and_members_are_told():
    async def scenario(ws, crew, room, leader, peer):
        async with client(ws, crew, leader) as publish:
            assert await publish(room, 1) == {
                "room_id": room["room_id"], "version": 2, **EDIT, "can_edit": True
            }
            for stale in (1, 3):
                await publish(room, stale, error="conflict")
        assert await version(crew, room, peer) == 2
        await crew.api.reject(
            "GET", f"{room_path(room)}/messages", peer.token, {409: {"board_ack_required"}}
        )
        [line] = await crew.system_lines(peer, room, "board_published")
        assert "Board version 2 published by Leader. Read and acknowledge it." in line["text"]

    run(scenario)


def test_only_the_acting_leader_can_publish():
    async def scenario(ws, crew, room, leader, peer):
        async with client(ws, crew, peer) as publish:
            await publish(room, 1, error="forbidden")  # An ordinary member.
            await crew.appoint(leader, room, peer)
            await publish(room, 1, error="forbidden")  # A deputy with the leader available.
            assert await version(crew, room, leader) == 1
            await crew.tick(peer)  # The leader's heartbeat goes stale.
            assert (await publish(room, 1))["version"] == 2
            await crew.beat(leader)
            await publish(room, 2, error="forbidden")
        assert await version(crew, room, leader) == 2

    run(scenario)


def test_a_leadership_change_before_the_write_changes_nothing():
    async def scenario(ws, crew, room, leader, peer):
        async def hand_off_first(send, method, path):
            if path == "/room-commands":  # Already captured under the old epoch.
                await crew.api.call(
                    "POST", f"{room_path(room)}/leadership/handoff", leader.token,
                    json={"leadership_epoch": 1, "mode": "choose", "member_id": peer.member_id,
                          "membership_id": await crew.membership(peer, room)},
                )
            return await send()

        async with client(ws, crew, leader, hand_off_first) as publish:
            await publish(room, 1, error="forbidden")
        assert await version(crew, room, peer) == 1

    run(scenario)


def test_a_lost_reply_then_a_retry_leaves_one_new_version():
    async def scenario(ws, crew, room, leader, peer):
        replies = []

        async def lose_first_reply(send, method, path):
            result = await send()
            if path == "/room-commands":
                replies.append(result)
                if len(replies) == 1:
                    raise ClientError("outcome_unknown", "reply lost")
            return result

        async with client(ws, crew, leader, lose_first_reply) as publish:
            await publish(room, 1, error="command_outcome_unknown")
            assert await version(crew, room, peer) == 2  # It committed.
            assert (await publish(room, 1))["version"] == 2
        assert replies[0] == replies[1]  # The original receipt.
        assert await version(crew, room, peer) == 2

    run(scenario)


def test_a_server_without_the_durable_command_is_not_written_to():
    async def scenario(ws, crew, room, leader, peer):
        async def hide_command(send, method, path):
            result = await send()
            if path == "/sync/capabilities":
                result["commands"].remove("publish_board")
            return result

        async with client(ws, crew, leader, hide_command) as publish:
            await publish(room, 1, error="unsupported_capability")
        assert await version(crew, room, peer) == 1

    run(scenario)
