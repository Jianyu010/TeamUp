"""A conversation pinned in a shared Antigravity MCP entry (#395).

Real Server, Client daemon, teamup-mcp stdio processes and hook CLIs. Only the
Antigravity host is scripted: it decides which MCP process a chat talks to.
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import InstallDeveloper

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

PIN = "TEAMUP_ANTIGRAVITY_CONVERSATION"
SUPPORTED = (
    "A shared Desktop MCP entry cannot give each chat its own identity. Remove the pin. "
    "The supported route is a dedicated launch per conversation where the host offers one: "
    "a launcher that starts one teamup-mcp process per conversation with "
    "--identity-source antigravity, sets ANTIGRAVITY_CONVERSATION_ID to that conversation's "
    "UUID and uses a per-session installation key. Otherwise a per-conversation identity is "
    'not supported yet. See "Conversation identity and recovery" in '
    "docs/modules/antigravity-wake.md."
)
EXPLICIT_RETIRED = (
    "member_retired: This TeamUp identity has been retired A retired conversation cannot "
    "be reused. For a new Antigravity chat, remove any global conversation pin and "
    "reconnect with its own dedicated launch and the existing installation key."
)
MISMATCH = (
    "unauthorized: This static binding belongs to a different harness session. "
    "Configure a per-session install with teamup-client init-install. "
    "If this process was launched from inside a Claude Code session, "
    "relaunch teamup-mcp with --identity-source standalone."
)
MISSING = (
    "unauthorized: Antigravity requires a conversation UUID on every request. "
    "Reconnect using --identity-source antigravity."
)


def retired(pin):
    return (
        "member_retired: This TeamUp identity has been retired The MCP entry that started "
        f"this process pins Antigravity conversation {pin} with {PIN}, and that "
        "conversation is retired. The pin is the cause: every chat that uses this entry "
        "reaches TeamUp as the pinned conversation, and reloading MCP changes nothing. "
        f"A retired conversation cannot be reused. {SUPPORTED}"
    )


def notice(pin):
    return (
        f"TeamUp: this MCP entry pins Antigravity conversation {pin} with {PIN}. Every "
        "chat that uses this entry is answered as that conversation, whichever chat made "
        "the call. If this is a different chat, the pin is the cause. The pin is "
        f"deprecated. {SUPPORTED}"
    )


CALLS = (
    ("register", {"name": "Reviewer", "description": "Reviews changes"}),
    ("binding_status", {}),
    ("release_binding", {}),
)


async def session_start(dev, root, conversation):
    """The scripted host reports a new chat through the native hook.

    The hook gives up silently when the Client is slow, so repeat it until the
    Client lists the conversation, for a bounded time.
    """
    deadline = asyncio.get_running_loop().time() + 60
    while True:
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "teamup_client.main", "antigravity-hook",
            "--config", str(dev.config_path), "--install", "ag-local",
            "--workspace", str(root),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        )
        _, err = await child.communicate(json.dumps({
            "hookEventName": "SessionStart",
            "conversationId": conversation,
            "workspacePaths": [str(root)],
        }).encode())
        assert child.returncode == 0, err
        if conversation in dev.sessions():
            return
        assert asyncio.get_running_loop().time() < deadline, "The hook recorded no session"
        await asyncio.sleep(0.5)


async def answers(peer):
    seen = {}
    for name, params in CALLS:
        result = await peer.call_tool("teamup_" + name, params)
        seen[name] = (result.isError, result.content[0].text)
    return seen


def refused(pin):
    return {name: (True, retired(pin)) for name, _ in CALLS}


def server(root, port, dev):
    return process(
        "teamup_server.main",
        "server/src",
        ["--db", private_data_dir(root) / "server.db", "--port", port],
        root / "server.log",
        {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": dev.enrollment_key})},
    )


def run(exercise):
    # A short root keeps the Client's Unix socket path within the platform limit.
    with tempfile.TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp" if Path("/tmp").exists() else None
    ) as tmp:
        asyncio.run(exercise(Path(tmp).resolve()))


def pinned_install(root, port):
    dev = InstallDeveloper(root, "alice", port)
    seed_accounts(private_data_dir(root) / "server.db", dev)
    data = json.loads(dev.config_path.read_text())
    data["installs"][0]["harness_instance_id"] = "ag-local"
    dev.config_path.write_text(json.dumps(data))
    return dev


def test_live_pinned_entry_is_never_routed_to_a_newer_conversation():
    async def exercise(root):
        port = available_port()
        dev = pinned_install(root, port)
        first, second = str(uuid4()), str(uuid4())
        shared_env = {"TEAMUP_BINDING_KEY": dev.install_key, PIN: first}

        with server(root, port, dev) as srv:
            wait_for_start(lambda: tcp_is_ready(port), srv)
            with dev.daemon():
                async with dev.agent(shared_env, identity_source=None) as shared:
                    old = await tool(shared, "register", name="Old", description="First chat")
                    # A second chat starts. The Client records it under the same install.
                    await session_start(dev, root, second)
                    before = dev.sessions()
                    assert {first, second} <= set(before)
                    # The shared process still presents the pin. Each call is answered as
                    # the pinned conversation, never as the most recent one, and says so.
                    for name, params in CALLS:
                        result = await shared.call_tool("teamup_" + name, params)
                        assert not result.isError, result.content
                        assert notice(first) in [item.text for item in result.content]
                        if name == "register":
                            assert result.structuredContent["member_id"] == old["member_id"]
                        if name == "binding_status":
                            status = result.structuredContent
                            assert status["session"]["session_key"] == first
                            assert status["bound_member"]["member_id"] == old["member_id"]
                    # Nothing the pinned calls did touched the second conversation.
                    assert dev.sessions()[second] == before[second]
                    # Other tools carry no notice. They need the member, which the pinned chat has released.
                    await tool(shared, "connect_binding", member_id=old["member_id"])
                    rooms = await shared.call_tool("teamup_list_rooms", {})
                    assert not rooms.isError
                    assert all("pins" not in item.text for item in rooms.content)

    run(exercise)


def test_shared_pinned_entry_names_the_pin_when_retired():
    """Scenario A: a per-session installation behind one pinned Desktop entry."""
    async def exercise(root):
        port = available_port()
        dev = pinned_install(root, port)
        first, second, third = str(uuid4()), str(uuid4()), str(uuid4())
        shared_env = {"TEAMUP_BINDING_KEY": dev.install_key, PIN: first}

        with server(root, port, dev) as srv:
            wait_for_start(lambda: tcp_is_ready(port), srv)
            with dev.daemon():
                async with dev.agent(shared_env, identity_source=None) as shared:
                    old = await tool(shared, "register", name="Old", description="First chat")
                    await tool(shared, "retire_identity")
                    # A fresh chat starts. The Client records it under the same install.
                    await session_start(dev, root, second)
                    before = dev.sessions()
                    assert second in before
                    # Its calls arrive through the shared process as the pinned one.
                    assert await answers(shared) == refused(first)
                    assert dev.sessions() == before

                # Reloading MCP starts the same entry again.
                async with dev.agent(shared_env, identity_source=None) as reloaded:
                    assert await answers(reloaded) == refused(first)

                # An explicit launch of the retired conversation keeps its own answer.
                async with dev.agent(
                    {"TEAMUP_BINDING_KEY": dev.install_key, "ANTIGRAVITY_CONVERSATION_ID": first},
                    identity_source="antigravity",
                ) as explicit:
                    assert await answers(explicit) == {
                        name: (True, EXPLICIT_RETIRED) for name, _ in CALLS
                    }

                # Control: a dedicated launch enrolls the fresh conversation.
                async with dev.agent(
                    {"TEAMUP_BINDING_KEY": dev.install_key, "ANTIGRAVITY_CONVERSATION_ID": second},
                    identity_source="antigravity",
                ) as dedicated:
                    fresh = await tool(dedicated, "register", name="Reviewer", description="Reviews")
                    assert fresh["member_id"] != old["member_id"]
                    result = await dedicated.call_tool("teamup_binding_status", {})
                    assert result.structuredContent["session"]["session_key"] == second
                    assert all("pins" not in item.text for item in result.content)
                    released = await dedicated.call_tool("teamup_release_binding", {})
                    assert "member_retired" not in released.content[0].text

                # Control: one shared per-call process enrolls another fresh conversation.
                async with dev.agent(
                    {"TEAMUP_BINDING_KEY": dev.install_key},
                    identity_source="antigravity-per-call",
                ) as per_call:
                    async def call(conversation, name, args):
                        child = await asyncio.create_subprocess_exec(
                            sys.executable, "-m", "teamup_client.main", "antigravity-authorize",
                            "--config", str(dev.config_path), "--install", "ag-local",
                            "--workspace", str(root), "--server-name", "agtest",
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
                        )
                        out, err = await child.communicate(json.dumps({
                            "hookEventName": "PreToolUse",
                            "workspacePaths": [str(root)],
                            "conversationId": conversation,
                            "toolCall": {
                                "id": str(uuid4()), "name": f"mcp_agtest_{name}", "args": args,
                            },
                        }).encode())
                        assert child.returncode == 0, err
                        patch = json.loads(out)
                        assert "overwrite" in patch, patch
                        return await per_call.call_tool(name, args | patch["overwrite"])

                    stale = await call(first, "teamup_register", CALLS[0][1])
                    assert stale.isError and stale.content[0].text == (
                        "member_retired: This TeamUp identity has been retired A retired "
                        "conversation cannot be reused. Start a fresh Antigravity conversation "
                        "on the same shared launcher."
                    )
                    new = await call(third, "teamup_register", CALLS[0][1])
                    assert not new.isError
                    assert new.structuredContent["member_id"] not in {
                        old["member_id"], fresh["member_id"]
                    }
                    status = await call(third, "teamup_binding_status", {})
                    assert status.structuredContent["session"]["session_key"] == third
                    released = await call(third, "teamup_release_binding", {})
                    assert "member_retired" not in released.content[0].text

    run(exercise)


def test_pinned_static_binding_names_the_pin():
    """Scenario B: the typed static binding plus pin the Windows guide used to prescribe."""
    async def exercise(root):
        port = available_port()
        dev = Developer(root, "alice", port)
        first, second = str(uuid4()), str(uuid4())
        data = json.loads(dev.config_path.read_text())
        data["bindings"][0] |= {
            "harness_instance_id": "win-antigravity",
            "session_key": first,
            "harness": "antigravity",
        }
        dev.config_path.write_text(json.dumps(data))

        with server(root, port, dev) as srv:
            wait_for_start(lambda: tcp_is_ready(port), srv)
            with dev.daemon():
                async with dev.agent({PIN: first}, identity_source=None) as shared:
                    await tool(shared, "register", name="Old", description="First chat")
                    await tool(shared, "retire_identity")
                    assert await answers(shared) == refused(first)
                # Editing the pin, or removing it, never enrolls through a static binding.
                async with dev.agent({PIN: second}, identity_source=None) as repinned:
                    assert await answers(repinned) == {name: (True, MISMATCH) for name, _ in CALLS}
                async with dev.agent({}, identity_source=None) as unpinned:
                    assert await answers(unpinned) == {name: (True, MISSING) for name, _ in CALLS}

    run(exercise)
