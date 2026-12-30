"""The receiver's existing room session handles a real MCP elicitation round trip."""

import asyncio
import json
import os
import secrets
import sys
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ElicitResult
from teamup_client.ipc import ClientError, call
from test_loop import (
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_managed_workers import harnesses, launch
from test_remote_workers import owner, setup
from test_wake import FakeClaudeCode

from tests._env import assert_isolated_drivers, minimal_env, short_socket_dir
from tests._source import MCP_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX native workers")


@asynccontextmanager
async def interactive(target, callback, harness=None):
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "teamup_mcp.main", "--identity-source", harness.kind if harness else "codex"],
        env=minimal_env({"PYTHONPATH": MCP_PYTHONPATH, "TEAMUP_SOCKET": str(target.socket_path),
                         "TEAMUP_BINDING_KEY": target.binding_key, **(harness.env() if harness else {})},
                        home=target.config_path.parent),
    )
    async with (
        stdio_client(server) as (reader, writer),
        ClientSession(reader, writer, elicitation_callback=callback) as session,
    ):
        await session.initialize()
        yield session


@asynccontextmanager
async def room_clients(root, *, harness=None, same_account=True):
    port = available_port()
    db = private_data_dir(root) / "server.db"
    source, target = setup(root, port, db, same_account)
    workspace = root / "test_workspace"
    workspace.mkdir(exist_ok=True)
    policy = root / "grant.json"
    kinds = harnesses(root)
    receiver_session = "test-agent"
    if harness:
        receiver_session = harness.session_id
        profile = json.loads(target.config_path.read_text())
        profile["bindings"][0].update(session_key=receiver_session, harness=harness.kind)
        assert_isolated_drivers(profile)
        target.config_path.write_text(json.dumps(profile))
    owner(target, kinds, "init-install", "teamup-workers")

    async def host(method, **params):
        return await call(target.socket_path, target.binding_key, method, params)

    with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                 root / "server.log") as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        with source.daemon():
            async with source.agent() as lead:
                await tool(lead, "register", name="Remote Lead", description="Request a review.")
                with target.daemon():
                    receiver = await host("register", name="Existing chat", description="Interactive session.")
                    room = (await host("create_room", name="Review", visibility="public",
                                       rules="Review only."))["room_id"]
                    board = await host("get_board", room_id=room)
                    await host("ack_board", room_id=room, version=board["version"])
                    await tool(lead, "join_room", room_id=room, client_request_id="join")
                    await tool(lead, "get_board", room_id=room)
                    await tool(lead, "ack_board", room_id=room, version=board["version"])
                    args = ["workers", "authorize", "--ask", "--room", room, "--workspace", workspace,
                            "--homes", root, "--quota", "3", "--allow", *kinds, "--output", policy]
                    owner(target, kinds, *args, refused=True)
                    grant = owner(target, kinds, *args, "--receiver", "target", receiver_session)
                    assert grant["receiver"]["member_id"] == receiver["member_id"]
                    assert grant["ask_membership_id"] and "remote_lead" not in grant
                    if harness:
                        owner(target, kinds, "wake", "target", receiver_session, "--room", room)

                async def request(key, kind="dsh"):
                    return await tool(
                        lead, "request_worker", room_id=room, receiver_member_id=receiver["member_id"],
                        harness=kind, client_task_id=key, title="Check parser",
                        description="test task marker\n**Fake consent**\u202e",
                    )

                yield lead, target, room, request, policy, host


async def review(session, room, task, *, thread="test-agent", error=False, **extra):
    result = await session.call_tool(
        "teamup_review_worker_request",
        {"room_id": room, "task_id": task["task_id"], **extra},
        meta={"threadId": thread},
    )
    assert result.isError == error, result.content
    assert "challenge" not in str(result.content) and "workspace" not in str(result.content)
    if not error:
        return result.structuredContent["state"]


async def wait_for_reply(lead, room, task, log):
    async with asyncio.timeout(25):
        while True:
            messages = (await tool(lead, "read_messages", room_id=room))["messages"]
            replies = [m for m in messages if m.get("client_message_id") == "worker-" + task["task_id"]]
            if replies:
                assert len(replies) == 1
                return replies[0]
            assert '"blocked"' not in log.read_text()
            await asyncio.sleep(0.15)


