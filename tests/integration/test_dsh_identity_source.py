"""The DSH chat identity of one teamup-mcp process (#957).

docs/modules/dsh-chat-identity.md: where the ID comes from, what a missing, a
conflicting, a pinned and a retired ID are answered with, and what stays as it
is for an existing setup. Real Server, Client daemon and teamup-mcp processes.
The same rules behind a real DSH host are in test_dsh_chat_identity.py.
"""

import asyncio
import json
import os
import secrets
import sys
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_loop import (
    ROOT,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import InstallDeveloper

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env
from tests._source import MCP_PYTHONPATH

PIN = "TEAMUP_DSH_SESSION"
NATIVE = "DSH_SESSION_ID"
REGISTER = {"name": "Reviewer", "description": "Reviews changes."}
NO_CHAT_ID = "DSH supplied no chat ID. Use the per-chat TeamUp entry from TeamUp's DSH plugin."
CALLS = {"register": REGISTER, "binding_status": {}, "release_binding": {}, "list_rooms": {}}


def with_client(directory, scenario, *, signed_in=True):
    """Run ``scenario(developer)`` with a Server and a Client whose sessions are per chat.

    Without an account sign-in the profile only has the old shared key, and each chat waits for the owner.
    """
    port = available_port()
    developer = InstallDeveloper(directory, "alice", port)
    keys = {}
    if signed_in:
        seed_accounts(private_data_dir(directory) / "server.db", developer)
    else:
        keys["alice"] = developer.enrollment_key
    with process(
        "teamup_server.main",
        "server/src",
        ["--db", private_data_dir(directory) / "server.db", "--port", port],
        directory / "server.log",
        {"TEAMUP_ENROLLMENT_KEYS": json.dumps(keys)},
    ) as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        with developer.daemon():
            asyncio.run(scenario(developer))


def peer(developer, env, source="dsh"):
    return developer.agent({"TEAMUP_BINDING_KEY": developer.install_key, **env}, identity_source=source)


async def refusals(session):
    """What each of the calls is refused with."""
    texts = {}
    for name, arguments in CALLS.items():
        result = await session.call_tool(f"teamup_{name}", arguments)
        assert result.isError, name
        texts[name] = result.content[0].text
    return texts


def assert_nothing_was_asked(developer):
    assert developer.sessions() == {}
    assert developer.desktop_notices() == []


@pytest.mark.parametrize(
    "env",
    [{}, {PIN: ""}, {NATIVE: "a-chat-nobody-vouches-for"}],
    ids=["absent", "empty", "only-dsh-session-id"],
)
def test_a_missing_chat_id_is_refused_with_its_cause_and_the_way_forward(socket_dir, env):
    async def scenario(developer):
        async with peer(developer, env) as session:
            for name, text in (await refusals(session)).items():
                assert text.startswith("invalid_request: "), (name, text)
                assert "DSH" in text and "chat ID" in text, (name, text)
                assert "per-chat" in text and "plugin" in text, (name, text)
        assert_nothing_was_asked(developer)

    # An installation that asks its owner first shows that no approval is requested either.
    with_client(socket_dir, scenario, signed_in=False)


@pytest.mark.parametrize("source", ["dsh", None], ids=["per-chat", "autodetected"])
def test_a_pin_of_only_spaces_is_a_missing_chat_id_and_selects_no_live_chat(socket_dir, source):
    """#1051: the same answer in both modes, also where DSH names a chat that has a member."""
    live = str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: live}) as session:
            member = await tool(session, "register", **REGISTER)
        before = developer.sessions()
        async with peer(developer, {PIN: "   ", NATIVE: live}, source=source) as session:
            for name, text in (await refusals(session)).items():
                assert text == f"invalid_request: {NO_CHAT_ID}", name
                assert member["member_id"] not in text and live not in text, name
        assert developer.sessions() == before

    with_client(socket_dir, scenario)


