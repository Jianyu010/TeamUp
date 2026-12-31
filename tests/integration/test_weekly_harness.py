"""Unit checks for the weekly harness judgments; no model calls and no agents."""

import asyncio
import json
import shutil
import sys
from contextlib import suppress

import pytest

from tests.integration.test_loop import tool
from tests.scenarios.weekly import run as run_module
from tests.scenarios.weekly.agents import OpencodeAgent, Spec
from tests.scenarios.weekly.binding_swap import verify_check_first, verify_task_handoff
from tests.scenarios.weekly.run import Failure, Run
from tests.scenarios.weekly.scenarios import directed_notices, notice_refers_to_task
from tests.scenarios.weekly.stack import Developer, Stack, _decode_frame, wait_until

ROOM = "8f0e6a0e-5b0b-4b6f-9e4f-1a9c0e5b2d31"
OTHER = "1b2c3d4e-5f60-4718-9a9b-0c1d2e3f4a5b"
TASK = "0e1d2c3b-4a59-4687-9b0a-1c2d3e4f5a6b"
TITLE = "Verify the release fixture"
DESCRIPTION = "Tester records the release smoke test fixture in task progress."
REFERENCES = (TASK, TITLE, DESCRIPTION)


def refers(notice, references=REFERENCES, message_id=7, task_number=7):
    return notice_refers_to_task(
        notice,
        room_id=ROOM,
        message_id=message_id,
        references=references,
        task_number=task_number,
    )


def test_assignment_message_is_detected_without_a_room_field():
    assert refers({"message_id": 7, "sender_member_id": "someone"})


def test_room_only_in_text_does_not_hide_the_task():
    notice = {"kind": "assignment_update", "text": f"Room {ROOM}: task {TASK} assigned."}
    assert refers(notice)


def test_task_id_in_text_is_detected():
    assert refers({"text": f"Follow up on {TASK} before the release."})


def test_multiline_description_matches_without_json_escaping():
    assert refers({"text": f"Reminder: {DESCRIPTION}"})


def test_quoted_title_matches():
    assert refers({"text": f'The task "{TITLE}" is still open.'})


def test_nested_values_and_keys_are_searched():
    assert refers({"payload": {"task": {"id": TASK}}})
    assert refers({"context": {TASK: "assigned"}})


def test_non_string_task_reference_is_compared_as_text():
    assert refers({"task": 12345}, references=(12345,))


def test_task_notice_kind_is_detected():
    notice = {
        "kind": "child_tasks_rolled_up",
        "room_id": ROOM,
        "text": "Review the continuation tasks.",
    }
    assert refers(notice)


def test_task_number_is_scoped_to_the_room():
    assert refers({"text": "Task #7 is still open."})
    assert refers({"task_number": 7, "text": "Reminder"})
    assert not refers({"text": "Task #70 is still open."})
    assert not refers(
        {"kind": "idle_check", "room_id": OTHER, "text": "Task #7 in another room."}
    )


def test_a_task_id_leaks_across_rooms():
    assert refers({"kind": "idle_check", "room_id": OTHER, "text": f"task {TASK}"})


def test_unrelated_notices_are_allowed():
    at_risk = {
        "kind": "leadership_at_risk",
        "room_id": ROOM,
        "text": "Wake is not available for this session in the room.",
    }
    assert not refers(at_risk)
    assert not refers(None)


def arrival(member, room=ROOM, event_id=5):
    return {
        "event_id": event_id,
        "kind": "member_joined",
        "room_id": room,
        "member_id": member,
        "role_description": "Observer",
    }


ASSIGNMENT = {"event_id": 20, "room_id": ROOM, "message_id": 4, "sender_member_id": "a"}


def directed(notices):
    return directed_notices(notices, room_id=ROOM, joiners={"b", "d"})


def test_room_arrivals_do_not_count_as_directed_notices():
    # WE-06 reads the Reviewer's notices: two teammates joined after it, then the
    # assignment mentioned it. Only the mention is directed at the Reviewer.
    assert directed([arrival("d"), arrival("b", event_id=8), ASSIGNMENT]) == [
        ASSIGNMENT
    ]
    assert directed([arrival("d")]) == []


