"""One MCP server, two synthetic Antigravity callers, real hook CLI and Client IPC."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._config import owner_key, read_config
from teamup_client.ipc import ClientError, argument_digest, call
from test_loop import (
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_wake import InstallDeveloper

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH


def test_per_call_bridge():
    async def exercise():
        port = available_port()
        dev = InstallDeveloper(tmp_path, "alice", port)  # Only the old shared key, so every chat waits.
        data = json.loads(dev.config_path.read_text())
        data["installs"][0]["harness_instance_id"] = "ag-local"
        pending_key = secrets.token_urlsafe(32)
        data["installs"].append(
            {
                "binding_key": pending_key,
                "harness_instance_id": "ag-pending",
            }
        )
        dev.config_path.write_text(json.dumps(data))
        first, second = str(uuid4()), str(uuid4())

        async def hook(
            conversation, name, args, lazy=False, target="agtest", install="ag-local"
        ):
            event = {
                "hookEventName": "PreToolUse",
                "workspacePaths": [str(tmp_path)],
                "conversationId": conversation,
                "rootConversationId": first,
                "toolCall": {
                    "id": str(uuid4()),
                    "name": "call_mcp_tool" if lazy else f"mcp_{target}_{name}",
                    "args": {"ServerName": target, "ToolName": name, "Arguments": args}
                    if lazy
                    else args,
                },
            }
            p = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "teamup_client.main",
                "antigravity-authorize",
                "--config",
                str(dev.config_path),
                "--install",
                install,
                "--server-name",
                "agtest",
                "--workspace",
                str(tmp_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
            )
            out, err = await p.communicate(json.dumps(event).encode())
            assert p.returncode == 0 and not err
            assert (
                dev.install_key.encode() not in out
                and dev.enrollment_key.encode() not in out
            )
            patch = json.loads(out)
            if "overwrite" not in patch:
                return patch
            return (
                patch["overwrite"]["Arguments"] if lazy else args | patch["overwrite"]
            )

        with process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(tmp_path) / "server.db", "--port", port],
            tmp_path / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": dev.enrollment_key})},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with dev.daemon():
                async with dev.agent(
                    {"TEAMUP_BINDING_KEY": dev.install_key},
                    identity_source="antigravity-per-call",
                ) as mcp:
                    name = "teamup_register"
                    args = {"name": "Reviewer", "description": "Testing 🚀"}
                    assert await hook(first, name, args, target="other") == {}
                    for lazy in (False, True):
                        for suffix in ("read", "mention_status", "teamup_register"):
                            assert (
                                await hook(
                                    first,
                                    suffix,
                                    {"toolSummary": None},
                                    lazy=lazy,
                                    target="agtest_teamup",
                                )
                                == {}
                            )
                        assert (
                            await hook(
                                first, "read", {}, lazy=lazy, target="agtest_extra"
                            )
                            == {}
                        )
                    assert (
                        await hook(
                            first, name, args | {"teamup_authorization": "forged"}
                        )
                    )["decision"] == "deny"
                    for invalid in (False, None, {"text": "metadata"}):
                        assert (
                            await hook(first, name, args | {"toolSummary": invalid})
                        )["decision"] == "deny"
                    for lazy, payload in (
                        (True, {"toolSummary": "lazy value"}),
                        (False, {"nested": {"toolSummary": "nested value"}}),
                    ):
                        injected = await hook(first, name, payload, lazy=lazy)
                        ticket = injected.pop("teamup_authorization")
                        assert injected == payload
                        receipt = await call(
                            dev.socket_path,
                            dev.install_key,
                            "antigravity_redeem_ticket",
                            {
                                "ticket": ticket,
                                "tool": name,
                                "payload_digest": argument_digest(payload),
                            },
                        )
                        assert receipt["conversation"] == first
                    for conversation in (first, second):
                        waiting = await mcp.call_tool(name, await hook(conversation, name, args))
                        assert waiting.isError and "session_pending" in waiting.content[0].text
                        dev.owner("sessions", "--config", str(dev.config_path), "approve", "ag-local", conversation)
                    a, b = await asyncio.gather(
                        hook(first, name, args | {"toolSummary": "Register an agent"}),
                        hook(second, name, args, lazy=True),
                    )
                    # Emulate Desktop dropping its eager summary on the wire.
                    a.pop("toolSummary")
                    assert a != b
                    async with dev.agent(
                        {"TEAMUP_BINDING_KEY": pending_key},
                        identity_source="antigravity-per-call",
                    ) as pending:
                        cross = await pending.call_tool(name, a)
                        assert (
                            cross.isError
                            and "Invalid Antigravity authorization"
                            in cross.content[0].text
                        )
                        unapproved = await pending.call_tool(
                            name, await hook(first, name, args, install="ag-pending")
                        )
                        assert (
                            unapproved.isError
                            and "session_pending" in unapproved.content[0].text
                        )

                    for bad in (
                        args,
                        a | {"name": "Different"},
                        a | {"toolSummary": "wire field"},
                    ):
                        error = await mcp.call_tool(name, bad)
                        assert (
                            error.isError
                            and error.content[0].text
                            == "invalid_request: Invalid Antigravity authorization"
                        )
                    result1, result2 = await asyncio.gather(
                        mcp.call_tool(name, a), mcp.call_tool(name, b)
                    )
                    assert not result1.isError and not result2.isError
                    assert (
                        result1.structuredContent["member_id"]
                        != result2.structuredContent["member_id"]
                    )
                    assert a["teamup_authorization"] not in str(result1)
                    assert (await mcp.call_tool(name, a)).isError
                    assert (await mcp.call_tool("teamup_binding_status", {})).isError
                    for conversation in (second, first):
                        params = await hook(conversation, "teamup_binding_status", {})
                        status = await mcp.call_tool("teamup_binding_status", params)
                        assert (
                            status.structuredContent["session"]["session_key"]
                            == conversation
                        )
                    params = await hook(first, "teamup_retire_identity", {})
                    assert not (
                        await mcp.call_tool("teamup_retire_identity", params)
                    ).isError
                    stale = await mcp.call_tool(name, await hook(first, name, args))
                    assert stale.isError and "member_retired" in stale.content[0].text
                    assert "same shared launcher" in stale.content[0].text
                    assert "dedicated launch" not in stale.content[0].text
                    assert not (
                        await mcp.call_tool(name, await hook(second, name, args))
                    ).isError
                    assert (
                        await hook(first, name, args, install="ag-missing")
                    )["decision"] == "deny"
                    request = {
                        "conversation": first,
                        "tool": name,
                        "payload_digest": argument_digest(args),
                    }
                    owner = owner_key(read_config(dev.config_path))
                    # Only the hook's per-install grant issues a ticket (#428).
                    for key in (dev.install_key, pending_key, owner):
                        for named in ({}, {"harness_instance_id": "ag-local"}):
                            with pytest.raises(
                                ClientError, match="Invalid Antigravity authorization"
                            ):
                                await call(
                                    dev.socket_path,
                                    key,
                                    "antigravity_mint_ticket",
                                    request | named,
                                )
                    # Derived here from the published formula, not from the Client's code.
                    grant = (
                        base64.urlsafe_b64encode(
                            hmac.new(
                                dev.enrollment_key.encode(),
                                b"teamup-antigravity-ticket-v1\0ag-pending",
                                hashlib.sha256,
                            ).digest()
                        )
                        .decode()
                        .rstrip("=")
                    )
                    ticket = (
                        await call(
                            dev.socket_path, grant, "antigravity_mint_ticket", request
                        )
                    )["ticket"]
                    with pytest.raises(ClientError) as scope:
                        await call(dev.socket_path, grant, "sessions", {})
                    assert scope.value.code == "unauthorized"
                    redemption = {k: v for k, v in request.items() if k != "conversation"}
                    for key in (grant, owner, dev.install_key):
                        with pytest.raises(
                            ClientError, match="Invalid Antigravity authorization"
                        ):
                            await call(
                                dev.socket_path,
                                key,
                                "antigravity_redeem_ticket",
                                redemption | {"ticket": ticket},
                            )
                    assert await call(
                        dev.socket_path,
                        pending_key,
                        "antigravity_redeem_ticket",
                        redemption | {"ticket": ticket},
                    ) == {"conversation": first}
                    # The owner credential still runs owner operations.
                    assert "sessions" in await call(dev.socket_path, owner, "sessions", {})

    with tempfile.TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp" if Path("/tmp").exists() else None
    ) as tmp:
        tmp_path = Path(tmp)
        asyncio.run(exercise())