def test_two_chat_ids_that_disagree_are_refused_and_neither_wins(socket_dir):
    first, second = str(uuid4()), str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: first, NATIVE: second}, source=None) as session:
            for name, text in (await refusals(session)).items():
                assert text.startswith("invalid_request: "), (name, text)
                assert PIN in text and NATIVE in text, (name, text)
        # IDs are compared exactly, so a difference in case is a disagreement too.
        async with peer(developer, {PIN: "chat-a", NATIVE: "Chat-A"}, source=None) as session:
            for name, text in (await refusals(session)).items():
                assert text.startswith("invalid_request: "), (name, text)
        assert_nothing_was_asked(developer)

    with_client(socket_dir, scenario, signed_in=False)


def test_the_dsh_mode_reads_its_one_source_and_no_other_harness(socket_dir):
    chat = str(uuid4())
    others = {
        NATIVE: str(uuid4()),
        "TEAMUP_KIMI_CONVERSATION": "a-kimi-conversation",
        "ANTIGRAVITY_CONVERSATION_ID": str(uuid4()),
        "CLAUDE_CODE_SESSION_ID": "a-claude-code-session",
    }

    async def scenario(developer):
        async with peer(developer, {PIN: chat, **others}) as session:
            member = await tool(session, "register", **REGISTER)
            status = await tool(session, "binding_status")
        assert status["session"]["session_key"] == chat
        assert status["session"]["harness"] == "dsh"
        assert status["bound_member"]["member_id"] == member["member_id"]
        assert set(developer.sessions()) == {chat}

    with_client(socket_dir, scenario)


def test_chat_ids_that_differ_only_in_case_are_two_chats(socket_dir):
    async def scenario(developer):
        members = {}
        for chat in ("chat-a", "Chat-A"):
            async with peer(developer, {PIN: chat}) as session:
                members[chat] = (await tool(session, "register", **REGISTER))["member_id"]
        assert members["chat-a"] != members["Chat-A"]
        assert set(developer.sessions()) == set(members)

    with_client(socket_dir, scenario)


def test_a_chat_id_in_tool_arguments_selects_nothing(socket_dir):
    chat, other = str(uuid4()), str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: other}) as session:
            stranger = await tool(session, "register", name="Other", description="Another chat.")
        async with peer(developer, {PIN: chat}) as session:
            member = await tool(session, "register", **REGISTER)
            before = developer.sessions()
            for name in ("session_id", "session_key", "chat_id", "session", PIN, NATIVE):
                for value in (other, {"kind": "dsh", "id": other}):
                    result = await session.call_tool("teamup_binding_status", {name: value})
                    # Refused as an unknown argument or answered for the calling chat.
                    assert stranger["member_id"] not in str(result), name
                    if not result.isError:
                        assert result.structuredContent["session"]["session_key"] == chat, name
            authorized = await session.call_tool(
                "teamup_binding_status", {"teamup_authorization": secrets.token_urlsafe(32)}
            )
            assert authorized.isError
            assert authorized.content[0].text.startswith("invalid_request: ")
            status = await tool(session, "binding_status")
            assert status["bound_member"]["member_id"] == member["member_id"]
            assert developer.sessions() == before

            for listed in (await session.list_tools()).tools:
                for parameter in listed.inputSchema.get("properties", {}):
                    assert parameter != "teamup_authorization", listed.name
                    assert not {"session", "chat", "conversation"} & set(parameter.split("_")), (
                        f"{listed.name} takes {parameter}"
                    )

    with_client(socket_dir, scenario)


def test_a_retired_chat_is_told_to_start_a_new_chat(socket_dir):
    chat, fresh = str(uuid4()), str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: chat}) as session:
            old = await tool(session, "register", **REGISTER)
            await tool(session, "retire_identity")
        # The answer does not depend on the process that retired the identity.
        async with peer(developer, {PIN: chat}) as session:
            for name, text in (await refusals(session)).items():
                assert text.startswith("member_retired: "), (name, text)
                assert "this chat's teamup identity" in text.lower(), (name, text)
                assert "start a new chat" in text.lower(), (name, text)
                # The plugin sets this variable itself; it is no pin and no cause.
                assert PIN not in text and "pins" not in text, (name, text)
        async with peer(developer, {PIN: fresh}) as session:
            assert (await tool(session, "register", **REGISTER))["member_id"] != old["member_id"]

    with_client(socket_dir, scenario)