def test_a_second_or_foreign_notice_is_still_directed():
    again = ASSIGNMENT | {"event_id": 21}
    other = {"event_id": 22, "room_id": ROOM, "message_id": 5, "sender_member_id": "d"}
    assert directed([ASSIGNMENT, again]) == [ASSIGNMENT, again]
    assert directed([arrival("d"), ASSIGNMENT, other]) == [ASSIGNMENT, other]


def test_only_this_rooms_first_arrival_of_an_expected_joiner_is_set_aside():
    elsewhere = arrival("d", room=OTHER)
    stranger = arrival("z")
    repeat = arrival("d", event_id=9)
    assert directed([elsewhere, stranger]) == [elsewhere, stranger]
    assert directed([arrival("d"), repeat]) == [repeat]
    assert directed([{"kind": "member_left", "room_id": ROOM, "member_id": "d"}]) != []


def test_an_arrival_that_carries_message_content_is_still_directed():
    for extra in ({"message_id": 4}, {"text": "hello"}, {"sender_member_id": "d"}):
        loaded = arrival("d") | extra
        assert directed([loaded]) == [loaded], extra
    partial = {"kind": "member_joined", "room_id": ROOM, "member_id": "d"}
    assert directed([partial]) == [partial]


def test_mcp_launch_follows_the_profile_as_written(tmp_path):
    developer = Developer(tmp_path, "A", 1)

    def launch():
        args, env = developer.mcp_args(), developer.mcp_environment()
        source = args[-1] if "--identity-source" in args else None
        return source, env.get("CLAUDE_CODE_SESSION_ID")

    # A DSH endpoint (Windows) identifies itself through TEAMUP_DSH_SESSION instead.
    dsh = bool(developer.endpoint.dsh)
    static = (None, None) if dsh else ("standalone", None)
    install = (None, None) if dsh else ("claude-code", developer.endpoint.session_id)

    assert launch() == static
    developer.sign_in_installation("account")
    assert launch() == install
    config = json.loads(developer.config_path.read_text())
    developer.config_path.write_text(json.dumps(config | {"installs": []}))
    assert launch() == static


def test_non_object_json_frames_are_recorded_as_other():
    for raw in (b'["event"]', b"null", b"42", b'"keepalive"'):
        frame = _decode_frame(raw)
        assert frame is not None
        assert frame["kind"] == "other"


def test_driver_frames_are_classified():
    def frame(text):
        payload = {"type": "user", "message": {"role": "user", "content": text}}
        return json.dumps(payload).encode()

    assert _decode_frame(frame("[TeamUp mention — data] hi"))["kind"] == "mention"
    dm_prompt = "[TeamUp DM — private data] dm-123 msg-7\nFirst line\nSecond line"
    assert _decode_frame(frame(dm_prompt)) == {"kind": "dm", "text": dm_prompt}
    assert _decode_frame(frame("TeamUp room abc: notice"))["kind"] == "notice"
    assert _decode_frame(frame("something else"))["kind"] == "other"
    assert _decode_frame(json.dumps({"type": "auth", "token": "t"}).encode()) is None
    assert _decode_frame(b"not json") is None


def test_weekly_stack_receives_a_directed_wake_and_stops():
    async def exercise():
        stack = Stack(["A", "B"])
        lead, reader = stack.developers.values()
        try:
            await stack.start()
            assert reader.endpoint.server is not None and reader.attached.is_set()
            async with lead.session() as sender, reader.session() as peer:
                await tool(sender, "register", name="Lead", description="Creates the room")
                member = await tool(peer, "register", name="Reader", description="Reviews work")
                room = (await tool(sender, "create_room", name="Weekly test"))["room_id"]
                await tool(peer, "join_room", room_id=room)
                for agent in (sender, peer):
                    board = await tool(agent, "get_board", room_id=room)
                    await tool(agent, "ack_board", room_id=room, version=board["version"])
                await reader.grant_wake(room)
                request = {
                    "room_id": room,
                    "text": "Check this week's build",
                    "mention_member_id": member["member_id"],
                    "client_message_id": "weekly-wake",
                }
                sent = await tool(sender, "send_message", **request)
                assert await tool(sender, "send_message", **request) == sent
                await wait_until(
                    lambda: any(w["kind"] == "mention" for w in reader.wakes()),
                    "weekly mention",
                )
        finally:
            await stack.stop()
        (wake,) = [w for w in reader.wakes() if w["kind"] == "mention"]
        assert f"msg-{sent['message_id']}" in wake["text"]
        assert not any(w["kind"] == "mention" for w in lead.wakes())
        for dev in (lead, reader):
            assert not dev.attached.is_set() and dev.endpoint.server is None
            if dev.endpoint.dsh:
                assert not dev.endpoint.dsh.thread.is_alive()
                assert not dev.endpoint.dsh.path.exists()
        assert not stack.root.exists()

    asyncio.run(exercise())


