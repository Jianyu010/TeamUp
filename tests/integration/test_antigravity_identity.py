"""Real stdio peers, an approved installation and disposable client/server."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from test_loop import (
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import InstallDeveloper


def test_dedicated_antigravity_conversations_survive_retirement():
    async def exercise(root):
        port = available_port()
        dev = InstallDeveloper(root, "alice", port, auto_approve=True)
        config = dev.config_path.read_bytes()
        first = "ABCD1234-1234-4ABC-ABCD-123456789ABC"
        second, third = str(uuid4()).upper(), str(uuid4())

        def launch(conversation, **overrides):
            return dev.agent(
                {
                    "TEAMUP_BINDING_KEY": dev.install_key,
                    "CLAUDE_CODE_SESSION_ID": "ignore-this",
                    "ANTIGRAVITY_CONVERSATION_ID": conversation,
                    **overrides,
                },
                identity_source="antigravity",
            )

        async def register(peer, name):
            return await tool(peer, "register", name=name, description="Approval test")

        with process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": dev.enrollment_key})},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with dev.daemon():
                async with launch(first) as a, launch(second) as b:
                    alice, bob = await asyncio.gather(
                        register(a, "Alice"), register(b, "Bob")
                    )
                    assert alice["member_id"] != bob["member_id"]
                    for peer, target in ((a, first), (b, second)):
                        status = await tool(peer, "binding_status")
                        assert status["session"]["session_key"] == target
                        assert status["session"]["harness"] == "antigravity"
                    await tool(a, "retire_identity")
                    assert (await tool(b, "binding_status"))["bound_member"][
                        "member_id"
                    ] == bob["member_id"]
            dev.socket_path.unlink(missing_ok=True)
            with dev.daemon():
                async with (
                    launch(first.lower()) as stale,
                    launch(second.lower()) as resumed,
                    launch(third) as fresh,
                ):
                    for method in ("binding_status", "release_binding", "register"):
                        params = (
                            {"name": "Alice", "description": "retry"}
                            if method == "register"
                            else {}
                        )
                        error = await stale.call_tool("teamup_" + method, params)
                        assert error.isError
                        assert "member_retired" in error.content[0].text
                        assert "dedicated launch" in error.content[0].text
                    status = await tool(resumed, "binding_status")
                    assert status["session"]["session_key"] == second
                    assert (await register(resumed, "Bob"))["member_id"] == bob[
                        "member_id"
                    ]
                    assert (await register(fresh, "Carol"))["member_id"] not in {
                        alice["member_id"],
                        bob["member_id"],
                    }
                async with launch(first, TEAMUP_ANTIGRAVITY_CONVERSATION=second) as bad:
                    error = await bad.call_tool("teamup_binding_status", {})
                    assert (
                        error.isError
                        and "consistent conversation UUID" in error.content[0].text
                    )
                async with launch(second, TEAMUP_BINDING_KEY=dev.binding_key) as other:
                    error = await other.call_tool("teamup_binding_status", {})
                    assert error.isError and "unauthorized" in error.content[0].text
        assert dev.config_path.read_bytes() == config

    with tempfile.TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp" if Path("/tmp").exists() else None
    ) as tmp:
        asyncio.run(exercise(Path(tmp)))


def test_explicit_antigravity_rejects_untyped_static_binding():
    from test_identity_source import run_with_server

    async def scenario(dev):
        async with dev.agent(
            {"ANTIGRAVITY_CONVERSATION_ID": str(uuid4())},
            identity_source="antigravity",
        ) as peer:
            result = await peer.call_tool("teamup_binding_status", {})
            assert result.isError
            assert "matching typed binding" in result.content[0].text

    with tempfile.TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp" if Path("/tmp").exists() else None
    ) as tmp:
        asyncio.run(run_with_server(Path(tmp), scenario))
