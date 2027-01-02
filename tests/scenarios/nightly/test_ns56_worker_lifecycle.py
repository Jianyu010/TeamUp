"""NS-56: a managed worker's whole life, from a shared offer to a restarted Client (#948, #966)."""

import asyncio

import pytest

from tests.scenarios._stack import allow, tool
from tests.scenarios._workers import turns, worker_world


@pytest.mark.scenario(
    "NS-56",
    "A managed worker's whole life: offer, launch, join, Board, task, reply, mention and restart",
)
def test_worker_lifecycle(ws):
    async def run():
        async with worker_world(ws, quota=2, follow_ups=2, choices=["dsh"]) as world:
            home = world.kinds["dsh"]["home"]
            (offer,) = await world.wait_offers()
            assert offer["harnesses"] == ["dsh"]
            assert offer["remaining"] == 2
            assert offer["receiver_member_id"] == world.receiver_member["member_id"]
            assert len(world.forms) == 1
            assert turns(home) == []

            # The lead starts one worker from the live offer. The real supervisor
            # registers it, joins it to the room, has it acknowledge the Board and
            # take the task, then posts its answer.
            task = await world.launch(offer["offer_id"], title="Review the parser")
            reply = await world.reply(task["task_id"], "FIRST")
            worker = reply["sender_member_id"]
            assert reply["client_message_id"] == f"worker-{task['task_id']}"
            assert reply["mention_member_id"] == world.lead_member["member_id"]

            members = (
                await tool(world.lead_agent, "list_room_members", room_id=world.room)
            )["members"]
            by_id = {row["member_id"]: row for row in members}
            assert worker in by_id
            assert by_id[worker]["owner_username"] == "alice"
            assert by_id[worker]["acked_board_version"] == world.board_version
            assert (
                by_id[worker]["role_description"] == f"dsh worker {task['task_number']}"
            )
            live = await tool(
                world.lead_agent,
                "get_task",
                room_id=world.room,
                task_id=task["task_id"],
            )
            assert live["participant_member_ids"] == [worker]

            first_turns = turns(home)
            assert len(first_turns) == 2
            assert "READY" in first_turns[0]["prompt"]
            assert "Review the parser" in first_turns[1]["prompt"]
            assert first_turns[0]["session"] == first_turns[1]["session"]

            # A permitted mention resumes the same native conversation.
            await tool(
                world.lead_agent,
                "send_message",
                room_id=world.room,
                client_message_id="follow-up-1",
                text="follow-up marker",
                mention_member_id=worker,
            )
            wake = await world.wake_reply(worker, "SECOND")
            assert wake["client_message_id"].startswith("wake-")
            assert (
                wake["text"]
                == f"#{task['task_number']} SECOND {first_turns[1]['session']}"
            )
            assert wake["mention_member_id"] == world.lead_member["member_id"]
            after_followup = turns(home)
            assert len(after_followup) == 3
            assert after_followup[2]["session"] == first_turns[1]["session"]

            # Restart the receiving Client. The answered task is not started again,
            # and the launch budget still counts it (quota 2, one used).
            await world.restart_receiver()
            rows = await world.wait_offers(predicate=lambda offers: bool(offers))
            assert rows[0]["offer_id"] == offer["offer_id"]
            assert rows[0]["remaining"] == 1
            assert len(world.forms) == 1
            await asyncio.sleep(2.5)
            assert len(turns(home)) == 3
            replies = [
                message
                for message in await world.messages()
                if message.get("client_message_id", "").startswith(("worker-", "wake-"))
            ]
            assert [message["client_message_id"] for message in replies] == [
                f"worker-{task['task_id']}",
                wake["client_message_id"],
            ]

            # The second launch uses the last slot; then the offer is withdrawn and
            # a retry cannot create a third worker.
            second = await world.launch(rows[0]["offer_id"], title="Second review")
            second_reply = await world.reply(second["task_id"], "FIRST")
            assert second_reply["sender_member_id"] != worker
            assert second_reply["client_message_id"] == f"worker-{second['task_id']}"
            await world.wait_offers(predicate=lambda offers: not offers)
            await world.launch(
                rows[0]["offer_id"], title="Over budget", error="conflict"
            )
            assert len(turns(home)) == 5
            assert len(world.forms) == 1

    asyncio.run(asyncio.wait_for(run(), allow(60)))