def assert_names_the_retired_pin(text, chat):
    assert text.startswith("member_retired: "), text
    assert f"pins DSH chat {chat} with {PIN}" in text, text
    assert "retired" in text.removeprefix("member_retired: "), text
    lowered = text.lower()
    assert "the pin is the cause" in lowered and "every chat" in lowered, text
    assert "reloading mcp changes nothing" in lowered, text
    assert "cannot be reused" in lowered, text
    assert "per chat" in lowered and "plugin" in lowered, text
    # A new chat reaches the same pin.
    for advice in ("new chat", "fresh chat", "another chat", "different chat"):
        assert advice not in lowered, text


def test_a_shared_entry_with_a_retired_pin_names_the_pin(socket_dir):
    chat = str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: chat}, source=None) as shared:
            await tool(shared, "register", **REGISTER)
            await tool(shared, "retire_identity")
            for text in (await refusals(shared)).values():
                assert_names_the_retired_pin(text, chat)
        before = developer.sessions()
        # Reloading MCP starts the same entry again.
        async with peer(developer, {PIN: chat}, source=None) as reloaded:
            for text in (await refusals(reloaded)).values():
                assert_names_the_retired_pin(text, chat)
        assert developer.sessions() == before

    with_client(socket_dir, scenario)


def notices(result, chat):
    """The text blocks that name the pin."""
    return [
        item.text for item in result.content
        if f"pins DSH chat {chat} with {PIN}" in item.text and "every chat" in item.text.lower()
    ]


def test_a_shared_entry_with_a_live_pin_keeps_working_and_says_so(socket_dir):
    chat = str(uuid4())

    async def scenario(developer):
        async with peer(developer, {PIN: chat}, source=None) as shared:
            registered = await shared.call_tool("teamup_register", REGISTER)
            status = await shared.call_tool("teamup_binding_status", {})
            rooms = await shared.call_tool("teamup_list_rooms", {})
            assert not registered.isError and not status.isError and not rooms.isError
            member = registered.structuredContent["member_id"]
            assert status.structuredContent["session"]["session_key"] == chat
            assert status.structuredContent["bound_member"]["member_id"] == member
            for result in (registered, status):
                assert len(notices(result, chat)) == 1, result.content
                # The notice only adds text: the first block is the unchanged result.
                assert json.loads(result.content[0].text) == result.structuredContent
            assert all(PIN not in item.text for item in rooms.content)

        # The per-chat process of the same chat has the same member and no notice.
        async with peer(developer, {PIN: chat}) as own:
            for name in ("register", "binding_status"):
                result = await own.call_tool(f"teamup_{name}", CALLS[name])
                assert not result.isError
                assert all(PIN not in item.text for item in result.content)
            assert (await tool(own, "register", **REGISTER))["member_id"] == member

    with_client(socket_dir, scenario)


# teamup-mcp with a Client that accepts every request. A successful release needs a Server
# account, which has nothing to do with the notice.
SCRIPTED_CLIENT = """
import sys
from teamup_mcp import main

async def call(socket, key, method, params, *rest, session=None, **options):
    return {} if method == "mention_status" else {"state": "answered", "session": session}

main.call = call
main.main(sys.argv[1:])
"""


def test_the_live_pin_notice_is_on_exactly_three_tools():
    chat = str(uuid4())

    async def exercise(source):
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-c", SCRIPTED_CLIENT, *(["--identity-source", source] if source else [])],
            env={
                "PYTHONPATH": MCP_PYTHONPATH,
                "TEAMUP_SOCKET": "unused.sock",
                "TEAMUP_BINDING_KEY": secrets.token_urlsafe(32),
                PIN: chat,
            },
        )
        async with stdio_client(launch) as streams, ClientSession(*streams) as session:
            await session.initialize()
            found = set()
            for name in ("register", "binding_status", "release_binding", "list_rooms", "retire_identity"):
                result = await session.call_tool(f"teamup_{name}", CALLS.get(name, {}))
                assert not result.isError
                assert result.structuredContent == {
                    "state": "answered", "session": {"kind": "dsh", "id": chat},
                }
                texts = notices(result, chat)
                assert len(texts) <= 1
                if texts:
                    found.add(name)
            return found

    assert asyncio.run(exercise(None)) == {"register", "binding_status", "release_binding"}
    assert asyncio.run(exercise("dsh")) == set()