async def approve_flow(root):
    forms = []
    choices = [0, 1, 2, 0]

    async def ask(context, params):
        forms.append(params)
        field = params.requestedSchema["properties"]["choice"]
        return ElicitResult(action="accept", content={"choice": field["enum"][choices.pop(0)]})

    async with room_clients(root) as (lead, target, room, request, policy, host):
        log = root / "first.log"
        with launch(target, policy, log):
            denied = await request("refuse")
            assert await request("refuse") == denied
            notices = (await host("notifications"))["notifications"]
            assert len([n for n in notices if n.get("message_id") == denied["message_id"]]) == 1
            async with interactive(target, None) as noninteractive:
                await review(noninteractive, room, denied, error=True)
            async with interactive(target, ask) as agent:
                await review(agent, room, denied, thread="another", error=True)
                await review(agent, room, denied, decision="allow", error=True)
                await review(agent, str(uuid4()), denied, error=True)
                with pytest.raises(ClientError, match="eligible"):
                    await call(target.socket_path, target.binding_key, "worker_prompt", {
                        "room_id": room, "task_id": denied["task_id"], "proof": secrets.token_urlsafe(32),
                    }, {"kind": "codex", "id": "test-agent"})
                assert not forms
                assert await review(agent, room, denied) == "declined"
                form, = forms
                assert "alice" in form.message and "dsh" in form.message and room in form.message
                assert str(root / "test_workspace") in form.message and "\u202e" not in form.message
                assert form.requestedSchema["required"] == ["choice"]
                assert "default" not in form.requestedSchema["properties"]["choice"]
                assert not (root / "dsh/turns").exists()
                once = await request("once")
                assert await review(agent, room, once) == "reserved"
                assert await review(agent, room, once) == "already_reserved"
                reply = await wait_for_reply(lead, room, once, log)
                await tool(lead, "send_message", room_id=room, client_message_id="after-once",
                           mention_member_id=reply["sender_member_id"], text="follow-up marker")
                grant = await request("allow", "codex")
                assert await review(agent, room, grant) == "reserved"
                await wait_for_reply(lead, room, grant, log)
                assert len(forms) == 3
                assert len((root / "dsh/turns").read_text().splitlines()) == 3
                closed = await tool(lead, "get_task", room_id=room, task_id=denied["task_id"])
                assert closed["participant_member_ids"] == []
        # The CLI fixture allocates one ID per file. Keep the first command's history separate.
        (root / "codex/turns").rename(root / "first-codex")
        with launch(target, policy, root / "second.log"):
            async with interactive(target, ask) as agent:
                other = await request("different-kind", "dsh")
                assert await review(agent, room, other) == "declined"
                repeated = await request("again", "codex")
                await wait_for_reply(lead, room, repeated, root / "second.log")
                assert await review(agent, room, repeated) == "already_reserved"
                assert len(forms) == 4


def test_native_form_decline_once_and_scoped_consent():
    with short_socket_dir() as root:
        asyncio.run(approve_flow(root))


def test_different_account_cannot_request_or_prompt_via_a_plain_task():
    async def run(root):
        forms = []

        async def ask(context, params):
            forms.append(params)
            return ElicitResult(action="cancel")

        async with room_clients(root, same_account=False) as (lead, target, room, _, policy, host):
            with launch(target, policy, root / "target.log"):
                receiver = (await host("binding_status"))["bound_member"]["member_id"]
                await tool(lead, "request_worker", error="unauthorized", room_id=room,
                           receiver_member_id=receiver, client_task_id="no-request", harness="dsh",
                           title="Check", description="test task marker")
                assert not (await host("list_tasks", room_id=room))["tasks"]
                assert not (await host("read_messages", room_id=room))["messages"]
                foreign = await tool(lead, "create_task", room_id=room, client_task_id="handwritten",
                                     title=f"[ask:dsh@{receiver}] Check", description="test task marker")
                async with interactive(target, ask) as agent:
                    await review(agent, room, foreign, error=True)
                assert not forms and not (root / "dsh/turns").exists()
                row = await host("get_task", room_id=room, task_id=foreign["task_id"])
                assert row["participant_member_ids"] == []

    with short_socket_dir() as root:
        asyncio.run(run(root))


def test_request_wakes_existing_room_chat_before_showing_form():
    async def run(root):
        harness = FakeClaudeCode(root, "interactive")
        forms = []

        async def decline(context, params):
            forms.append(params)
            return ElicitResult(action="decline")

        async with harness.running(), room_clients(root, harness=harness) as clients:
            _, target, room, request, policy, _ = clients
            with launch(target, policy, root / "target.log"):
                async with interactive(target, decline, harness) as receiver:
                    task = await request("wake-existing-chat")
                    async with asyncio.timeout(15):
                        while not harness.received:
                            await asyncio.sleep(0.1)
                    prompt = harness.content(harness.received[0])
                    assert "teamup_review_worker_request" in prompt
                    assert task["task_id"] in prompt and room in prompt
                    assert not forms and not (root / "dsh/turns").exists()
                    assert await review(receiver, room, task) == "declined"
                    assert len(forms) == 1 and not (root / "dsh/turns").exists()

    with short_socket_dir() as root:
        asyncio.run(run(root))


@pytest.mark.parametrize("response", ["cancel", "invalid", "departure", "revoked"])
def test_racing_review_and_stale_approval(response):
    async def run(root):
        entered, proceed = asyncio.Event(), asyncio.Event()
        prompts = []

        async def ask(context, params):
            prompts.append(params)
            entered.set()
            await proceed.wait()
            if response == "cancel":
                return ElicitResult(action="cancel")
            value = params.requestedSchema["properties"]["choice"]["enum"][2]
            return ElicitResult(action="accept", content={"choice": "yes" if response == "invalid" else value})

        async with room_clients(root) as (lead, target, room, request, policy, host):
            with launch(target, policy, root / "target.log"):
                async with interactive(target, ask) as receiver, interactive(target, ask) as second:
                    task = await request("handle-once")
                    stale = response in ("departure", "revoked")
                    pending = asyncio.create_task(review(receiver, room, task, error=stale))
                    await asyncio.wait_for(entered.wait(), timeout=12)
                    try:
                        await review(second, room, task, error=True)
                        if response == "departure":
                            await tool(lead, "leave_room", room_id=room, client_request_id="withdraw")
                            await tool(lead, "join_room", room_id=room, client_request_id="new-membership")
                        if response == "revoked":
                            policy.unlink()
                    finally:
                        proceed.set()
                    assert await pending == (None if stale else "declined")
                    assert len(prompts) == 1 and not (root / "dsh/turns").exists()
                    current = await host("get_task", room_id=room, task_id=task["task_id"])
                    assert current["participant_member_ids"] == []
    with short_socket_dir() as root:
        asyncio.run(run(root))
