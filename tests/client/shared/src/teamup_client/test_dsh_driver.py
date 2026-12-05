"""DeepSeek Harness Desktop wake driver unit and cross-language bridge tests."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from teamup_client import _harness

DSH_SESSION_ID = "152ad3a8-7be4-4330-9753-8a969e72d752"
TOKEN = "private-dsh-wake-control-token-example"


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
    for bad_pid in (0, -1, 10**20):
        bad_pid_state = _write_state(tmp_path / f"bad-pid-{bad_pid}.json", 9, pid=bad_pid)
        assert asyncio.run(_harness.submit_dsh(bad_pid_state, DSH_SESSION_ID, None, "hi")) is False
    assert asyncio.run(_harness.submit_dsh("", DSH_SESSION_ID, None, "hi")) is False
    assert (
        asyncio.run(_harness.submit_dsh(str(tmp_path / "missing.json"), DSH_SESSION_ID, None, "hi"))
        is False
    )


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


def test_dsh_driver_declares_prompt_merging_and_other_drivers_do_not(tmp_path, monkeypatch):
    state_file = _write_state(tmp_path / "teamup-wake.state.json", 9)
    seen = []

    async def submit(state, address, token, text):
        seen.append((state, address, token, text))
        return True

    monkeypatch.setattr(_harness, "submit_dsh", submit)
    driver = _harness.drivers("", dsh_state=state_file)["dsh"]
    assert driver.merged_prompts is True
    assert asyncio.run(driver(DSH_SESSION_ID, None, "hello")) is True
    assert seen == [(state_file, DSH_SESSION_ID, None, "hello")]
    plain = _harness.drivers("", dsh_state=str(tmp_path / "missing.json"))
    assert "dsh" not in plain
    assert not hasattr(plain["claude-code"], "merged_prompts")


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


def test_dsh_driver_roundtrips_with_node_wake_plugin(tmp_path):
    """Verify Python submit_dsh talks cleanly to the real Node.js teamup-dsh-wake plugin."""
    node_exe = _find_node()
    if node_exe is None:
        return

    plugin_path = (
        Path(__file__).resolve().parents[5]
        / "client"
        / "shared"
        / "harnesses"
        / "dsh-wake-plugin"
        / "index.js"
    )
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
    try:
        assert bridge_proc.stdout is not None
        ready_line: list[str] = []

        def _read_ready():
            assert bridge_proc.stdout is not None
            ready_line.append(bridge_proc.stdout.readline().strip())

        reader = threading.Thread(target=_read_ready, daemon=True)
        reader.start()
        reader.join(timeout=10)
        assert ready_line == ["READY"], (
            f"Node wake plugin did not become ready: {ready_line!r}"
        )
        assert state_path.exists()

        ok = asyncio.run(
            _harness.submit_dsh(
                str(state_path), DSH_SESSION_ID, None, "Hello DSH Desktop session!"
            )
        )
        assert ok is True
        captured = json.loads(capture_path.read_text(encoding="utf-8"))
        assert captured["sessionId"] == DSH_SESSION_ID
        assert captured["mode"] == "queue"
        assert captured["content"] == [{"type": "text", "text": "Hello DSH Desktop session!"}]
    finally:
        bridge_proc.terminate()
        bridge_proc.wait(timeout=10)
