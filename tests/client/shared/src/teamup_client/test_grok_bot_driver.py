"""Grok Bot loopback wake bridge driver and Client configuration tests.

Grok Bot 1.4.0 publishes no wake interface; these tests exercise the TeamUp-side
Driver against a fixture bridge only, not a real Grok Bot session.
"""

import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from teamup_client import _harness
from teamup_client._config import ConfigError, _parse

GROK_BOT_SESSION_ID = "grok-bot-session-7f3a"
TOKEN = "private-grok-bot-wake-bridge-token-example"


def _write_state(path: Path, port: int, **overrides) -> str:
    data = {
        "version": 1,
        "lifecycleStatus": "running",
        "pid": os.getpid(),
        "port": port,
        "url": f"http://127.0.0.1:{port}/wake",
        "token": TOKEN,
    }
    data.update(overrides)
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_grok_bot_driver_rejects_invalid_addresses_and_remote_endpoints(tmp_path):
    state_file = _write_state(tmp_path / "teamup-wake.state.json", 9)
    for bad_id in ("", "--help", "../escape", "a b", "session/1"):
        assert asyncio.run(_harness.submit_grok_bot(state_file, bad_id, None, "hi")) is False

    remote = _write_state(
        tmp_path / "remote.json",
        9,
        url="http://example.com:9/wake",
    )
    assert asyncio.run(_harness.submit_grok_bot(remote, GROK_BOT_SESSION_ID, None, "hi")) is False
    for bad_pid in (0, -1, 10**20):
        bad_pid_state = _write_state(tmp_path / f"bad-pid-{bad_pid}.json", 9, pid=bad_pid)
        assert (
            asyncio.run(_harness.submit_grok_bot(bad_pid_state, GROK_BOT_SESSION_ID, None, "hi"))
            is False
        )
    assert asyncio.run(_harness.submit_grok_bot("", GROK_BOT_SESSION_ID, None, "hi")) is False
    assert (
        asyncio.run(
            _harness.submit_grok_bot(
                str(tmp_path / "missing.json"), GROK_BOT_SESSION_ID, None, "hi"
            )
        )
        is False
    )


def test_grok_bot_driver_submits_and_handles_errors_and_timeouts(tmp_path, monkeypatch):
    received = []
    mode = {"behavior": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/wake"
            assert self.headers.get("Authorization") == f"Bearer {TOKEN}"
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            received.append(body)
            if mode["behavior"] == "timeout":
                time.sleep(0.3)
            if mode["behavior"] == "not_found":
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"not found"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "sessionId": body["sessionId"]}).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        state_file = _write_state(tmp_path / "teamup-wake.state.json", port)
        assert (
            asyncio.run(
                _harness.submit_grok_bot(state_file, GROK_BOT_SESSION_ID, None, "hello grok")
            )
            is True
        )
        assert received == [{"sessionId": GROK_BOT_SESSION_ID, "text": "hello grok"}]

        mode["behavior"] = "not_found"
        assert asyncio.run(_harness.submit_grok_bot(state_file, GROK_BOT_SESSION_ID, None, "x")) is False

        mode["behavior"] = "timeout"
        monkeypatch.setattr(_harness, "GROK_BOT_TIMEOUT", 0.05)
        assert asyncio.run(_harness.submit_grok_bot(state_file, GROK_BOT_SESSION_ID, None, "x")) is None
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_grok_bot_driver_declares_prompt_merging_and_registers_only_with_valid_state(
    tmp_path, monkeypatch
):
    state_file = _write_state(tmp_path / "teamup-wake.state.json", 9)
    seen = []

    async def submit(state, address, token, text):
        seen.append((state, address, token, text))
        return True

    monkeypatch.setattr(_harness, "submit_grok_bot", submit)
    driver = _harness.drivers("", grok_bot_state=state_file)["grok-bot"]
    assert driver.merged_prompts is True
    assert asyncio.run(driver(GROK_BOT_SESSION_ID, None, "hello")) is True
    assert seen == [(state_file, GROK_BOT_SESSION_ID, None, "hello")]
    plain = _harness.drivers("", grok_bot_state=str(tmp_path / "missing.json"))
    assert "grok-bot" not in plain
    assert not hasattr(plain["claude-code"], "merged_prompts")


def test_grok_bot_state_defaults(tmp_path, monkeypatch):
    assert _harness.default_grok_bot_state({}) == ""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(_harness, "GROK_BOT_STATE", home / "teamup-wake.state.json")
    assert _harness.default_grok_bot_state({}) == ""
    _write_state(home / "teamup-wake.state.json", 9)
    assert _harness.default_grok_bot_state({}) == str(home / "teamup-wake.state.json")
    override = tmp_path / "override"
    override.mkdir()
    _write_state(override / "teamup-wake.state.json", 9)
    assert _harness.default_grok_bot_state({"GROK_BOT_HOME": str(override)}) == str(
        override / "teamup-wake.state.json"
    )


def config(tmp_path, grok_bot_state):
    return {
        "server_url": "http://127.0.0.1:8000",
        "socket_path": str(tmp_path / "teamup-test.sock"),
        "bindings": [{
            "binding_key": "B" * 42 + "A",
            "member_token": "C" * 42 + "A",
            "harness_instance_id": "grok-bot@mac",
            "session_key": GROK_BOT_SESSION_ID,
            "harness": "grok-bot",
        }],
        "grok_bot_state": grok_bot_state,
    }


@pytest.mark.parametrize("value", [None, ""])
def test_grok_bot_state_configuration(tmp_path, value):
    parsed = _parse(tmp_path / "client.json", config(tmp_path, value))
    assert parsed.grok_bot_state == value


def test_grok_bot_state_accepts_an_absolute_path(tmp_path):
    state = str(tmp_path / "grok-bot" / "teamup-wake.state.json")
    parsed = _parse(tmp_path / "client.json", config(tmp_path, state))
    assert parsed.grok_bot_state == state


@pytest.mark.parametrize("value", ["relative/state.json", 7, "bad\x00path"])
def test_grok_bot_state_rejects_invalid_values(tmp_path, value):
    with pytest.raises(
        ConfigError, match="grok_bot_state must be an absolute path or an empty string"
    ):
        _parse(tmp_path / "client.json", config(tmp_path, value))
