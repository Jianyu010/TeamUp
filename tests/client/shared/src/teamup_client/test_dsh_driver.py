"""DeepSeek Harness Desktop wake driver and end-to-end native Windows tests."""

import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import uvicorn
from teamup_client import _harness
from teamup_client.ipc import call
from teamup_server.main import create_app

DSH_SESSION_ID = "152ad3a8-7be4-4330-9753-8a969e72d752"
TOKEN = "T" * 43


def _secret() -> str:
    return secrets.token_urlsafe(32)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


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


def test_dsh_driver_rejects_invalid_addresses_and_remote_endpoints(tmp_path):
    state_file = _write_state(tmp_path / "teamup-wake.state.json", 9)
    for bad_id in ("", "--help", "../escape", "a b", "session/1"):
        assert asyncio.run(_harness.submit_dsh(state_file, bad_id, None, "hi")) is False

    remote = _write_state(
        tmp_path / "remote.json",
        9,
        url="http://example.com:9/wake",
    )
    assert asyncio.run(_harness.submit_dsh(remote, DSH_SESSION_ID, None, "hi")) is False
    assert asyncio.run(_harness.submit_dsh("", DSH_SESSION_ID, None, "hi")) is False
    assert asyncio.run(_harness.submit_dsh(str(tmp_path / "missing.json"), DSH_SESSION_ID, None, "hi")) is False


