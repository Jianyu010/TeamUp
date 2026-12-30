"""An existing receiver session and a room leader, using real transports."""

import asyncio
import os
from contextlib import asynccontextmanager

import pytest
from mcp.types import ElicitResult
from teamup_client.ipc import call
from test_loop import (
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_managed_workers import harnesses
from test_remote_workers import owner, setup
from test_worker_approval import interactive, wait_for_reply

from tests._env import short_socket_dir

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


@asynccontextmanager
async def sessions(root, *, same_account=True):
    port = available_port()
    db = private_data_dir(root) / "server.db"
    source, target = setup(root, port, db, same_account)
    workspace = root / "workspace"
    workspace.mkdir()
    policy = root / "grant.json"
    kinds = harnesses(root)
    owner(target, kinds, "init-install", "teamup-workers")
    with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                 root / "server.log") as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        with source.daemon():
            async with source.agent() as lead:
                await tool(lead, "register", name="Remote Lead", description="Delegate reviews.")
                room = (await tool(lead, "create_room", name="Review", visibility="public",
                                   rules="Review only."))["room_id"]
                board = await tool(lead, "get_board", room_id=room)
                await tool(lead, "ack_board", room_id=room, version=board["version"])
                with target.daemon():
                    receiver = await call(target.socket_path, target.binding_key, "register",
                                          {"name": "Existing chat", "description": "Review locally."})
                    owner(target, kinds, "workers", "authorize", "--on-join", "--receiver", "target",
                          "test-agent", "--room", room, "--workspace", workspace, "--homes", root,
                          "--quota", "3", "--allow", "dsh", "codex", "--output", policy)

                async def offers():
                    return (await tool(lead, "list_worker_offers", room_id=room))["offers"]

                @asynccontextmanager
                async def chat(ask, log):
                    with process("teamup_client.main", "client/shared/src",
                                 ["serve", "--config", target.config_path, "--worker-policy", policy],
                                 log, home=target.config_path.parent) as child:
                        wait_for_start(lambda: client_is_ready(target.socket_path, child), child)
                        async with interactive(target, ask) as member:
                            async def act(operation, error=False, **params):
                                result = await member.call_tool(
                                    "teamup_" + operation, {"room_id": room, **params},
                                    meta={"threadId": "test-agent"},
                                )
                                assert result.isError == error, result.content
                                return result.structuredContent

                            yield act

                yield lead, chat, offers, room, receiver["member_id"], board


def test_foreign_leader_cannot_offer_or_invite_even_after_board_ack():
    async def run(root):
        forms = []

        async def ask(context, params):
            forms.append(params)
            return ElicitResult(action="cancel")

        async with (
            sessions(root, same_account=False) as (lead, chat, offers, room, target, board),
            chat(ask, root / "foreign.log") as act,
        ):
            await act("join_room", client_request_id="join")
            await act("get_board")
            await act("ack_board", version=board["version"])
            await act("share_workers", error=True)
            await tool(lead, "request_worker_access", error="unauthorized", room_id=room,
                       receiver_member_id=target, client_request_id="no-invite")
            assert not forms and not await offers()
            assert not (await act("read_messages"))["messages"]
            assert not (root / "codex/turns").exists()

    with short_socket_dir() as root:
        asyncio.run(run(root))


