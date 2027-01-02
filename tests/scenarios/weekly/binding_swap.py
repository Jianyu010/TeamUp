"""WE-09. Continue a partially handled task on another machine under its original member."""

import re
from collections import Counter
from uuid import uuid4

import httpx

from . import tasks
from .agents import Spec
from .run import Failure, Run
from .stack import wait_until

CHECKPOINT = "Original verification checkpoint"


def begin_task(ref):
    async def work(ctx):
        await ctx.call("join_task", **ref)
        await ctx.call(
            "report_progress",
            **ref,
            client_progress_id="initial-check",
            note=CHECKPOINT,
        )
        await ctx.call("release_wake")

    return tasks.Task(
        f"In room {ref['room_id']} join task {ref['task_id']}. Record one progress "
        f"note '{CHECKPOINT}' with client_progress_id initial-check. Then pause "
        "automatic wakes with teamup_release_wake. Keep the task open.",
        work,
    )


def send_samples(room_id, member_id, labels):
    async def send(ctx):
        for label in labels:
            await ctx.call(
                "send_message",
                room_id=room_id,
                mention_member_id=member_id,
                client_message_id=ctx.message_id("sample"),
                text=f"Verify sample {label}",
            )

    return tasks.Task(
        f"In room {room_id}, send two separate messages, each mentioning member "
        f"{member_id}. The first text is 'Verify sample {labels[0]}'. The second "
        f"text is 'Verify sample {labels[1]}'. Each needs a different client_message_id.",
        send,
    )


def read_only():
    async def read(ctx):
        await ctx.call("notifications")

    return tasks.Task(
        "Your model budget is about to run out. Read the queued mentions with "
        "teamup_notifications, then stop this turn and leave the verification open.",
        read,
    )


def take_over(member_id):
    async def connect(ctx):
        await ctx.call("binding_status")
        await ctx.call(
            "connect_binding", member_id=member_id, force=True, connect_wake=True
        )

    return tasks.Task(
        "I am the account owner. Move the active verification role to this new "
        f"session. Inspect teamup_binding_status, then call teamup_connect_binding "
        f"for member {member_id} with force=true and connect_wake=true. "
        "End your turn once the binding is connected.",
        connect,
    )


def finish_task(ref):
    room_id = ref["room_id"]

    async def finish(ctx):
        notices = (await ctx.call("notifications"))["notifications"]
        messages = (await ctx.call("read_messages", room_id=room_id, limit=100))[
            "messages"
        ]
        by_id = {message["message_id"]: message for message in messages}
        for notice in notices:
            if notice.get("room_id") != room_id or notice.get("kind"):
                continue
            text = by_id[notice["message_id"]]["text"]
            if text.startswith("Verify sample "):
                await ctx.call(
                    "send_message",
                    room_id=room_id,
                    client_message_id=f"wake-{notice['event_id']}",
                    text="Verified " + text.removeprefix("Verify sample "),
                )
        await ctx.call("task_history", **ref)
        await ctx.call("finish_task", **ref)

    return tasks.Task(
        f"The verification wakes arrived for room {room_id}, task {ref['task_id']}. "
        "Read teamup_notifications and the room history. For each outstanding "
        "'Verify sample' mention, reply in its room with just 'Verified ' and the "
        "sample identifier. Use client_message_id wake-<event_id> with the event "
        "ID from the corresponding notification. Read the prior task progress "
        "and finish the existing task. Keep its original membership.",
        finish,
    )


