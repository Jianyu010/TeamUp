"""Joining without a question, step 1 (#983, #957): docs/modules/joining.md at
8e5665278851fac2c93afa8db822b5c02d8a430e, the rows J8, J10 and J17 of "Use cases / Joining", and
the case J20 of the decision on #983 (helper agents in Codex).

One profile, a real Server behind a relay, and starts of its Client with the released v0.5.3 and
with this checkout. The waiting sessions of J8 and J10 are made by the older Client, so the rows
are about an update. J20 runs Codex's own teamup-mcp process, because the mark of a helper agent
is in the metadata of its call.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client.ipc import ClientError
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import relayed
from test_member_origin_released_clients import PROFILE, Device, install

from tests._env import minimal_env, short_socket_dir
from tests._old_release import RELEASES, client_paths, unpack
from tests._source import MCP_PYTHONPATH

CHATS = "codex@mac"
NEXT_STEP = "Next step: let the chat that started you make this TeamUp call."


@pytest.fixture
def device(tmp_path):
    """One signed-in profile with an ordinary installation and a Server behind a relay."""
    older = client_paths(unpack(RELEASES["v0.5.3"], tmp_path / "release"))
    with short_socket_dir() as root:
        relay_port, server_port = available_port(), available_port()
        dev = Developer(root, "alice", relay_port)
        db = private_data_dir(root) / "server.db"
        seed_accounts(db, dev)
        device = Device(dev, relay_port, [])
        device.configure(installs=[install(CHATS)])
        device.older = older
        with process(
            "teamup_server.main", "server/src", ["--db", db, "--port", server_port], root / "server.log"
        ) as server:
            wait_for_start(lambda: tcp_is_ready(server_port), server)
            with relayed(server_port, relay_port):
                yield device


def states(device):
    """What `teamup-client sessions` prints: the state of every session."""
    result = device.command()
    assert result.returncode == 0, result.stderr
    return {row["session_key"]: row["state"] for row in json.loads(result.stdout)["sessions"]}


def test_a_session_that_was_waiting_before_the_update_joins_with_its_own_next_call(device):
    """J8: A session was waiting before the update: it still waits after the start, and joins
    with its own next call."""
    waiting = (CHATS, str(uuid4()))
    device.sources = device.older
    with device.client():  # before the update: the session waits
        with pytest.raises(ClientError) as refused:
            device.ask(waiting, "register", **PROFILE)
        assert refused.value.code == "session_pending", refused.value
    device.sources = []
    with device.client():  # the update itself does nothing
        assert states(device)[waiting[1]] == "pending"
        assert device.ask(waiting, "register", **PROFILE)["member_id"]  # its own next call


def test_a_waiting_chat_ends_as_rejected_in_either_order_of_arrival(device):
    """J10: The person rejects a waiting chat at the same moment as its next call: it ends as
    rejected, in either order of arrival. Holds today."""
    for order in ("rejection first", "call first"):
        waiting = (CHATS, str(uuid4()))
        device.sources = device.older
        with device.client():  # the session waits before the update
            with pytest.raises(ClientError) as refused:
                device.ask(waiting, "list_rooms")
            assert refused.value.code == "session_pending", refused.value
        device.sources = []
        with device.client():
            if order == "rejection first":
                device.owner(
                    "decide_session", harness_instance_id=CHATS, session_key=waiting[1], state="rejected")
                with pytest.raises(ClientError) as refused:
                    device.ask(waiting, "register", **PROFILE)
                assert refused.value.code == "unauthorized", refused.value
            else:
                # The next call comes first. Today it is still refused, because nothing lets a
                # waiting chat in; after step 1 it lets the chat in. Either way the rejection
                # that follows decides.
                with contextlib.suppress(ClientError):
                    device.ask(waiting, "register", **PROFILE)
                device.owner(
                    "decide_session", harness_instance_id=CHATS, session_key=waiting[1], state="rejected")
            assert states(device)[waiting[1]] == "rejected", order
            with pytest.raises(ClientError) as refused:
                device.ask(waiting, "list_rooms")
            assert refused.value.code == "unauthorized", refused.value


def test_a_session_that_joined_by_itself_works_in_an_older_client_and_a_new_one_waits(device):
    """J17: A session that joined by itself, then an older Client with the same data: the session
    works. A new one waits. After the update it joins."""
    joined, fresh = (CHATS, str(uuid4())), (CHATS, str(uuid4()))
    with device.client():  # this checkout: the chat joins by itself
        member = device.ask(joined, "register", **PROFILE)["member_id"]
    device.sources = device.older
    with device.client():  # the older Client with the same data
        assert device.ask(joined, "list_rooms")["rooms"] == []
        status = device.ask(joined, "binding_status")
        assert status["state"] == "bound" and status["bound_member"]["member_id"] == member
        with pytest.raises(ClientError) as refused:
            device.ask(fresh, "register", **PROFILE)
        assert refused.value.code == "session_pending", refused.value
    device.sources = []
    with device.client():  # after the update
        assert device.ask(fresh, "register", **PROFILE)["member_id"]


@asynccontextmanager
async def codex(device):
    """Codex's own teamup-mcp process against the Client of the device."""
    config = json.loads(device.dev.config_path.read_text())
    key, = (item["binding_key"] for item in config["installs"] if item["harness_instance_id"] == CHATS)
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "teamup_mcp.main", "--identity-source", "codex"],
        env=minimal_env({"PYTHONPATH": MCP_PYTHONPATH, "TEAMUP_SOCKET": str(device.dev.socket_path),
                         "TEAMUP_BINDING_KEY": key}, home=device.dev.config_path.parent),
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        yield session