async def sharing_flow(root, when):
    workspace = root / "workspace"
    forms = []
    choices = ["dsh", "codex + dsh", "Stop sharing / 撤销授权"]
    if when != "join":
        choices.insert(0, None if when == "cancel" else "Skip / 暂不授权")

    async def ask(context, params):
        forms.append(params)
        options = params.requestedSchema["properties"]["choice"]["enum"]
        selected = choices.pop(0)
        if selected is None:
            return ElicitResult(action="cancel")
        assert selected in options and "claude-code" not in str(options)
        return ElicitResult(action="accept", content={"choice": selected})

    log = root / "receiver.log"
    async with (
        sessions(root) as (lead, chat, offers, room, target_id, board),
        chat(ask, log) as act,
    ):
        await act("join_room", client_request_id="join")
        await act("share_workers", error=True)
        assert not forms and not await offers()
        await act("get_board")
        await act("ack_board", version=board["version"])
        assert len(forms) == 1, log.read_text()
        assert "alice" in forms[0].message and str(workspace) in forms[0].message
        await act("ack_board", version=board["version"])
        await act("list_worker_offers", error=True)
        await act("share_workers", error=True, harnesses=["codex"])
        assert len(forms) == 1
        invite = {"room_id": room, "receiver_member_id": target_id, "client_request_id": "ask"}
        await act("request_worker_access", error=True, receiver_member_id=target_id,
                  client_request_id="forged")
        if when != "join":
            assert not await offers()
            if when == "invited":
                receipt = await tool(lead, "request_worker_access", **invite)
                assert receipt == await tool(lead, "request_worker_access", **invite)
                messages = (await act("read_messages"))["messages"]
                assert [m["message_id"] for m in messages] == [receipt["message_id"]]
                assert messages[0]["mention_member_id"] == target_id
            assert len(forms) == 1 and not await offers()
            assert not (await act("list_tasks"))["tasks"]
            assert (await act("share_workers"))["state"] == "shared"
        assert not (root / "dsh/turns").exists()
        offer, = await offers()
        assert offer["harnesses"] == ["dsh"] and offer["receiver_member_id"] == target_id
        assert offer["remaining"] == 3 and str(workspace) not in str(offer)
        dm = await tool(lead, "open_dm", member_id=target_id)
        message, = (await tool(lead, "read_dm", dm_id=dm["dm_id"]))["messages"]
        assert "dsh" in message["text"] and "codex" not in message["text"]
        assert room in message["text"] and str(workspace) not in message["text"]
        plan = {"room_id": room, "offer_id": offer["offer_id"], "client_task_id": "task",
                "title": "Review", "description": "test task marker"}
        await tool(lead, "launch_worker", error="invalid_request", harness="codex", **plan)
        # Hand-written tasks skip the leader tool, but never the target's checks.
        await tool(lead, "create_task", room_id=room, client_task_id="unshared",
                   title=f"[auto:codex@{offer['offer_id']}] Wrong tool", description="test task marker")
        await act("create_task", client_task_id="wrong-creator",
                  title=f"[auto:dsh@{offer['offer_id']}] Wrong member", description="test task marker")
        before = len(forms)
        task = await tool(lead, "launch_worker", **plan)
        assert task == await tool(lead, "launch_worker", **plan)
        await wait_for_reply(lead, room, task, log)
        assert len(forms) == before and (root / "dsh/turns").is_file()
        await act("share_workers")
        changed, = await offers()
        assert changed["harnesses"] == ["codex", "dsh"] and changed["remaining"] == 2
        assert changed["offer_id"] != offer["offer_id"]
        plan["client_task_id"] = "stale"
        await tool(lead, "launch_worker", error="conflict", **plan)
        plan["offer_id"] = changed["offer_id"]
        await tool(lead, "launch_worker", error="invalid_request", **plan)
        assert (await act("share_workers"))["state"] == "private"
        assert not await offers()
        await tool(lead, "launch_worker", error="conflict", harness="codex", **plan)
        assert not (root / "codex/turns").exists() and not choices


@pytest.mark.parametrize("when", ["join", "later", "invited", "cancel"])
def test_share_launch_change_and_withdraw(when):
    with short_socket_dir() as root:
        asyncio.run(sharing_flow(root, when))


async def restart_flow(root):
    forms = []

    async def ask(context, params):
        forms.append(params)
        return ElicitResult(action="accept", content={"choice": "codex"})

    async with sessions(root) as (lead, chat, offers, room, target, board):
        async with chat(ask, root / "first.log") as act:
            await act("join_room", client_request_id="join")
            await act("get_board")
            await act("ack_board", version=board["version"])
            offer, = await offers()
        log = root / "restart.log"
        async with chat(ask, log) as act:
            async with asyncio.timeout(10):
                while '"ready"' not in log.read_text():
                    await asyncio.sleep(0.1)
            await act("get_board")
            await act("ack_board", version=board["version"])
            renewed, = await offers()
            assert len(forms) == 1 and renewed["offer_id"] == offer["offer_id"]
            dm = await tool(lead, "open_dm", member_id=target)
            assert len((await tool(lead, "read_dm", dm_id=dm["dm_id"]))["messages"]) == 1
            task = await tool(lead, "launch_worker", room_id=room, offer_id=offer["offer_id"],
                              client_task_id="post-restart", title="Inspect", description="test task marker")
            await wait_for_reply(lead, room, task, log)
            assert len(forms) == 1 and (root / "codex/turns").is_file()
            (root / "grant.json").unlink()
            async with asyncio.timeout(10):
                while await offers():
                    await asyncio.sleep(0.2)
            await act("share_workers", error=True)
            assert len(forms) == 1


def test_restart_keeps_choice_until_owner_revokes():
    with short_socket_dir() as root:
        asyncio.run(restart_flow(root))