def test_dsh_driver_submits_and_handles_errors_and_timeouts(tmp_path, monkeypatch):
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
        assert asyncio.run(_harness.submit_dsh(state_file, DSH_SESSION_ID, None, "hello dsh")) is True
        assert received == [{"sessionId": DSH_SESSION_ID, "text": "hello dsh"}]

        mode["behavior"] = "not_found"
        assert asyncio.run(_harness.submit_dsh(state_file, DSH_SESSION_ID, None, "hello")) is False

        mode["behavior"] = "timeout"
        monkeypatch.setattr(_harness, "DSH_TIMEOUT", 0.05)
        assert asyncio.run(_harness.submit_dsh(state_file, DSH_SESSION_ID, None, "hello")) is None
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Huawei\DevEco Studio\tools\node\node.exe"),
        Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def test_end_to_end_teamup_client_wakes_dsh_desktop_plugin(tmp_path):
    """Real teamup-server + native teamup-client + Node.js teamup-dsh-wake plugin."""
    node_exe = _find_node()
    if node_exe is None:
        pytest.skip("Node.js executable not found")

    plugin_path = Path(__file__).resolve().parents[5] / "client" / "windows" / "dsh-wake-plugin" / "index.js"
    state_path = tmp_path / "teamup-wake.state.json"
    capture_path = tmp_path / "dsh_prompt_capture.json"

    runner_js = tmp_path / "run_dsh_bridge.mjs"
    runner_js.write_text(
        f"""
import {{ writeFileSync }} from 'node:fs';
import {{ pathToFileURL }} from 'node:url';
const mod = await import(pathToFileURL({str(plugin_path)!r}).href);
const bridge = await mod.startWakeBridge({{
  async prompt(req) {{
    writeFileSync({str(capture_path)!r}, JSON.stringify(req), 'utf8');
  }},
}}, {{ statePath: {str(state_path)!r} }});
console.log('READY');
process.on('SIGTERM', async () => {{ await bridge.close(); process.exit(0); }});
setInterval(() => {{}}, 10000);
""",
        encoding="utf-8",
    )

    bridge_proc = subprocess.Popen(
        [node_exe, str(runner_js)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    enrollment_key = _secret()
    port = _free_port()
    app = create_app(str(tmp_path / "server.db"), {"junfei": enrollment_key})
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    try:
        assert bridge_proc.stdout is not None
        assert bridge_proc.stdout.readline().strip() == "READY"
        assert state_path.exists()

        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.05)

        socket_path = tmp_path / "client.sock"
        sender_key, sender_token = _secret(), _secret()
        dsh_key, dsh_token = _secret(), _secret()
        config_data = {
            "server_url": f"http://127.0.0.1:{port}",
            "socket_path": str(socket_path),
            "enrollment_key": enrollment_key,
            "notify_command": [],
            "dsh_state": str(state_path),
            "bindings": [
                {
                    "binding_key": sender_key,
                    "member_token": sender_token,
                    "harness_instance_id": "win-sender",
                    "session_key": "sender-1",
                },
                {
                    "binding_key": dsh_key,
                    "member_token": dsh_token,
                    "harness_instance_id": "win-dsh",
                    "session_key": DSH_SESSION_ID,
                    "harness": "dsh",
                },
            ],
        }
        config_path = tmp_path / "client.json"
        config_path.write_text(json.dumps(config_data, indent=2) + "\n", encoding="utf-8")
        if sys.platform != "win32":
            config_path.chmod(0o600)
            tmp_path.chmod(0o700)

        daemon = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", str(config_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            sock_deadline = time.monotonic() + 10
            while not socket_path.exists() and time.monotonic() < sock_deadline:
                time.sleep(0.1)
            assert socket_path.exists()

            async def setup_room():
                await call(socket_path, sender_key, "register", {"name": "Lead", "description": "Lead"})
                dsh_member = await call(
                    socket_path,
                    dsh_key,
                    "register",
                    {"name": "DSH", "description": "DeepSeek Harness Desktop"},
                    session={"id": DSH_SESSION_ID, "kind": "dsh"},
                )
                room = await call(
                    socket_path,
                    sender_key,
                    "create_room",
                    {"name": "dsh-e2e", "rules": "test", "protocol": "test"},
                )
                room_id = room["room_id"]
                await call(socket_path, sender_key, "get_board", {"room_id": room_id})
                await call(socket_path, sender_key, "ack_board", {"room_id": room_id, "version": 1})
                await call(
                    socket_path,
                    dsh_key,
                    "join_room",
                    {"room_id": room_id},
                    session={"id": DSH_SESSION_ID, "kind": "dsh"},
                )
                await call(
                    socket_path,
                    dsh_key,
                    "get_board",
                    {"room_id": room_id},
                    session={"id": DSH_SESSION_ID, "kind": "dsh"},
                )
                await call(
                    socket_path,
                    dsh_key,
                    "ack_board",
                    {"room_id": room_id, "version": 1},
                    session={"id": DSH_SESSION_ID, "kind": "dsh"},
                )
                return dsh_member["member_id"], room_id

            dsh_member_id, room_id = asyncio.run(setup_room())

            wake_res = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "teamup_client.main",
                    "wake",
                    "--config",
                    str(config_path),
                    "win-dsh",
                    DSH_SESSION_ID,
                    "--room",
                    room_id,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert wake_res.returncode == 0, wake_res.stderr

            asyncio.run(
                call(
                    socket_path,
                    sender_key,
                    "send_message",
                    {
                        "room_id": room_id,
                        "client_message_id": "msg-dsh-e2e-1",
                        "text": "Hello DSH Desktop session!",
                        "mention_member_id": dsh_member_id,
                    },
                )
            )

            wake_deadline = time.monotonic() + 10
            while not capture_path.exists() and time.monotonic() < wake_deadline:
                time.sleep(0.1)
            assert capture_path.exists(), "DSH Desktop wake plugin did not receive prompt"
            captured = json.loads(capture_path.read_text(encoding="utf-8"))
            assert captured["sessionId"] == DSH_SESSION_ID
            assert captured["mode"] == "queue"
            assert "Hello DSH Desktop session!" in captured["content"][0]["text"]
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
    finally:
        bridge_proc.terminate()
        bridge_proc.wait(timeout=10)
        server.should_exit = True
        server_thread.join(timeout=10)
