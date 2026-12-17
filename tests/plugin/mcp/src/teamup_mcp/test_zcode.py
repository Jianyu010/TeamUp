"""ZCode metadata must select the calling chat, never an inherited harness."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session
from teamup_mcp import main


@pytest.mark.parametrize("source", ["standalone", "codex", "claude-code"])
def test_zcode_rejects_conflicting_identity_source(source, capsys):
    with pytest.raises(SystemExit) as exc:
        main.main(["--zcode", "--identity-source", source])
    assert exc.value.code == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_zcode_real_stdio_catalog_matches_published_contract(tmp_path):
    root = Path(__file__).resolve().parents[5]

    async def exercise():
        env = {
            "TEAMUP_SOCKET": str(tmp_path / "unused.sock"),
            "TEAMUP_BINDING_KEY": "test-only",
            "PYTHONPATH": os.pathsep.join(
                str(root / path) for path in ("plugin/mcp/src", "client/shared/src")
            ),
        }
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "teamup_mcp.main", "--zcode"],
            env=env,
        )
        async with (
            stdio_client(params) as (reads, writes),
            ClientSession(reads, writes) as client,
        ):
            initialized = await client.initialize()
            tools = (await client.list_tools()).tools
            actual = {
                "instructions": initialized.instructions,
                "tools": {
                    tool.name: {
                        "description": tool.description,
                        "inputSchema": tool.inputSchema,
                    }
                    for tool in tools
                },
            }
            expected = json.loads(
                (root / "tests/contract/golden/mcp_tools.json").read_text(
                    encoding="utf-8"
                )
            )
            assert actual == expected

    asyncio.run(exercise())


def test_zcode_per_call_identity_and_metadata_rejection(monkeypatch):
    calls = []

    async def ipc(socket, key, method, params, session):
        calls.append((method, session))
        return (
            {"unread_mentions": 0}
            if method == "mention_status"
            else {"session": session}
        )

    monkeypatch.setattr(main, "call", ipc)

    async def exercise():
        server = main.create_mcp(
            "test.sock", "install", {"kind": "claude-code", "id": "wrong"}, zcode=True
        )
        async with create_connected_server_and_client_session(server) as client:
            for native in ("sess_a", "sess_b", "sess_a"):
                meta = {
                    "session_id": native,
                    "com.zcode/request-context": {"session_id": native},
                }
                result = await client.call_tool("teamup_list_rooms", {}, meta=meta)
                assert not result.isError
                assert result.structuredContent == {
                    "session": {"kind": "zcode", "id": native}
                }
            count = len(calls)
            for meta in (
                {},
                {"threadId": "wrong"},
                {"session_id": ""},
                {"session_id": 12},
                {"session_id": "bare-uuid-123"},
                {"session_id": "../other"},
                {"session_id": "sess_"},
                {"session_id": "sess_bad id"},
                {"session_id": "sess_" + "a" * 124},
                {"com.zcode/request-context": []},
                {
                    "session_id": "sess_a",
                    "com.zcode/request-context": {"session_id": ""},
                },
                {
                    "session_id": "sess_a",
                    "com.zcode/request-context": {"session_id": "sess_b"},
                },
            ):
                result = await client.call_tool("teamup_list_rooms", {}, meta=meta)
                assert result.isError
                assert result.content[0].text.startswith("invalid_request:")
            assert len(calls) == count
            for meta in (
                {"session_id": "sess_top"},
                {"session_id": "sess_top", "com.zcode/request-context": {}},
                {"session_id": "session_prefixed.1-a"},
                {"session_id": "sess_" + "a" * 123},
                {"com.zcode/request-context": {"session_id": "sess_nested"}},
            ):
                assert not (
                    await client.call_tool("teamup_list_rooms", {}, meta=meta)
                ).isError

    asyncio.run(exercise())


def test_zcode_rejects_explicit_null_context_before_session_resolution():
    from types import SimpleNamespace

    from teamup_client.ipc import ClientError

    # The MCP client SDK strips null-valued metadata; exercise a raw context that
    # another MCP implementation could send without that normalization.
    meta = SimpleNamespace(
        model_extra={"session_id": "sess_a", "com.zcode/request-context": None}
    )
    with pytest.raises(ClientError, match="Invalid ZCode request context"):
        main.zcode_session(meta)


def test_zcode_serve_ignores_other_harness_environment_variables(monkeypatch):
    from contextlib import asynccontextmanager

    for key, value in (
        ("CLAUDECODE", "1"),
        ("CLAUDE_CODE_SESSION_ID", "claude-session"),
        ("CLAUDE_CODE_MESSAGING_SOCKET", "/tmp/claude.sock"),
        ("CLAUDE_CODE_MESSAGING_TOKEN", "claude-token"),
        ("TEAMUP_KIMI_CONVERSATION", "kimi:conversation:1"),
        ("TEAMUP_ANTIGRAVITY_CONVERSATION", "00000000-0000-0000-0000-000000000001"),
        ("TEAMUP_DSH_SESSION", "dsh-session"),
    ):
        monkeypatch.setenv(key, value)

    captured = {}

    class FakeServer:
        def create_initialization_options(self):
            return {}

        async def run(self, reader, writer, options):
            pass

    def fake_create_mcp(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return FakeServer()

    @asynccontextmanager
    async def fake_stdio():
        yield (None, None)

    monkeypatch.setattr(main, "create_mcp", fake_create_mcp)
    monkeypatch.setattr(main, "stdio_server", fake_stdio)
    monkeypatch.setattr(
        main,
        "hold_attachment",
        lambda *a, **kw: pytest.fail("ZCode must not attach to Claude socket"),
    )

    asyncio.run(main.serve("test.sock", "install-key", zcode=True))
    assert captured["args"] == ("test.sock", "install-key", None)
    assert captured["kwargs"] == {
        "kimi": None,
        "antigravity": None,
        "dsh": None,
        "require_claude_session": False,
        "zcode": True,
        "identity_source": None,
    }


def test_zcode_static_binding_rejects_other_chat(tmp_path):
    from types import SimpleNamespace

    from teamup_client._bindings import BindingManager, valid_session
    from teamup_client._config import Binding
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError

    binding = Binding("key", "token", "zcode-local", "sess_a", harness="zcode")
    config = SimpleNamespace(
        server_url="https://example.invalid",
        account_token="account",
        enrollment_key=None,
        bindings=(binding,),
        installs=(),
    )
    with open_store(tmp_path / "client.sock") as notices:
        manager = BindingManager(config, None, notices, None, {})
        assert valid_session({"kind": "zcode", "id": "sess_a"})
        assert manager.identity("key", {"kind": "zcode", "id": "sess_a"}) == (
            ("zcode-local", "sess_a"),
            None,
        )
        for ref in (
            {"kind": "zcode", "id": "sess_b"},
            {"kind": "codex", "id": "sess_a"},
        ):
            with pytest.raises(ClientError, match="different harness session"):
                manager.identity("key", ref)


def test_zcode_client_accepts_ipc_and_preserves_distinct_approved_sessions(tmp_path):
    from types import SimpleNamespace

    from teamup_client._bindings import BindingManager
    from teamup_client._config import Install
    from teamup_client._daemon import _request
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError

    install = Install("installation-key", "zcode-local")
    config = SimpleNamespace(
        server_url="https://example.invalid",
        account_token="account",
        enrollment_key=None,
        bindings=(),
        installs=(install,),
    )

    class Notifier:
        async def show(self, *args):
            pass

    async def exercise():
        with open_store(tmp_path / "client.sock") as store:
            manager = BindingManager(
                config, None, store, Notifier(), {"zcode": object()}
            )
            credentials = []
            for native in ("sess_a", "sess_b"):
                ref = {"kind": "zcode", "id": native}
                payload = (
                    json.dumps(
                        {
                            "version": 1,
                            "binding_key": install.binding_key,
                            "method": "list_rooms",
                            "params": {},
                            "session": ref,
                        }
                    ).encode()
                    + b"\n"
                )
                assert _request(payload)[3] == ref
                identity, found = manager.identity(install.binding_key, ref)
                with pytest.raises(ClientError) as pending:
                    await manager.resolve(identity, found, ref)
                assert pending.value.code == "session_pending"
                manager.decide_session(identity, "approved")
                session = await manager.resolve(identity, found, ref)
                credentials.append(session.binding.member_token)
                assert (
                    await manager.resolve(identity, found, ref)
                ).binding.member_token == credentials[-1]
            assert credentials[0] != credentials[1]
        with open_store(tmp_path / "client.sock") as store:
            recovered = BindingManager(
                config, None, store, Notifier(), {"zcode": object()}
            )
            for native, credential in zip(("sess_a", "sess_b"), credentials):
                ref = {"kind": "zcode", "id": native}
                identity, found = recovered.identity(install.binding_key, ref)
                assert (
                    await recovered.resolve(identity, found, ref)
                ).binding.member_token == credential
                assert recovered.leases[identity].address == native

    asyncio.run(exercise())