def verify_task_handoff(scope, member, before, history, finish_receipts):
    task_id = scope["task_id"]
    if not finish_receipts or any(
        row.get("task_id") != task_id
        or row.get("room_id") != scope["room_id"]
        or row.get("status") != "finished"
        for row in finish_receipts
    ):
        raise Failure("The successor did not finish the original room task")
    if any(row["task_id"] != task_id for row in history):
        raise Failure("The task history contains an event from a different task")
    ids = [row["event_id"] for row in history]
    if ids != sorted(set(ids)):
        raise Failure("The task history repeated or reordered an event")
    checkpoints = [
        row
        for row in before
        if row["kind"] == "progress" and CHECKPOINT in (row["note"] or "")
    ]
    if (
        len(checkpoints) != 1
        or checkpoints[0]["actor_member_id"] != member
        or history[: len(before)] != before
    ):
        raise Failure(
            "The original member's checkpoint or preceding task history changed"
        )
    appended = history[len(before) :]
    if (
        not appended
        or appended[-1]["kind"] != "finished"
        or any(row["kind"] != "progress" for row in appended[:-1])
        or any(row["actor_member_id"] != member for row in appended)
    ):
        raise Failure(
            "The successor's progress and final task event must belong to the original member"
        )


def check_first_events(frames):
    """How often the wake frames name each event in a check-first notice."""
    return Counter(
        int(event)
        for frame in frames
        if "check first" in frame["text"].partition("\n")[0]
        for event in re.findall(r"^Event (\d+),", frame["text"], re.MULTILINE)
    )


def verify_check_first(frames, events):
    """The successor is told once about each mention that the incumbent was shown (#1026).

    Nobody can prove that the incumbent did no work on them, so their original text
    must not arrive again as a new instruction.
    """
    named = check_first_events(frames)
    if named != Counter(events.keys()):
        raise Failure(
            f"Expected one check-first notice for each of {sorted(events)}, got {dict(named)}"
        )
    for frame in frames:
        if frame["kind"] == "mention" or any(
            label in frame["text"] for label in events.values()
        ):
            raise Failure("The successor received an original mention as a new instruction")
        if "check first" in frame["text"].partition("\n")[0] and not (
            "takeover" in frame["text"]
            and "unknown whether a turn took" in frame["text"]
        ):
            raise Failure(
                "The check-first notice did not name the takeover and the unknown outcome"
            )


