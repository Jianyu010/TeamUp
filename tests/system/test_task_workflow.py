"""Exercise tasks across the published Gateway, local Client and MCP boundaries."""

import asyncio

from _stack import allow, deploy, tool


async def acknowledge(agent, room):
    board = await tool(agent, "get_board", room_id=room)
    await tool(agent, "ack_board", room_id=room, version=board["version"])


async def walk(alice, bob, carol):
    async with alice.agent() as a, bob.agent() as b, carol.agent() as c:
        author = await tool(
            a,
            "register",
            name="Backend",
            description="Owns backend API behavior and service handoffs.",
        )
        reviewer = await tool(
            b,
            "register",
            name="Reviewer",
            description="Reviews the implementation and reports findings.",
        )
        await tool(
            c,
            "register",
            name="Observer",
            description="Observes task state without taking ownership.",
        )
        room = (await tool(a, "create_room", name="Room tasks"))["room_id"]
        await acknowledge(a, room)
        await tool(b, "join_room", room_id=room)
        await tool(c, "join_room", room_id=room)

        task = await tool(
            a,
            "create_task",
            room_id=room,
            client_task_id="task-1",
            title="Check API mapping",
            addressed_member_ids=[reviewer["member_id"]],
        )
        ids = {"room_id": room, "task_id": task["task_id"]}
        assert task["creator_member_id"] == author["member_id"]
        assert task["status"] == "open"
        await tool(c, "get_task", error="not_found", **ids)
        await tool(b, "join_task", error="board_ack_required", **ids)
        await acknowledge(b, room)
        await acknowledge(c, room)
        assert (await tool(c, "list_tasks", room_id=room))["tasks"] == []

        taken = await tool(b, "join_task", **ids)
        assert taken["participant_member_ids"] == [reviewer["member_id"]]
        assert taken["started_at"] and taken["last_progress_at"] is None
        assert await tool(b, "join_task", **ids) == taken

        progress = {"client_progress_id": "progress-1", "note": "Fixture passes"}
        updated = await tool(b, "report_progress", **ids, **progress)
        assert updated["last_progress_at"] and updated["status"] == "open"
        assert await tool(b, "report_progress", **ids, **progress) == updated
        finished = await tool(a, "finish_task", **ids)
        assert finished["status"] == "finished" and finished["finished_at"]
        assert (await tool(b, "list_tasks", room_id=room, status="open"))["tasks"] == []
        events = (await tool(b, "task_history", **ids))["events"]
        assert [event["kind"] for event in events] == [
            "created",
            "joined",
            "progress",
            "finished",
        ]
        # The finish every earlier caller sends records no outcome.
        assert (finished["outcome"], finished["outcome_reason"]) == (None, None)
        assert finished["finished_by_member_id"] == author["member_id"]
        assert (events[-1]["outcome"], events[-1]["outcome_reason"]) == (None, None)
        await outcomes(a, b, c, room, author, reviewer)


