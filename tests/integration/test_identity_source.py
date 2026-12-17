"""--identity-source launch modes for teamup-mcp.

Covers the inherited-Claude-environment scenario from issue #281: a
scripted peer launched inside a Claude Code session inherits CLAUDECODE
markers and the parent session ID. Standalone mode must ignore them;
native modes must fail clearly instead of falling back to standalone.
"""
import asyncio
import json
import sys
from contextlib import asynccontextmanager

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._source import CLIENT_PYTHONPATH, ROOT
from tests.integration.test_loop import (
    Developer, available_port, process, tcp_is_ready, tool, wait_for,
)

INHERITED_CLAUDE_ENV = {
    "CLAUDECODE": "1",
    "CLAUDE_CODE_SESSION_ID": "inherited-parent-session",
    "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/teamup-fake-messaging.sock",
    "CLAUDE_CODE_MESSAGING_TOKEN": "fake-token",
}


def launch_env(developer, extra=None):
    return {
        "PYTHONPATH": f"{ROOT / 'plugin/mcp/src'}:{ROOT / 'client/shared/src'}",
        "TEAMUP_SOCKET": str(developer.socket_path),
        "TEAMUP_BINDING_KEY": developer.binding_key,
        **(extra or {}),
    }


@asynccontextmanager
async def mcp_session(developer, args, env_extra=None):
    launch = StdioServerParameters(
        command=sys.executable,
        args=["-m", "teamup_mcp.main", *args],
        env=launch_env(developer, env_extra),
    )
    async with stdio_client(launch) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            yield session


async def run_with_server(root, scenario):
    port = available_port()
    developer = Developer(root, "alice", port)
    keys = json.dumps({"alice": developer.enrollment_key})
    with (
        process("teamup_server.main", "server/src",
                ["--db", root / "server.db", "--port", port],
                root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys}) as server,
        developer.daemon() as client,
    ):
        wait_for(lambda: tcp_is_ready(port), server)
        await scenario(developer)


def test_standalone_ignores_inherited_claude_env(tmp_path):
    """Issue #281 regression: a scripted peer launched inside a Claude Code
    session inherits its markers and session ID. With
    --identity-source standalone the registration must succeed."""

    async def scenario(developer):
        async with mcp_session(developer, ["--identity-source", "standalone"],
                               INHERITED_CLAUDE_ENV) as session:
            member = await tool(session, "register", name="Peer",
                                description="Scripted peer.")
            assert member["member_id"]
            # No session reference was sent: plain calls stay authorized.
            listed = await tool(session, "list_rooms")
            assert listed["rooms"] == []

    asyncio.run(run_with_server(tmp_path, scenario))


def test_claude_code_source_missing_session_id_fails(tmp_path):
    """Native claude-code mode without CLAUDE_CODE_SESSION_ID must fail
    clearly instead of falling back to standalone."""

    async def scenario(developer):
        async with mcp_session(developer, ["--identity-source", "claude-code"]) as session:
            response = await session.call_tool("teamup_register", {
                "name": "Peer", "description": "Scripted peer."})
            assert response.isError
            assert "did not provide a session ID" in response.content[0].text

    asyncio.run(run_with_server(tmp_path, scenario))


def test_codex_source_without_thread_id_fails(tmp_path):
    """Native codex mode without a per-call thread ID must fail clearly."""

    async def scenario(developer):
        async with mcp_session(developer, ["--identity-source", "codex"]) as session:
            response = await session.call_tool("teamup_register", {
                "name": "Peer", "description": "Scripted peer."})
            assert response.isError
            assert "did not provide a thread ID" in response.content[0].text

    asyncio.run(run_with_server(tmp_path, scenario))