@pytest.mark.parametrize(
    "variables", [(PIN,), (NATIVE,), (PIN, NATIVE)], ids=["pin", "native", "agreeing"]
)
def test_an_existing_setup_keeps_its_chat(socket_dir, variables):
    chat = str(uuid4())

    async def scenario(developer):
        async with peer(developer, dict.fromkeys(variables, chat), source=None) as session:
            member = await tool(session, "register", **REGISTER)
            status = await tool(session, "binding_status")
            assert status["session"]["session_key"] == chat
            assert status["session"]["harness"] == "dsh"
            assert status["bound_member"]["member_id"] == member["member_id"]
            assert (await tool(session, "list_rooms"))["rooms"] == []
        assert set(developer.sessions()) == {chat}

    with_client(socket_dir, scenario)


def test_an_owner_approves_the_chat_that_the_answer_names(socket_dir):
    chats = [str(uuid4()), str(uuid4())]

    async def scenario(developer):
        for chat in chats:
            async with peer(developer, {PIN: chat}) as session:
                result = await session.call_tool("teamup_register", REGISTER)
                assert result.isError
                text = result.content[0].text
                assert text.startswith("session_pending: ") and chat in text
        listed = developer.sessions()
        assert {key: row["state"] for key, row in listed.items()} == dict.fromkeys(chats, "pending")
        developer.owner(
            "sessions", "--config", str(developer.config_path), "approve", "claude-code@mac", chats[0]
        )
        async with peer(developer, {PIN: chats[0]}) as session:
            await tool(session, "register", **REGISTER)
        async with peer(developer, {PIN: chats[1]}) as session:
            await tool(session, "register", error="session_pending", **REGISTER)

    with_client(socket_dir, scenario, signed_in=False)


def test_the_process_ends_when_its_connection_closes(socket_dir):
    async def scenario(developer):
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "teamup_mcp.main", "--identity-source", "dsh",
            cwd=ROOT,
            env=minimal_env({
                "PYTHONPATH": MCP_PYTHONPATH,
                "TEAMUP_SOCKET": str(developer.socket_path),
                "TEAMUP_BINDING_KEY": developer.install_key,
                PIN: str(uuid4()),
            }),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            child.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            }).encode() + b"\n")
            line = await asyncio.wait_for(child.stdout.readline(), allow(PROCESS_START_TIMEOUT))
            assert line, "The process ended before it answered"
            answer = json.loads(line)
            assert answer["id"] == 1 and "result" in answer
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), allow(PROCESS_START_TIMEOUT)) == 0
        finally:
            if child.returncode is None:
                child.kill()
            await child.wait()

    with_client(socket_dir, scenario)


def test_the_connection_comes_from_a_private_profile(socket_dir):
    chat = str(uuid4())

    async def scenario(developer):
        profile = developer.config_path.with_name("dsh-profile.json")
        profile.touch(mode=0o600)
        profile.write_text(json.dumps({
            "socket_path": str(developer.socket_path), "binding_key": developer.install_key,
        }))
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-m", "teamup_mcp.main", "--identity-source", "dsh"],
            env={"PYTHONPATH": MCP_PYTHONPATH, "TEAMUP_PROFILE": str(profile), PIN: chat},
        )
        async with stdio_client(launch) as streams, ClientSession(*streams) as session:
            await session.initialize()
            await tool(session, "register", **REGISTER)
            if os.name != "nt":  # Windows protects the file through its ACL, not a mode.
                assert profile.stat().st_mode & 0o777 == 0o600
        assert set(developer.sessions()) == {chat}

    with_client(socket_dir, scenario)