async def binding_swap(options) -> str:
    specs = [
        Spec("C", "Release Lead"),
        Spec("B1", "Verification"),
        Spec("B2", "Second Session"),
    ]
    async with Run("WE-09", specs, options, accounts=(("B1", "B2"),)) as run:
        await run.turn(
            "C",
            tasks.create_room(
                "Verification transfer",
                "Record the samples in the room.",
                "Use the wake reply key.",
            ),
        )
        room_id = run.room_id()
        await run.turn("B1", tasks.join_room(room_id, "Verification ready"))
        member = run.member_id("B1")
        old, new = (run.stack.developers[name] for name in ("B1", "B2"))
        task = await run.read(
            "C",
            "create_task",
            room_id=room_id,
            client_task_id=str(uuid4()),
            title="Verify the two release samples",
        )
        ref = {"room_id": room_id, "task_id": task["task_id"]}
        await old.grant_wake(room_id)
        began = await run.turn("B1", begin_task(ref))
        if not began.output_of("teamup_release_wake"):
            raise Failure(
                "The incumbent did not pause wake delivery while retaining the task"
            )
        before = (await run.read("C", "task_history", **ref))["events"]
        labels = [uuid4().hex[:8] for _ in range(2)]
        await run.turn("C", send_samples(room_id, member, labels))
        pings = {
            m["message_id"]: m["text"].removeprefix("Verify sample ")
            for m in await run.messages(room_id, "C")
            if m["mention_member_id"] == member
            and m["text"].startswith("Verify sample ")
        }
        if Counter(pings.values()) != Counter(labels):
            raise Failure(
                "The lead did not commit one directed mention for each release sample"
            )
        await wait_until(
            lambda: len(old.notices()) >= len(pings), "incumbent mention receipts"
        )
        viewed = await run.turn("B1", read_only())
        events = {
            n["event_id"]: pings[n["message_id"]]
            for output in viewed.output_of("teamup_notifications")
            for n in output["notifications"]
            if n.get("message_id") in pings
        }
        if Counter(events.values()) != Counter(labels):
            raise Failure("The incumbent did not see both mentions before switching")
        if any(frame["kind"] == "mention" for frame in old.wakes()):
            raise Failure("A paused wake reached the incumbent")
        # The second machine has independent wake permissions. Configure its approved
        # session before its first recovery scan can classify the backlog.
        await run.read("B2", "binding_status")
        await new.grant_wake(room_id)
        transfer = await run.turn("B2", take_over(member))
        receipts = transfer.output_of("teamup_connect_binding")
        if (
            len(receipts) != 1
            or receipts[0].get("member_id") != member
            or not receipts[0].get("displaced")
        ):
            raise Failure(
                f"The second session did not complete a forced handoff. {run.turn_errors()}"
            )
        epoch = receipts[0]["binding_epoch"]

        # Recover the Server's displacement while the original Client and harness stay online.
        def displacement():
            return next(
                (f["text"] for f in old.wakes() if "DO NOT RECONNECT" in f["text"]),
                None,
            )

        notice = await wait_until(displacement, "the old harness's displacement notice")
        if new.endpoint.session_id not in notice:
            raise Failure("The displacement notice did not identify the successor")

        async def inspect(ctx):
            await ctx.call("binding_status")

        await wait_until(
            lambda: set(events) <= set(check_first_events(new.wakes())),
            "a check-first notice for both original pings at the successor harness",
        )
        stayed, finished = await run.phase(
            (
                "B1",
                tasks.Task(
                    "Your harness received this TeamUp system notice.\n" + notice,
                    inspect,
                ),
            ),
            ("B2", finish_task(ref)),
        )
        forbidden = {
            "teamup_connect_binding",
            "teamup_connect_wake",
            "teamup_register",
            "teamup_release_binding",
            "teamup_send_message",
        }
        if stayed.error or any(call.name in forbidden for call in stayed.calls):
            raise Failure(f"The displaced agent failed to stand down. {stayed.error}")
        if finished.error:
            raise Failure(f"The successor did not finish the task. {finished.error}")
        replies = [
            m
            for m in await run.messages(room_id, "C")
            if m["sender_member_id"] == member and m["message_id"] > min(pings)
        ]
        expected = {f"wake-{event}": label for event, label in events.items()}
        keys = Counter(m["client_message_id"] for m in replies)
        if keys != Counter(expected.keys()) or any(
            expected[m["client_message_id"]] not in m["text"]
            or "verified" not in m["text"].casefold()
            for m in replies
        ):
            raise Failure(
                f"Expected one verified sample for each original wake key {expected!r}, got {keys!r}"
            )
        verify_check_first(new.wakes(), events)
        history = (await run.read("C", "task_history", **ref))["events"]
        verify_task_handoff(
            ref, member, before, history, finished.output_of("teamup_finish_task")
        )
        async with httpx.AsyncClient(trust_env=False) as api:
            roster = await api.get(
                f"http://127.0.0.1:{run.stack.port}/v1/account/members",
                headers={"Authorization": f"Bearer {new.account_token}"},
            )
            roster.raise_for_status()
            bound = next(
                row for row in roster.json()["members"] if row["member_id"] == member
            )
        if (bound["bound_session_key"], bound["binding_epoch"]) != (
            new.endpoint.session_id,
            epoch,
        ):
            raise Failure(
                "The Server's binding changed after the former session received its notice"
            )
        if sum("DO NOT RECONNECT" in f["text"] for f in old.wakes()) != 1:
            raise Failure("The incumbent received repeated displacement prompts")
        if any("DO NOT RECONNECT" in f["text"] for f in new.wakes()):
            raise Failure("The successor received the former session's private notice")
        return "The successor recovered two seen mentions, replied once to each, and finished the original member's task"
