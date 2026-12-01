"""Kimi control transport, conversation driver, and Client configuration."""

import asyncio
import json
import os
from pathlib import Path

import pytest
import websockets
from teamup_client import _harness
from teamup_client._config import ConfigError, _parse

CONVERSATION = "agent:main:main:conversation:c92fbe21-1b58-4255-8a20-5b6d141af733"
TOKEN = "private-control-token"


def config(kimi_state):
    return {
        "server_url": "http://127.0.0.1:8000",
        "socket_path": "/tmp/teamup-test.sock",
        "bindings": [{
            "binding_key": "B" * 42 + "A",
            "member_token": "C" * 42 + "A",
            "harness_instance_id": "kimi@mac",
            "session_key": CONVERSATION,
            "harness": "kimi",
        }],
        "kimi_state": kimi_state,
    }


def state(path, port, **changes):
    endpoint = {
        "url": f"ws://127.0.0.1:{port}/control", "host": "127.0.0.1",
        "port": port, "pid": os.getpid(),
        "auth": {"mode": "loopback-dev-token", "token": TOKEN},
    }
    endpoint.update(changes)
    path.write_text(json.dumps({"lifecycleStatus": "running", "control": {"endpoint": endpoint}}))
    return str(path)


def test_kimi_driver_authenticates_and_submits_over_control_rpc(tmp_path):
    async def scenario():
        requests = []

        async def handler(socket):
            assert socket.request.headers.get("Authorization") == f"Bearer {TOKEN}"
            # Unrelated notifications do not settle the request.
            await socket.send(json.dumps({"jsonrpc": "2.0", "method": "conversations.changed"}))
            request = json.loads(await socket.recv())
            requests.append(request)
            await socket.send(json.dumps({
                "jsonrpc": "2.0", "id": request["id"],
                "result": {"conversationKey": CONVERSATION, "turnId": "turn-1"},
            }))

        server = await websockets.serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            profile = state(tmp_path / "runner.state.json", port)
            assert await _harness.submit_kimi(
                profile, CONVERSATION, None, "$(touch x) -- 'hi'",
            ) is True
            [request] = requests
            assert request["method"] == "conversations.send"
            assert request["params"] == {
                "conversationKey": CONVERSATION, "text": "$(touch x) -- 'hi'",
            }
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["rpc_error", "disconnect", "timeout"])
def test_kimi_driver_maps_definitive_and_unknown_failures(tmp_path, monkeypatch, failure):
    async def scenario():
        received = asyncio.Event()

        async def handler(socket):
            request = json.loads(await socket.recv())
            received.set()
            if failure == "rpc_error":
                await socket.send(json.dumps({
                    "jsonrpc": "2.0", "id": request["id"],
                    "error": {"code": -32602, "message": "Unknown conversation"},
                }))
            elif failure == "timeout":
                await asyncio.sleep(1)

        server = await websockets.serve(handler, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            profile = state(tmp_path / "runner.state.json", port)
            monkeypatch.setattr(_harness, "KIMI_TIMEOUT", 0.05)
            result = await _harness.submit_kimi(profile, CONVERSATION, None, "x")
            assert result is (False if failure == "rpc_error" else None)
            assert received.is_set()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_kimi_driver_rejects_invalid_addresses_and_endpoints(tmp_path):
    profile = state(tmp_path / "runner.state.json", 9)
    for address in ("home", "conv-379a1b409e0ff5b3f6beb279", "--help", "a:conversation:", "a b"):
        assert asyncio.run(_harness.submit_kimi(profile, address, None, "x")) is False
    assert asyncio.run(_harness.submit_kimi("", CONVERSATION, None, "x")) is False
    assert asyncio.run(
        _harness.submit_kimi(str(tmp_path / "missing"), CONVERSATION, None, "x")
    ) is False
    remote = state(
        tmp_path / "remote.json", 9,
        url="ws://example.com:9/control", host="example.com",
    )
    assert asyncio.run(_harness.submit_kimi(remote, CONVERSATION, None, "x")) is False


@pytest.mark.macos
def test_kimi_desktop_state_default(tmp_path, monkeypatch):
    desktop = tmp_path / "desktop"
    monkeypatch.setattr(_harness, "KIMI_DESKTOP_STATE", desktop)
    monkeypatch.setattr(_harness, "KIMI_CLI_STATE", tmp_path / "missing")
    desktop.write_text("{}")
    assert _harness.default_kimi_state("darwin") == str(desktop)
    desktop.unlink()
    assert _harness.default_kimi_state("darwin") == ""


def test_kimi_state_defaults_and_driver_registration(tmp_path, monkeypatch):
    cli = tmp_path / "cli"
    cli.write_text("{}")
    monkeypatch.setattr(_harness, "KIMI_CLI_STATE", cli)
    assert _harness.default_kimi_state("linux") == str(cli)
    valid = state(tmp_path / "valid.json", 9)
    assert set(_harness.drivers((), valid)) == {"claude-code", "kimi"}
    assert set(_harness.drivers((), str(tmp_path / "stale.json"))) == {"claude-code"}
    assert set(_harness.drivers((), "")) == {"claude-code"}


def test_kimi_state_and_harness_are_validated():
    parsed = _parse(Path("/tmp/config.json"), config("/private/kimi-state.json"))
    assert parsed.kimi_state == "/private/kimi-state.json"
    assert _parse(Path("/tmp/config.json"), config("")).kimi_state == ""
    assert parsed.bindings[0].harness == "kimi"
    for value in ("relative/path", [1], "ki\0mi", 1):
        with pytest.raises(ConfigError, match="kimi_state"):
            _parse(Path("/tmp/config.json"), config(value))
    invalid = config("")
    invalid["bindings"][0]["harness"] = "kimi-desktop"
    with pytest.raises(ConfigError, match="Invalid binding"):
        _parse(Path("/tmp/config.json"), invalid)
