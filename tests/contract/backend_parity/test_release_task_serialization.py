"""Concurrent task writes through real MCP peers on a shared authority."""

import asyncio

import pytest

from tests.integration.test_loop import tool

from ._native_peers import room_peers


async def create_tasks(peers, room):
    # Each caller owns its retry keys. Race duplicate requests alongside
    # distinct keys, using independent stdio peers.
    async def create(i):
        return await tool(
            peers[i % len(peers)],
            "create_task",
            room_id=room,
            client_task_id=f"task-{i}",
            title=f"Task {i}",
        )

    count = 6
    results = await asyncio.gather(*(create(i) for i in range(count) for _ in range(2)))
    assert results[::2] == results[1::2]
    assert sorted(t["task_number"] for t in results[::2]) == list(range(1, count + 1))
    assert len({t["task_id"] for t in results}) == count
    page = await tool(peers[0], "list_tasks", room_id=room)
    assert [t["task_number"] for t in page["tasks"]] == list(range(1, count + 1))
    return results[0]


async def exercise(provider, negative):
    async with room_peers(provider, 3) as (room, peers, ids, _):
        leader, peer, third = peers
        created = await create_tasks(peers, room)
        target = {"room_id": room, "task_id": created["task_id"]}
        if negative:
            await tool(
                leader,
                "create_task",
                error="conflict",
                room_id=room,
                client_task_id="task-0",
                title="Different intent",
            )
            assert await tool(peer, "get_task", **target) == created
            finished = await tool(leader, "finish_task", **target)
            await tool(third, "join_task", error="conflict", **target)
            assert await tool(peer, "get_task", **target) == finished
            history = await tool(leader, "task_history", **target)
            assert [e["kind"] for e in history["events"]] == ["created", "finished"]
            return

        first, second = await asyncio.gather(
            tool(leader, "join_task", **target), tool(peer, "join_task", **target)
        )
        assert first["started_at"] == second["started_at"] is not None
        joined = await tool(third, "get_task", **target)
        assert set(joined["participant_member_ids"]) == set(ids[:2])

        # Either ordering is legal, but a successful join must precede finish.
        result, finished = await asyncio.gather(
            third.call_tool("teamup_join_task", target),
            tool(peer, "finish_task", **target),
        )
        expected = ["created", "joined", "joined"]
        if result.isError:
            assert result.content[0].text.startswith("conflict:")
            assert set(finished["participant_member_ids"]) == set(ids[:2])
        else:
            expected.append("joined")
            assert set(finished["participant_member_ids"]) == set(ids)
        assert finished["status"] == "finished"
        assert await tool(leader, "finish_task", **target) == finished
        history = await tool(leader, "task_history", **target)
        assert [e["kind"] for e in history["events"]] == [*expected, "finished"]


@pytest.mark.parametrize("case", ["task_serialization"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    asyncio.run(exercise(provider, negative=False))


@pytest.mark.parametrize("case", ["task_serialization"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    asyncio.run(exercise(provider, negative=True))
