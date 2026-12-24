"""A trusted leader closes a stale task through real MCP peers (room-tasks.md#task-outcomes)."""

import asyncio

from tests.contract.backend_parity._native_peers import native_room
from tests.integration.test_loop import tool


async def exercise():
    async with native_room("native", 3) as (room, peers, ids, _):
        leader, worker, bystander = peers

        async def post(peer, key, **fields):
            made = await tool(
                peer, "create_task", room_id=room, client_task_id=key, title=f"Task {key}", **fields
            )
            return made, {"room_id": room, "task_id": made["task_id"]}

        task, target = await post(worker, "paused")
        await tool(worker, "join_task", **target)
        version = (await tool(leader, "get_task", **target))["version"]
        close = {"outcome": "stale", "outcome_reason": "Paused until the audit ends"}

        # A member without authority cannot close it; the leader cannot complete it.
        await tool(bystander, "finish_task", error="not_found", **target, **close, expected_version=version)
        await tool(leader, "finish_task", error="not_found", **target)
        await tool(leader, "finish_task", error="not_found", **target, outcome="completed")
        # The leader decided on an older state: the close is refused, the task stays open.
        await tool(leader, "finish_task", error="conflict", **target, **close, expected_version=task["version"])
        assert (await tool(worker, "get_task", **target))["status"] == "open"

        closed = await tool(leader, "finish_task", **target, **close, expected_version=version)
        assert (closed["status"], closed["outcome"], closed["outcome_reason"]) == (
            "finished", "stale", "Paused until the audit ends",
        )
        assert closed["finished_by_member_id"] == ids[0]
        # The same request again changes nothing, and the worker sees how its task ended.
        assert await tool(leader, "finish_task", **target, **close, expected_version=version) == closed
        assert await tool(worker, "get_task", **target) == closed
        await tool(
            worker, "report_progress", error="conflict", **target,
            client_progress_id="late", note="Still working",
        )
        events = (await tool(worker, "task_history", **target))["events"]
        assert [(e["kind"], e["actor_member_id"], e["outcome"]) for e in events] == [
            ("created", ids[1], None), ("joined", ids[1], None), ("finished", ids[0], "stale"),
        ]

        # Leadership gives no access to a task addressed to someone else.
        private, hidden = await post(worker, "private", addressed_member_ids=[ids[2]])
        await tool(leader, "get_task", error="not_found", **hidden)
        await tool(
            leader, "finish_task", error="not_found", **hidden, **close,
            expected_version=private["version"],
        )
        listed = await tool(leader, "list_tasks", room_id=room, status="open")
        assert private["task_id"] not in [entry["task_id"] for entry in listed["tasks"]]
        assert await tool(bystander, "get_task", **hidden) == private

        # Progress and the leader's close arrive together: exactly one of them wins.
        for attempt in range(4):
            _, racing = await post(worker, f"race-{attempt}")
            read = (await tool(worker, "join_task", **racing))["version"]
            progressed, closing = await asyncio.gather(
                worker.call_tool(
                    "teamup_report_progress",
                    {**racing, "client_progress_id": f"race-{attempt}", "note": "Still working"},
                ),
                leader.call_tool("teamup_finish_task", {**racing, **close, "expected_version": read}),
            )
            assert progressed.isError != closing.isError, (progressed, closing)
            loser = progressed if progressed.isError else closing
            assert loser.content[0].text.startswith("conflict:")
            final = await tool(worker, "get_task", **racing)
            assert (final["status"], final["outcome"], final["finished_by_member_id"]) == (
                ("open", None, None) if closing.isError else ("finished", "stale", ids[0])
            )


def test_a_trusted_leader_closes_a_stale_task_through_mcp():
    asyncio.run(exercise())