def helper_meta(session, kind):
    """What the call of a Codex helper agent carries: its own thread, and the turn metadata of
    Codex with the kind of the helper (#983, the form of the metadata)."""
    return {"threadId": session,
            "x-codex-turn-metadata": {"subagent_kind": kind, "parent_thread_id": str(uuid4())}}


def test_a_codex_helper_is_refused_before_a_session_is_recorded(device):
    """J20 (the decision on #983): A Codex call that carries `subagent_kind` is refused with
    `invalid_request` and no session is recorded, whatever the value. The same call without the
    field joins. A helper that the person approved earlier keeps working."""
    async def helpers_and_a_chat():
        for kind in ("thread_spawn", "review"):
            helper = str(uuid4())
            async with codex(device) as agent:
                answer = await agent.call_tool("teamup_register", PROFILE, meta=helper_meta(helper, kind))
            assert answer.isError, f"the helper's call was answered: {answer.content[0].text}"
            lines = answer.content[0].text.strip().splitlines()
            assert lines[0].startswith("invalid_request"), lines
            assert lines[-1] == NEXT_STEP, lines
            assert helper not in states(device), f"a session was recorded for {kind}"
        chat = str(uuid4())
        async with codex(device) as agent:
            answer = await agent.call_tool("teamup_register", PROFILE, meta={"threadId": chat})
        assert not answer.isError, answer.content[0].text
        assert answer.structuredContent["member_id"]

    with device.client():  # this checkout
        asyncio.run(helpers_and_a_chat())
    approved = str(uuid4())
    device.sources = device.older
    with device.client():  # before the update the helper waits, and the person approves it
        with pytest.raises(ClientError) as refused:
            device.ask((CHATS, approved), "register", **PROFILE)
        assert refused.value.code == "session_pending", refused.value
        device.owner("decide_session", harness_instance_id=CHATS, session_key=approved, state="approved")
    device.sources = []

    async def the_approved_helper():
        async with codex(device) as agent:
            answer = await agent.call_tool("teamup_register", PROFILE, meta=helper_meta(approved, "thread_spawn"))
        assert not answer.isError, answer.content[0].text

    with device.client():  # after the update
        asyncio.run(the_approved_helper())