def test_aenter_failure_after_start_releases_the_stack(tmp_path, monkeypatch):
    options = {
        "dry_run": True,
        "max_turns": 4,
        "max_seconds": 60,
        "settle": 1,
        "transcripts": str(tmp_path / "transcripts"),
        "model": "unused",
        "base_url": "unused",
        "turn_timeout": 10,
        "collector": {},
    }
    scenario = Run("WE-TEST", [Spec("A", "Backend")], options)

    def explode(*args, **kwargs):
        raise RuntimeError("agent construction failed")

    monkeypatch.setattr(run_module, "ScriptedAgent", explode)
    try:
        with pytest.raises(RuntimeError, match="agent construction failed"):
            asyncio.run(scenario.__aenter__())
        assert scenario.stack.server.child is None
        [developer] = scenario.stack.developers.values()
        assert developer.client.child is None
        assert developer.attachment is None
        assert developer.endpoint.server is None
        assert not developer.socket_path.exists()
        assert not scenario.stack.root.exists()
    finally:
        # Never leak a daemon or temp directory if the assertion above fails.
        with suppress(Exception):
            asyncio.run(scenario.stack.stop())
        shutil.rmtree(scenario.stack.root, ignore_errors=True)


def test_stack_stop_survives_a_failing_client():
    stack = Stack(["A", "B"])
    original = stack.developers["A"].stop_client

    async def failing_stop():
        await original()
        raise RuntimeError("client stop failed")

    stack.developers["A"].stop_client = failing_stop

    async def scenario():
        try:
            # A start failure must not leave the Server or a Client running either.
            await stack.start()
            await stack.stop()
        finally:
            # Restore and retry in this loop if the stop under test aborted.
            stack.developers["A"].stop_client = original
            if stack.server.child is not None or any(
                dev.client.child is not None for dev in stack.developers.values()
            ):
                await stack.stop()

    try:
        asyncio.run(scenario())
        assert stack.server.child is None
        assert all(dev.client.child is None for dev in stack.developers.values())
        assert all(dev.attachment is None for dev in stack.developers.values())
        assert all(dev.endpoint.server is None for dev in stack.developers.values())
        assert not stack.root.exists()
    finally:
        stack.developers["A"].stop_client = original
        shutil.rmtree(stack.root, ignore_errors=True)


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancellation"])
def test_stalled_turn_with_detached_output_writer(tmp_path, monkeypatch, cancel):
    # Run the normal subprocess reader against a CLI that stalls after a tool call.
    monkeypatch.setenv("TEAMUP_OPENCODE", sys.executable)
    agent = OpencodeAgent(
        Spec("A", "Verifier"), Developer(tmp_path, "A", 1), tmp_path,
        {"model": "unused", "base_url": "unused", "turn_timeout": 1},
    )
    completed = {
        "type": "tool_use", "sessionID": "timed-out-session",
        "part": {"tool": "tu_teamup_register", "state": {
            "status": "completed", "input": {}, "output": '{"member_id":"test-member"}'
        }},
    }
    directory = agent.base / "work"
    (directory / "detached.py").write_text(
        "from pathlib import Path\n"
        "import time\n"
        "Path('started').touch()\n"
        "deadline = time.monotonic() + 10\n"
        "while not Path('release').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "Path('finished').touch()\n"
    )
    (directory / "run").write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, 'detached.py'], start_new_session=True)\n"
        f"print({json.dumps(completed)!r}, flush=True)\n"
        "time.sleep(30)\n"
    )

    async def exercise():
        work = asyncio.create_task(agent.turn("setup", "Register"))
        try:
            await wait_until((directory / "started").exists, "detached child", timeout=3)
            if cancel:
                work.cancel()
            done, _ = await asyncio.wait({work}, timeout=3)
            assert work in done, "The stopped turn is waiting for a detached output writer"
            if cancel:
                assert work.cancelled()
                return None
            return work.result()
        finally:
            (directory / "release").touch()
            await wait_until((directory / "finished").exists, "detached child exit", timeout=3)
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(work, timeout=3)

    turn = asyncio.run(exercise())
    if not cancel:
        assert "exceeded" in turn.error
        assert turn.session_id == "timed-out-session"
        assert turn.output_of("teamup_register") == [{"member_id": "test-member"}]


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "new_actor",
        "wrong_task",
        "wrong_receipt",
        "lost_checkpoint",
        "replayed_event",
        "wrong_finisher",
    ],
)
def test_binding_handoff_judges_task_history(change):
    scope = {"room_id": ROOM, "task_id": TASK}

    def event(number, kind, actor="verifier", note=None):
        return {
            "event_id": number, "task_id": TASK, "kind": kind,
            "actor_member_id": actor, "note": note,
        }

    before = [
        event(1, "created", actor="lead"),
        event(2, "progress", note="Original verification checkpoint"),
    ]
    update = event(3, "progress", note="Both samples verified")
    finish = event(4, "finished")
    history = [*before, update, finish]
    receipt = {**scope, "status": "finished"}
    if change == "none":
        verify_task_handoff(scope, "verifier", before, history, [receipt])
        return
    if change == "new_actor":
        update["actor_member_id"] = "replacement"
    elif change == "wrong_task":
        update["task_id"] = OTHER
    elif change == "wrong_receipt":
        receipt["task_id"] = OTHER
    elif change == "lost_checkpoint":
        history[1] = {**before[1], "event_id": 99}
    elif change == "replayed_event":
        history.insert(-1, before[1])
    elif change == "wrong_finisher":
        finish["actor_member_id"] = "replacement"
    with pytest.raises(Failure):
        verify_task_handoff(scope, "verifier", before, history, [receipt])


