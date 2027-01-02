"""NS-57: nothing starts when it mustn't (#948, #966)."""

import asyncio
import re
from contextlib import AsyncExitStack, contextmanager

import pytest

from tests.scenarios._stack import allow, tool, wait_for
from tests.scenarios._workers import (
    RECEIVER_INSTALL,
    RECEIVER_SESSION,
    add_lead,
    publish_offer,
    rtool,
    serve,
    short_expiry,
    stop,
    turns,
    worker_world,
)


@contextmanager
def case(name):
    """Name the refusal case in any failure, so one red step says which."""
    try:
        yield
    except AssertionError as error:
        raise AssertionError(f"NS-57 {name}: {error}") from None


@pytest.mark.scenario(
    "NS-57",
    "Nothing starts when it mustn't: no policy, another account, a stale offer, a new leader, expired approvals",
)
def test_worker_refusals(ws):
    async def run():
        async with worker_world(ws, quota=2, follow_ups=2, choices=["dsh"]) as world:
            home = world.kinds["dsh"]["home"]
            (offer1,) = await world.wait_offers()
            assert offer1["remaining"] == 2
            assert turns(home) == []

            # ---- no policy: a live offer is availability, never permission -----
            with case("no policy"):
                stop(world.receiver)
                listed = await world.offers()
                assert listed and listed[0]["offer_id"] == offer1["offer_id"], listed
                serve(ws, world.receiver)  # headless, without --worker-policy
                task = await world.launch(
                    offer1["offer_id"], title="No policy task", key="no-policy"
                )
                await asyncio.sleep(2.5)
                assert turns(home) == [], (
                    "a Client without a worker policy started a worker"
                )
                row = await tool(
                    world.lead_agent,
                    "get_task",
                    room_id=world.room,
                    task_id=task["task_id"],
                )
                assert row["participant_member_ids"] == []
                listed = await world.offers()
                assert listed and listed[0]["remaining"] == 2, listed
                stop(world.receiver)
                serve(ws, world.receiver, world.policy, ready=True)
                await world.wait_offers(
                    predicate=lambda rows: bool(rows) and rows[0]["remaining"] == 2
                )
                assert turns(home) == [], (
                    "the task created before the policy was loaded started after a restart"
                )

            # ---- withdrawn offer -------------------------------------------------
            with case("withdrawn"):
                result = await world.offer("stop")
                assert result["state"] == "private", result
                await world.wait_offers(predicate=lambda rows: not rows)
                await world.launch(
                    offer1["offer_id"], title="Withdrawn offer", error="conflict"
                )
                await asyncio.sleep(2.5)
                assert turns(home) == [], "a withdrawn offer started a worker"
                shared = await world.offer("dsh")
                assert shared["state"] == "shared", shared
                (offer2,) = await world.wait_offers()
                assert offer2["offer_id"] != offer1["offer_id"]
                assert offer2["remaining"] == 2

            # ---- a creator from another account ----------------------------------
            with case("other account"):
                bob = world.server.account_key("bob")
                api, visitor = await world.enroll(bob, "Visitor", session="visitor")
                task = api.call(
                    "POST",
                    f"/v1/rooms/{world.room}/tasks",
                    visitor.token,
                    json={
                        "title": f"[auto:dsh@{offer2['offer_id']}] From another account",
                        "client_task_id": "foreign-1",
                        "description": "test task marker",
                    },
                )
                await asyncio.sleep(2.5)
                assert turns(home) == [], (
                    "a task created by another account started a worker"
                )
                row = await tool(
                    world.lead_agent,
                    "get_task",
                    room_id=world.room,
                    task_id=task["task_id"],
                )
                assert row["participant_member_ids"] == []
                (current,) = await world.offers()
                assert current["remaining"] == 2

            # ---- an offer that has run out ---------------------------------------
            with case("offer run out"):
                api, spare = await world.enroll(
                    world.token, "Spare Receiver", session="spare"
                )
                short = publish_offer(world, api, spare, lease_seconds=2, remaining=1)
                await world.wait_offers(
                    predicate=lambda rows: any(
                        row["offer_id"] == short for row in rows
                    ),
                    timeout=10,
                )
                await world.wait_offers(
                    predicate=lambda rows: all(
                        row["offer_id"] != short for row in rows
                    ),
                    timeout=10,
                )
                await world.launch(short, title="Expired offer", error="conflict")
                await asyncio.sleep(1.0)
                assert turns(home) == [], "an expired offer started a worker"
                (current,) = await world.offers()
                assert current["offer_id"] == offer2["offer_id"]
                assert current["remaining"] == 2

            # ---- expired approvals: an unreviewed request, and an expired grant --
            with case("expired approval"):
                ask_policy = ws.root / "grant-ask.json"
                world.authorize(
                    ask_policy,
                    "--ask",
                    "--receiver",
                    RECEIVER_INSTALL,
                    RECEIVER_SESSION,
                    quota=2,
                    follow_ups=1,
                )
                await world.restart_receiver(ask_policy)
                before = len(turns(home))
                unreviewed = await tool(
                    world.lead_agent,
                    "request_worker",
                    room_id=world.room,
                    receiver_member_id=world.receiver_member["member_id"],
                    harness="dsh",
                    client_task_id="ask-unreviewed",
                    title="Check one",
                    description="test task marker",
                )
                # A restart clears the unreviewed request.
                await world.restart_receiver(ask_policy)
                await asyncio.sleep(1.0)
                await rtool(
                    world.receiver_agent,
                    "review_worker_request",
                    room_id=world.room,
                    task_id=unreviewed["task_id"],
                    error="no longer eligible",
                )
                assert len(turns(home)) == before, (
                    "an unreviewed request started a worker"
                )
                row = await tool(
                    world.lead_agent,
                    "get_task",
                    room_id=world.room,
                    task_id=unreviewed["task_id"],
                )
                assert row["participant_member_ids"] == []

                # An approved request launches, and the form shows the budget intact.
                approved = await tool(
                    world.lead_agent,
                    "request_worker",
                    room_id=world.room,
                    receiver_member_id=world.receiver_member["member_id"],
                    harness="dsh",
                    client_task_id="ask-approved",
                    title="Check two",
                    description="test task marker",
                )
                world.choices.append("once")
                reviewed = await rtool(
                    world.receiver_agent,
                    "review_worker_request",
                    room_id=world.room,
                    task_id=approved["task_id"],
                )
                assert reviewed["state"] == "reserved", reviewed
                remaining = re.search(
                    r"Launches left / 剩余启动次数\s+(\d+)", world.forms[-1].message
                )
                assert remaining and remaining.group(1) == "2", world.forms[-1].message
                reply = await world.reply(approved["task_id"], "FIRST")
                assert reply["client_message_id"] == f"worker-{approved['task_id']}"
                assert len(turns(home)) == before + 2

                # An expired grant refuses a request that could still launch.
                short = ws.root / "grant-short.json"
                world.authorize(
                    short,
                    "--ask",
                    "--receiver",
                    RECEIVER_INSTALL,
                    RECEIVER_SESSION,
                    quota=2,
                    follow_ups=1,
                )
                short_expiry(short, 6)
                await world.restart_receiver(short)
                wait_for(
                    lambda: (
                        '"worker_supervisor": "revoked"'
                        in world.receiver.log.read_text(errors="replace")
                    ),
                    world.receiver.proc,
                    20,
                    "expired grant revoked",
                )
                before_expired = len(turns(home))
                expired = await tool(
                    world.lead_agent,
                    "request_worker",
                    room_id=world.room,
                    receiver_member_id=world.receiver_member["member_id"],
                    harness="dsh",
                    client_task_id="ask-expired",
                    title="Check three",
                    description="test task marker",
                )
                await rtool(
                    world.receiver_agent,
                    "review_worker_request",
                    room_id=world.room,
                    task_id=expired["task_id"],
                    error="unauthorized",
                )
                await asyncio.sleep(1.0)
                assert len(turns(home)) == before_expired, (
                    "an expired grant started a worker"
                )
                row = await tool(
                    world.lead_agent,
                    "get_task",
                    room_id=world.room,
                    task_id=expired["task_id"],
                )
                assert row["participant_member_ids"] == []

            # ---- a change of leader, one allowed launch, and the used-up offer ---
            with case("leader change"):
                # Back to the original on-join grant: sharing is a different
                # subject from the --ask approval exercised above.
                await world.restart_receiver(world.policy)
                await world.wait_offers(
                    predicate=lambda rows: (
                        bool(rows) and rows[0]["offer_id"] == offer2["offer_id"]
                    )
                )
                baseline = len(turns(home))
                stack = AsyncExitStack()
                try:
                    _, second_agent, second_member = await add_lead(
                        world, stack, "Second Lead"
                    )
                    rooms = await tool(world.lead_agent, "list_rooms")
                    role = next(
                        row for row in rooms["rooms"] if row["room_id"] == world.room
                    )["leadership"]
                    roster = (
                        await tool(
                            world.lead_agent,
                            "list_room_members",
                            room_id=world.room,
                        )
                    )["members"]
                    candidate = next(
                        row
                        for row in roster
                        if row["member_id"] == second_member["member_id"]
                    )
                    await tool(
                        world.lead_agent,
                        "handoff_room_leadership",
                        room_id=world.room,
                        leadership_epoch=role["leadership_epoch"],
                        mode="choose",
                        member_id=second_member["member_id"],
                        membership_id=candidate["membership_id"],
                    )
                    await tool(
                        world.lead_agent,
                        "list_worker_offers",
                        room_id=world.room,
                        error="forbidden",
                    )
                    assert await world.offers_as(second_agent) == []
                    stale = await tool(
                        world.lead_agent,
                        "create_task",
                        room_id=world.room,
                        client_task_id="stale-offer",
                        title=f"[auto:dsh@{offer2['offer_id']}] Stale offer",
                        description="test task marker",
                    )
                    await asyncio.sleep(2.5)
                    assert len(turns(home)) == baseline, (
                        "a stale offer started a worker after the leader changed"
                    )
                    row = await tool(
                        world.lead_agent,
                        "get_task",
                        room_id=world.room,
                        task_id=stale["task_id"],
                    )
                    assert row["participant_member_ids"] == []

                    shared = await world.offer("dsh")
                    assert shared["state"] == "shared", shared
                    (offer3,) = await world.wait_offers_as(second_agent)
                    assert offer3["offer_id"] != offer2["offer_id"]
                    assert offer3["remaining"] == 2

                    task = await tool(
                        second_agent,
                        "launch_worker",
                        room_id=world.room,
                        offer_id=offer3["offer_id"],
                        client_task_id="second-lead-job",
                        title="Review by the second lead",
                        description="test task marker",
                    )
                    reply = await world.reply(task["task_id"], "FIRST")
                    assert reply["client_message_id"] == f"worker-{task['task_id']}"
                    assert reply["mention_member_id"] == second_member["member_id"]
                    await world.wait_offers_as(
                        second_agent,
                        predicate=lambda rows: (
                            len(rows) == 1 and rows[0]["remaining"] == 1
                        ),
                    )
                    task2 = await tool(
                        second_agent,
                        "launch_worker",
                        room_id=world.room,
                        offer_id=offer3["offer_id"],
                        client_task_id="second-lead-job-two",
                        title="Second launch by the second lead",
                        description="test task marker",
                    )
                    reply2 = await world.reply(task2["task_id"], "FIRST")
                    assert reply2["mention_member_id"] == second_member["member_id"]
                    await world.wait_offers_as(
                        second_agent, predicate=lambda rows: not rows
                    )
                    await tool(
                        second_agent,
                        "launch_worker",
                        room_id=world.room,
                        offer_id=offer3["offer_id"],
                        client_task_id="second-lead-over",
                        title="Over budget",
                        description="test task marker",
                        error="conflict",
                    )
                    await asyncio.sleep(1.0)
                    assert len(turns(home)) == baseline + 4, (
                        "a worker started over the launch budget"
                    )
                finally:
                    await stack.aclose()

    asyncio.run(asyncio.wait_for(run(), allow(60)))
