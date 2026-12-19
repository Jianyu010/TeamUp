"""Board publish is an authenticated Console action. Agents read and ack via MCP."""

import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager

import httpx
import pytest

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH, ROOT
from tests.integration.test_loop import tool

from ._native_peers import room_peers


async def native_endpoint(developer):
    # Request a private endpoint using the owner CLI of the already running Client.
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "teamup_client.main",
            "console-endpoint",
            "--config",
            str(developer.config_path),
        ],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        cwd=ROOT,
    )
    return result.stdout.splitlines()[0]


@asynccontextmanager
async def console(provider, developer, member_id, room):
    endpoint = (
        await native_endpoint(developer)
        if provider == "native"
        else developer.console_url
    )
    origin, token = endpoint.split("#")
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        timeout=20,
        headers={"Authorization": f"Bearer {token}", "Origin": origin.rstrip("/")},
    ) as client:
        workspace = await client.get("/api/workspace")
        (session,) = [
            s for s in workspace.json()["sessions"] if s.get("member_id") == member_id
        ]

        async def publish(version, rules):
            response = await client.post(
                "/api/room-board",
                params={"session": session["id"], "room": room},
                json={"version": version, "rules": rules, "protocol": "Protocol"},
            )
            return response.json()

        yield publish


async def exercise(provider, negative):
    async with room_peers(provider, 2, successor=negative) as (
        room,
        peers,
        ids,
        developers,
    ):
        leader, peer = peers
        async with console(provider, developers[0], ids[0], room) as publish:
            if not negative:
                replies = await asyncio.gather(publish(1, "Alpha"), publish(1, "Beta"))
                assert sorted(r["state"] for r in replies) == ["conflict", "ready"]
                winner = next(r["board"] for r in replies if r["state"] == "ready")
                current = await tool(peer, "get_board", room_id=room)
                assert current["version"] == winner["version"] == 2
                assert current["rules"] == winner["rules"]
                await tool(peer, "ack_board", error="conflict", room_id=room, version=1)
                await tool(peer, "ack_board", room_id=room, version=2)
                return

            async with asyncio.timeout(20):
                while True:
                    ranking = await tool(
                        leader, "room_leadership_candidates", room_id=room
                    )
                    successor = next(
                        (c for c in ranking["candidates"] if c["member_id"] == ids[1]),
                        None,
                    )
                    if successor:
                        break
                    await asyncio.sleep(0.1)
            handoff, competing = await asyncio.gather(
                tool(
                    leader,
                    "handoff_room_leadership",
                    room_id=room,
                    leadership_epoch=ranking["leadership_epoch"],
                    mode="choose",
                    member_id=ids[1],
                    membership_id=successor["membership_id"],
                    leave=False,
                ),
                publish(1, "Before handoff"),
            )
            assert handoff["leader_member_id"] == ids[1]
            # If the old leader wrote first it won version 2. Otherwise its
            # request must have failed authorization despite an unchanged version.
            assert competing["state"] in {"ready", "forbidden"}
            version = 2 if competing["state"] == "ready" else 1
            board = await tool(peer, "get_board", room_id=room)
            assert board["version"] == version
            assert board["rules"] == ("Before handoff" if version == 2 else "Rules")
            assert (await publish(version, "Stale leader"))["state"] == "forbidden"
            async with console(
                provider, developers[1], ids[1], room
            ) as successor_publish:
                assert (await successor_publish(version, "Successor"))[
                    "state"
                ] == "ready"
            current = await tool(leader, "get_board", room_id=room)
            assert current["version"] == version + 1 and current["rules"] == "Successor"


@pytest.mark.parametrize("case", ["board_cas"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    asyncio.run(exercise(provider, negative=False))


@pytest.mark.parametrize("case", ["board_cas"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Leadership handoff fixture requires asyncio.start_unix_server (AF_UNIX)",
)
def test_negative(provider, case):
    asyncio.run(exercise(provider, negative=True))
