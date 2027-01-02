"""NS-58: a worker is not left behind when its Client stops or is killed mid-turn (#948, #966)."""

import asyncio

import pytest

from tests.scenarios._stack import allow, tool
from tests.scenarios._workers import (
    alive,
    blocked,
    group_alive,
    reset_hold,
    rtool,
    serve,
    stop,
    turns,
    wait_dead,
    worker_pid,
    worker_world,
)


async def ordinary_work(world, key):
    """An ordinary task, mention and room reply still work after the restart."""
    task = await tool(
        world.lead_agent,
        "create_task",
        room_id=world.room,
        client_task_id=f"ordinary-{key}",
        title=f"Plan {key}",
        description="an ordinary task",
    )
    mention = await tool(
        world.lead_agent,
        "send_message",
        room_id=world.room,
        client_message_id=f"ordinary-mention-{key}",
        text="Please take this task",
        mention_member_id=world.receiver_member["member_id"],
    )
    notes = await rtool(world.receiver_agent, "notifications", after=0, limit=100)
    assert any(
        note.get("message_id") == mention["message_id"]
        for note in notes["notifications"]
    ), notes
    joined = await rtool(
        world.receiver_agent,
        "join_task",
        room_id=world.room,
        task_id=task["task_id"],
    )
    assert world.receiver_member["member_id"] in joined["participant_member_ids"], (
        joined
    )
    receipt = await rtool(
        world.receiver_agent,
        "send_message",
        room_id=world.room,
        client_message_id=f"ordinary-reply-{key}",
        text="On it",
    )
    row = await world.wait_message(
        lambda message: message.get("client_message_id") == f"ordinary-reply-{key}",
        what=f"ordinary reply {key}",
    )
    assert row["message_id"] == receipt["message_id"]


@pytest.mark.scenario(
    "NS-58",
    "Nothing is left behind after a graceful stop or a killed Client mid-turn",
)
def test_worker_cleanup(ws):
    async def run():
        async with worker_world(ws, quota=2, follow_ups=2, choices=["dsh"]) as world:
            home = world.kinds["dsh"]["home"]
            (offer,) = await world.wait_offers()

            # ---- the Client is stopped in the middle of a turn ---------------
            first = await world.launch(
                offer["offer_id"],
                title="Hold the turn",
                description="test task marker hold marker",
                key="hold-stop",
            )
            blocked(home)
            stopped_pid = worker_pid(home)
            assert alive(stopped_pid)
            stop(world.receiver)
            assert wait_dead(stopped_pid), (
                "a graceful Client stop left the worker's process running"
            )
            serve(ws, world.receiver, world.policy, ready=True)
            await asyncio.sleep(2.5)
            assert len(turns(home)) == 2, "the interrupted turn was replayed on restart"
            assert not [
                message
                for message in await world.messages()
                if message.get("client_message_id") == f"worker-{first['task_id']}"
            ]
            await ordinary_work(world, "after-stop")

            # ---- the Client is killed in the middle of a turn ----------------
            await world.wait_offers(predicate=lambda rows: bool(rows))
            reset_hold(home)
            second = await world.launch(
                offer["offer_id"],
                title="Hold the turn again",
                description="test task marker hold marker",
                key="hold-kill",
            )
            blocked(home)
            killed_pid = worker_pid(home)
            assert alive(killed_pid)
            world.receiver.proc.kill()
            serve(ws, world.receiver, world.policy, ready=True)
            await asyncio.sleep(2.5)
            assert len(turns(home)) == 4, (
                "the interrupted turn was replayed after the kill"
            )
            assert not [
                message
                for message in await world.messages()
                if message.get("client_message_id") == f"worker-{second['task_id']}"
            ]
            await ordinary_work(world, "after-kill")

            # Known issue #970: a SIGKILLed Client leaves the worker CLI running.
            # This is the last check, so a failure in any earlier step is an
            # ordinary failure; when the fix lands this assertion passes and
            # fails the test until the xfail is removed (strict xfail semantics).
            # Why not @pytest.mark.xfail(strict=True): a marker covers the whole
            # test, while the README asks to mark only the known-bug assertion.
            # A second test would reuse the reserved ID NS-58, which the nightly
            # report rejects; the manual strict form below covers this check alone.
            if alive(killed_pid) or group_alive(killed_pid):
                pytest.xfail(
                    "#970: a SIGKILLed Client leaves the managed worker CLI running"
                )
            pytest.fail("#970 appears fixed: remove this strict xfail")

    asyncio.run(asyncio.wait_for(run(), allow(60)))