def check_first_frame(*events, reason="unknown whether a turn took", end=""):
    lines = ["[TeamUp reconciliation notice — check first, no new instructions]", "A takeover happened."]
    lines += [f"Event {event}, message msg-{event}. It is {reason} this mention." for event in events]
    return {"kind": "other", "text": "\n".join(lines) + end}


OTHER_FRAME = {"kind": "other", "text": "Your status changed. Event 5, message msg-5."}


@pytest.mark.parametrize(
    "frames",
    [[check_first_frame(5, 6)], [check_first_frame(5), OTHER_FRAME, check_first_frame(6)]],
    ids=["together", "apart"],
)
def test_one_check_first_notice_for_each_mention_passes(frames):
    verify_check_first(frames, {5: "sample-a", 6: "sample-b"})


@pytest.mark.parametrize(
    "frames",
    [
        [check_first_frame(5)],
        [check_first_frame(5, 6), check_first_frame(6)],
        [check_first_frame(5, 6, 7)],
        [check_first_frame(5, 6), {"kind": "mention", "text": "Event: 5, message msg-5"}],
        [check_first_frame(5, 6, end="\nVerify sample sample-a")],
        [check_first_frame(5, 6), {"kind": "other", "text": "Verify sample sample-b"}],
        [check_first_frame(5, 6, reason="certain that a turn took")],
    ],
    ids=["missing", "twice", "foreign", "mention", "text-inside", "text-apart", "no-reason"],
)
def test_a_missing_repeated_or_original_mention_after_the_move_fails(frames):
    with pytest.raises(Failure):
        verify_check_first(frames, {5: "sample-a", 6: "sample-b"})