async def outcomes(a, b, c, room, author, reviewer):
    """Outcomes, the leader's close and the quiet filter through Client and MCP."""

    async def post(key):
        made = await tool(b, "create_task", room_id=room, client_task_id=key, title=f"Task {key}")
        return made, {"room_id": room, "task_id": made["task_id"]}

    paused, paused_ids = await post("paused")
    assert paused["last_activity_at"] == paused["created_at"]
    # Nothing has been quiet for a day yet; the Server confirms it applied the filter.
    quiet = await tool(a, "list_tasks", room_id=room, status="open", inactive_for=86400)
    assert (quiet["tasks"], quiet["inactive_for"]) == ([], 86400)
    await tool(a, "list_tasks", error="invalid_request", room_id=room, inactive_for=60)

    close = {"outcome": "stale", "outcome_reason": "Owner moved to another project"}
    # This deployment enrolls with keys and no human accounts, so the room's leader
    # holds no privileged authority: nobody but the creator may close Bob's task.
    for outsider in (a, c):
        await tool(outsider, "finish_task", error="not_found", **paused_ids)
        await tool(outsider, "finish_task", error="not_found", **paused_ids, **close, expected_version=1)
    # Closing without completing needs a reason and the version that was read.
    await tool(b, "finish_task", error="invalid_request", **paused_ids, **close)
    await tool(b, "finish_task", error="conflict", **paused_ids, **close, expected_version=2)
    closed = await tool(b, "finish_task", **paused_ids, **close, expected_version=1)
    assert (closed["status"], closed["outcome"], closed["outcome_reason"]) == (
        "finished", "stale", "Owner moved to another project",
    )
    assert closed["finished_by_member_id"] == reviewer["member_id"]
    assert await tool(b, "finish_task", **paused_ids, **close, expected_version=1) == closed
    await tool(
        b, "finish_task", error="conflict", **paused_ids,
        outcome="superseded", outcome_reason="Replaced", expected_version=1,
    )
    # Every reader sees how the task ended, and a plain finish changes nothing.
    assert await tool(c, "get_task", **paused_ids) == closed
    assert await tool(b, "finish_task", **paused_ids) == closed
    history = (await tool(b, "task_history", **paused_ids))["events"]
    assert [(e["kind"], e["outcome"], e["outcome_reason"]) for e in history] == [
        ("created", None, None), ("finished", "stale", "Owner moved to another project"),
    ]
    finished = await tool(b, "list_tasks", room_id=room, status="finished")
    assert [task["outcome"] for task in finished["tasks"]] == [None, "stale"]

    _, done_ids = await post("done")
    completed = await tool(b, "finish_task", **done_ids, outcome="completed")
    assert (completed["outcome"], completed["finished_by_member_id"]) == (
        "completed", reviewer["member_id"],
    )

    # A participant's progress and the creator's close arrive together: one wins.
    for attempt in range(4):
        _, race_ids = await post(f"race-{attempt}")
        version = (await tool(c, "join_task", **race_ids))["version"]
        progressed, closing = await asyncio.gather(
            c.call_tool(
                "teamup_report_progress",
                {**race_ids, "client_progress_id": f"race-{attempt}", "note": "Still working"},
            ),
            b.call_tool("teamup_finish_task", {**race_ids, **close, "expected_version": version}),
        )
        final = await tool(b, "get_task", **race_ids)
        assert progressed.isError != closing.isError, (progressed, closing)
        loser = progressed if progressed.isError else closing
        assert loser.content[0].text.startswith("conflict:")
        assert (final["status"], final["outcome"]) == (
            ("open", None) if closing.isError else ("finished", "stale")
        )
    await quiet_pages(b, c, room, post)


async def quiet_pages(b, c, room, post):
    """Page quiet open tasks with the ascending ``after`` cursor past active ones."""
    for task in (await tool(b, "list_tasks", room_id=room, status="open"))["tasks"]:
        await tool(b, "finish_task", room_id=room, task_id=task["task_id"])
    made = [await post(f"page-{number}") for number in range(4)]
    quiet = [made[0][0]["task_number"], made[2][0]["task_number"]]
    active = (made[1], made[3])
    for _, ids in active:
        await tool(c, "join_task", **ids)
    seconds = 6
    await asyncio.sleep(seconds + 0.5)

    async def page(round_number, **cursor):
        # The second and fourth task stay active: both report progress together, and the
        # read is the next call, so it has the whole threshold to arrive.
        await asyncio.gather(*(
            tool(
                c, "report_progress", **ids, note="Still working",
                client_progress_id=f"page-{round_number}-{task['task_number']}",
            )
            for task, ids in active
        ))
        return await tool(
            b, "list_tasks", room_id=room, status="open", inactive_for=seconds, limit=1, **cursor
        )

    first = await page(1)
    assert [task["task_number"] for task in first["tasks"]] == quiet[:1]
    assert (first["next_after"], first["total_count"], first["inactive_for"]) == (
        quiet[0], 2, seconds,
    )
    second = await page(2, after=first["next_after"])
    assert [task["task_number"] for task in second["tasks"]] == quiet[1:]
    assert (second["next_after"], second["inactive_for"]) == (None, seconds)
    everything = await tool(b, "list_tasks", room_id=room, status="open")
    assert len(everything["tasks"]) == 4



def test_room_task_lifecycle_over_stdio(ws):
    _, developers = deploy(ws, names=("alice", "bob", "carol"))
    asyncio.run(asyncio.wait_for(walk(*developers), allow(30)))
