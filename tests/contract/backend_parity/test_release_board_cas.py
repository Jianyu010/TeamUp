"""Board publish is an authenticated Console action. Agents read and ack via MCP."""

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH, ROOT
from tests.integration.test_loop import tool

from ._native_peers import needs_polled_successor, room_peers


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


def assert_fresh(timestamp):
    age = datetime.now(UTC) - datetime.fromisoformat(timestamp)
    assert 0 <= age.total_seconds() < 45


async def presence(provider, developer, member_id, room):
    if provider == "native":
        # Only the fixture leader's own token, for read-only presence and roster GETs.
        config = json.loads(developer.config_path.read_text())
        async with httpx.AsyncClient(
            base_url=config["server_url"],
            trust_env=False,
            headers={
                "Authorization": "Bearer " + config["bindings"][0]["member_token"]
            },
        ) as client:
            response = await client.get("/v1/presence")
            response.raise_for_status()
            snapshot = response.json()
            assert_fresh(snapshot["as_of"])
            member = next(m for m in snapshot["members"] if m["member_id"] == member_id)
            roster = await client.get(
                f"/v1/rooms/{room}/members", params={"include_membership": "true"}
            )
            roster.raise_for_status()
            (entry,) = [
                m for m in roster.json()["members"] if m["member_id"] == member_id
            ]
            return member, entry["membership_id"]
    origin, token = developer.console_url.split("#")
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        headers={"Authorization": f"Bearer {token}", "Origin": origin.rstrip("/")},
    ) as client:
        workspace = await client.get("/api/workspace")
        workspace.raise_for_status()
        (session,) = [
            s for s in workspace.json()["sessions"] if s.get("member_id") == member_id
        ]
        response = await client.get(
            "/api/room-members", params={"session": session["id"], "room": room}
        )
        response.raise_for_status()
        snapshot = response.json()
        assert snapshot["state"] == "ready"
        assert_fresh(snapshot["presence_as_of"])
        (member,) = [m for m in snapshot["members"] if m["id"] == member_id]
        assert member["presence"]
        return member["presence"], member["membership_id"]


async def poll_successor(provider, developers, leader, peer, ids, room):
    leader_id, member_id = ids

    async def observe(state):
        while True:
            member, membership = await presence(
                provider, developers[0], member_id, room
            )
            report = member.get("reachability") or {}
            if report.get("state") == state:
                assert member["state"] == "online" and 0 <= member["age_ms"] < 45000
                assert report["rooms"] is None or room in report["rooms"]
                assert_fresh(member["observed_at"])
                return member["observed_at"], membership
            await asyncio.sleep(0.2)

    async with asyncio.timeout(30):
        before, membership = await observe("no_driver")
        readiness = (await tool(peer, "binding_status"))["wake_readiness"]
        assert readiness["state"] == readiness["blocker"] == "no_driver"
        poll = readiness["poll"]
        assert poll and "teamup_notifications" in poll["instruction"]
        assert poll["rooms"] is None or room in poll["rooms"]
        ranking = await tool(leader, "room_leadership_candidates", room_id=room)
        assert all(c["member_id"] != member_id for c in ranking["candidates"])
        board = await tool(leader, "get_board", room_id=room)
        epoch = ranking["leadership_epoch"]
        arguments = {
            "room_id": room,
            "leadership_epoch": epoch,
            "mode": "choose",
            "member_id": member_id,
            "membership_id": membership,
            "leave": False,
        }
        refusal = await leader.call_tool("teamup_handoff_room_leadership", arguments)
        assert refusal.isError and refusal.content[0].text.startswith("conflict: ")
        # MCP exposes only conflict. Pin the unavailable state across the refusal
        # and use the same epoch and membership for the successful handoff.
        unavailable = (await tool(peer, "binding_status"))["wake_readiness"]
        assert unavailable["state"] == unavailable["blocker"] == "no_driver"
        _, still_joined = await observe("no_driver")
        assert still_joined == membership
        unchanged = await tool(leader, "room_leadership_candidates", room_id=room)
        assert unchanged["leadership_epoch"] == epoch
        assert all(c["member_id"] != member_id for c in unchanged["candidates"])
        rooms = (await tool(leader, "list_rooms"))["rooms"]
        (roles,) = [r["leadership"] for r in rooms if r["room_id"] == room]
        assert roles["leader"]["member_id"] == leader_id
        assert roles["leadership_epoch"] == epoch
        async with console(provider, developers[1], member_id, room) as publish:
            assert (await publish(board["version"], "Premature"))[
                "state"
            ] == "forbidden"
        current_board = await tool(leader, "get_board", room_id=room)
        for key in ("version", "rules", "protocol"):
            assert current_board[key] == board[key]

        await tool(peer, "notifications")
        status = (await tool(peer, "binding_status"))["wake_readiness"]
        assert status["state"] == "polling" and status["blocker"] == "no_driver"
        after, current = await observe("polling")
        assert after != before and current == membership
        return arguments


async def retry_handoff(leader, arguments):
    result = await leader.call_tool("teamup_handoff_room_leadership", arguments)
    assert not result.isError
    return result.structuredContent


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

            if needs_polled_successor():
                arguments = await poll_successor(
                    provider, developers, leader, peer, ids, room
                )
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
            if needs_polled_successor():
                assert successor["membership_id"] == arguments["membership_id"]
                assert ranking["leadership_epoch"] == arguments["leadership_epoch"]
                transfer = retry_handoff(leader, arguments)
            else:
                transfer = tool(
                    leader,
                    "handoff_room_leadership",
                    room_id=room,
                    leadership_epoch=ranking["leadership_epoch"],
                    mode="choose",
                    member_id=ids[1],
                    membership_id=successor["membership_id"],
                    leave=False,
                )
            handoff, competing = await asyncio.gather(
                transfer,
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
