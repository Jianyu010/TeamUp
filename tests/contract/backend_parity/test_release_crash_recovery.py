"""Kill production processes on both sides of a native commit or provider send."""

import asyncio

import pytest

from tests.scenarios._room_sync import COMMANDS
from tests.scenarios._stack import tool

from .replay_release_helpers import exercise, exercise_external, post, terminate, texts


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
        assert (await sending).isError
    app.server.restart()
    assert len(app.relay.calls(COMMANDS, "POST")) == count + int(not before)
    return count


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
            count = await interrupt(app, agent, request, before)
        assert len(app.tasks()) == index - int(before)
        app.restart_client()
        async with app.client.agent() as agent:
            receipt = await tool(agent, "create_task", **request)
            assert receipt["task_number"] == index
            assert await tool(agent, "create_task", **request) == receipt
        attempts = app.relay.calls(COMMANDS, "POST")[count:]
        assert len(attempts) >= (1 if before else 2)
        assert attempts[0].operation_id and len({x.operation_id for x in attempts}) == 1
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


async def deny_replay(app):
    async with app.client.agent() as agent:
        await app.prepare(agent)
        request = {"room_id": app.room, "title": "Stale", "client_task_id": "stale"}
        await interrupt(app, agent, request, True)
    assert not app.tasks()
    app.api.call(
        "POST",
        f"/v1/rooms/{app.room}/board",
        app.lead.token,
        json={"version": 1, "rules": "New rules", "protocol": "Reconfirm"},
    )
    app.api.read_and_ack_board(app.lead, app.room)
    app.restart_client()
    async with app.client.agent() as agent:
        retry = await agent.call_tool("teamup_create_task", request)
        assert retry.isError, retry.content
        assert retry.content[0].text.startswith(
            ("command_blocked:", "command_outcome_unknown:", "board_changed:")
        ), retry.content
        assert not app.tasks()


async def wait_for_pass(peers, timeout=10.0):
    """Wait for the host startup reconciliation pass instead of relying on timing."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status = await peers.status()
        if status["pending"] is None:
            if status.get("last_evidence_at"):
                return status
        elif (status.get("reconcile_attempts") or 0) >= 1:
            return status
        await asyncio.sleep(0.05)
    raise AssertionError("the startup reconciliation pass did not run")


async def accepted(peers, lead, peer):
    # Kill after local commit, before projector reads the outbox.
    peers.wire.fail_reads = True
    receipt = await post(peers, "first")
    peers.kill()
    await peers.restart()
    assert await post(peers, "first") == receipt
    assert not peers.wire.posts
    peers.wire.fail_reads = False
    peers.wire.crash = "after_post"
    with pytest.raises(RuntimeError, match="authority exited 88"):
        await peers.project()
    peers.wire.crash = None
    await peers.restart()
    # The startup pass confirms the delivered copy: no pending row, an advanced
    # cursor, exactly one existing provider copy and no extra post.
    status = await wait_for_pass(peers)
    assert status["pending"] is None
    assert status["cursor"] == receipt["message_id"]
    assert len(peers.wire.posts) == 1
    await post(peers, "second")
    assert (await peers.project())["state"] == "ready"
    assert [p.split("\n", 1)[1] for p in peers.wire.posts] == ["first", "second"]
    assert await texts(peers) == ["first", "second"]
    peers.kill()
    await peers.restart()
    await peers.project()
    assert len(peers.wire.posts) == 2


async def uncertain(peers, lead, peer):
    peers.wire.fail_reads = True
    first = await post(peers, "pending")
    peers.wire.fail_reads = False
    peers.wire.crash = "before_post"
    with pytest.raises(RuntimeError, match="authority exited 88"):
        await peers.project()
    peers.wire.crash = None
    await peers.restart()
    # The marker is absent, so the startup pass leaves the row uncertain.
    status = await wait_for_pass(peers)
    assert status["state"] == "uncertain"
    assert status["pending"] == first["message_id"]
    assert not peers.wire.posts
    await post(peers, "later")
    for fails in (True, False):
        peers.wire.fail_reads = fails
        status = await peers.project()
        assert (
            status["state"] == "uncertain" and status["pending"] == first["message_id"]
        )
        assert not peers.wire.posts
    assert (await peers.abandon(first["message_id"]))["pending"] is None
    assert (await peers.project())["state"] == "ready"
    assert len(peers.wire.posts) == 1 and peers.wire.posts[0].endswith("\nlater")
    assert await texts(peers) == ["pending", "later"]


@pytest.mark.parametrize("case", ["crash_recovery"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    if provider != "native":
        return exercise_external(provider, accepted)
    exercise(provider, recover)


@pytest.mark.parametrize("case", ["crash_recovery"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    if provider != "native":
        return exercise_external(provider, uncertain)
    exercise(provider, deny_replay)
