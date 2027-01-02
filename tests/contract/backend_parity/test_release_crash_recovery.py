"""Kill production processes on both sides of a native commit."""

import asyncio

import pytest

from tests.scenarios._room_sync import COMMANDS
from tests.scenarios._stack import tool

from .replay_release_helpers import exercise, terminate


async def interrupt(app, agent, request, before):
    count = len(app.relay.calls(COMMANDS, "POST"))
    with app.relay.pause_exchange(COMMANDS, "POST", before=before, drop=True) as pause:
        sending = asyncio.create_task(agent.call_tool("teamup_create_task", request))
        try:
            assert await asyncio.to_thread(pause.reached.wait, 6)
            terminate(app.client.proc)
            terminate(app.server.proc)
        finally:
            pause.release.set()
        lost = await sending
        # The dead Client can only report itself unreachable, at either kill
        # point. That never proves the command was unsent (mcp-client-v1.md).
        assert lost.isError and lost.content[0].text.startswith(
            "unavailable: TeamUp Client is unavailable"
        ), lost.content
    app.server.restart()
    assert len(app.relay.calls(COMMANDS, "POST")) == count + int(not before)
    assert pause.operation_id and pause.kind == "create_task"
    return count, pause.operation_id


async def recover(app):
    async with app.client.agent() as agent:
        await app.prepare(agent)
    for index, before in enumerate([True, False], 1):
        request = {
            "room_id": app.room,
            "title": f"Title {index}",
            "client_task_id": f"task-{index}",
        }
        async with app.client.agent() as agent:
            count, lost = await interrupt(app, agent, request, before)
        assert len(app.tasks()) == index - int(before)
        app.restart_client()
        async with app.client.agent() as agent:
            receipt = await tool(agent, "create_task", **request)
            assert receipt["task_number"] == index
            assert await tool(agent, "create_task", **request) == receipt
        attempts = app.relay.calls(COMMANDS, "POST")[count:]
        assert len(attempts) >= (1 if before else 2)
        assert {x.operation_id for x in attempts} == {lost}, "the request was replaced"
        assert [item["task_number"] for item in app.tasks()] == list(
            range(1, index + 1)
        )

    # Lose either the first inbox page, a persisted notice before its ack or
    # the ack response. Reconnect must always yield a single local entry.
    for i, (stage, before) in enumerate(
        [("page", False), ("ack", True), ("ack", False)]
    ):
        app.client.stop()
        msg = app.api.send(app.peer, app.room, f"Wake {i}", mention=app.lead.member_id)
        inbox = app.api.call("GET", "/v1/inbox?kinds=mention", app.lead.token)["events"]
        event = next(
            x["event_id"]
            for x in inbox
            if x["message"]["message_id"] == msg["message_id"]
        )
        path, method = (
            ("/v1/inbox", "GET")
            if stage == "page"
            else (f"/v1/inbox/{event}/ack", "POST")
        )
        with app.relay.pause_exchange(path, method, before=before, drop=True) as pause:
            app.restart_client()
            assert await asyncio.to_thread(pause.reached.wait, 6)
            terminate(app.client.proc)
        app.restart_client()
        async with app.client.agent() as resumed:
            notices = (await tool(resumed, "notifications"))["notifications"]
            assert [n.get("message_id") for n in notices if n["event_id"] == event] == [
                msg["message_id"]
            ]


async def crash_before_a_board_change(app, request, version):
    """Lose an unsent request with its Client, then move the Board on and read it."""
    async with app.client.agent() as agent:
        held = await interrupt(app, agent, request, True)
    app.api.call(
        "POST",
        f"/v1/rooms/{app.room}/board",
        app.lead.token,
        json={"version": version, "rules": "New rules", "protocol": "Reconfirm"},
    )
    app.api.read_and_ack_board(app.lead, app.room)
    return held


def operations(app, count):
    return [x.operation_id for x in app.relay.calls(COMMANDS, "POST")[count:]]


async def deny_replay(app):
    async with app.client.agent() as agent:
        await app.prepare(agent)

    # The Client died after marking the dispatch, so it cannot know the command
    # was unsent. The Server's reason proves it: the exact repeat was refused for
    # the old Board, so the first request had no effect (room-sync.md, "Recovering
    # after a Board change", step 3). Never `command_blocked`.
    request = {"room_id": app.room, "title": "Stale", "client_task_id": "stale"}
    count, lost = await crash_before_a_board_change(app, request, 1)
    assert not app.tasks()
    app.restart_client()
    async with app.client.agent() as agent:
        retry = await agent.call_tool("teamup_create_task", request)
        assert retry.isError, retry.content
        assert retry.content[0].text.startswith("conflict:"), retry.content
        disposition = retry.meta["disposition"]
        assert (disposition["state"], disposition["reason"]) == (
            "refused",
            "stale_board_version",
        )
        assert not app.tasks()
        assert set(operations(app, count)) == {lost}, "the first request was replaced"
        # The same request now goes out as a new command and has one effect.
        count = len(app.relay.calls(COMMANDS, "POST"))
        receipt = await tool(agent, "create_task", **request)
        assert await tool(agent, "create_task", **request) == receipt
        sent = set(operations(app, count))
        assert len(sent) == 1 and lost not in sent
    assert [x["task_id"] for x in app.tasks()] == [receipt["task_id"]]

    # An older Server gives no reason. That proves nothing about the first
    # request, so the result stays unknown and nothing replaces it.
    request = {"room_id": app.room, "title": "Older", "client_task_id": "older"}
    count, lost = await crash_before_a_board_change(app, request, 2)
    app.relay.without_error_reason = True
    app.restart_client()
    async with app.client.agent() as agent:
        for _ in range(2):
            retry = await agent.call_tool("teamup_create_task", request)
            assert retry.isError, retry.content
            assert retry.content[0].text.startswith("command_outcome_unknown:"), (
                retry.content
            )
    assert set(operations(app, count)) == {lost}, "the first request was replaced"
    assert [x["task_id"] for x in app.tasks()] == [receipt["task_id"]]


@pytest.mark.parametrize("case", ["crash_recovery"])
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, case):
    exercise(recover)


@pytest.mark.parametrize("case", ["crash_recovery"])
@pytest.mark.parametrize("provider", ["native"])
def test_negative(provider, case):
    exercise(deny_replay)
