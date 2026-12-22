"""DeepSeek Harness Desktop wake driver unit and cross-language bridge tests."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from teamup_harnesses import drivers, dsh

from tests._env import PROCESS_START_TIMEOUT

DSH_SESSION_ID = "152ad3a8-7be4-4330-9753-8a969e72d752"
TOKEN = "private-dsh-wake-control-token-example"
MARKER = "mention-batch-42-epoch-3-attempt-1"
REQUEST_ID = "teamup-wake-" + sha256(MARKER.encode()).hexdigest()
ITEM_ID = "native-item-1"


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
        assert asyncio.run(dsh.submit_dsh(state_file, bad_id, None, "hi")) is False

    remote = _write_state(
        tmp_path / "remote.json",
        9,
        url="http://example.com:9/wake",
    )
    assert asyncio.run(dsh.submit_dsh(remote, DSH_SESSION_ID, None, "hi")) is False
    for bad_pid in (0, -1, 10**20):
        bad_pid_state = _write_state(tmp_path / f"bad-pid-{bad_pid}.json", 9, pid=bad_pid)
        assert asyncio.run(dsh.submit_dsh(bad_pid_state, DSH_SESSION_ID, None, "hi")) is False
    for bad_url in (42, ["/wake"]):
        bad_url_state = _write_state(tmp_path / "bad-url.json", 9, url=bad_url)
        assert "dsh" not in drivers((), dsh_state=bad_url_state)
        assert asyncio.run(dsh.submit_dsh(bad_url_state, DSH_SESSION_ID, None, "hi")) is False
    assert asyncio.run(dsh.submit_dsh("", DSH_SESSION_ID, None, "hi")) is False
    assert (
        asyncio.run(dsh.submit_dsh(str(tmp_path / "missing.json"), DSH_SESSION_ID, None, "hi"))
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
        driver = drivers((), dsh_state=state_file)["dsh"]
        assert asyncio.run(driver(DSH_SESSION_ID, None, "hello dsh")) is True
        assert received == [{"sessionId": DSH_SESSION_ID, "text": "hello dsh"}]

        mode["behavior"] = "not_found"
        assert asyncio.run(dsh.submit_dsh(state_file, DSH_SESSION_ID, None, "hello")) is False

        mode["behavior"] = "timeout"
        monkeypatch.setattr(dsh, "DSH_TIMEOUT", 0.05)
        assert asyncio.run(dsh.submit_dsh(state_file, DSH_SESSION_ID, None, "hello")) is None
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_legacy_dsh_state_selects_direct_driver(tmp_path):
    state = _write_state(tmp_path / "state.json", 9)
    driver = drivers((), dsh_state=state)["dsh"]
    assert getattr(driver, "delivery_mode", "steer") == "steer"
    assert "dsh" not in drivers((), dsh_state=str(tmp_path / "missing.json"))


@pytest.mark.parametrize("tracked", [False, True], ids=["direct", "tracked"])
def test_dsh_rechecks_permission_before_streaming_private_body(tmp_path, monkeypatch, tracked):
    async def scenario():
        connecting = asyncio.Event()
        connected = asyncio.Event()
        permitted = True
        received = []

        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                connecting.set()
                await connected.wait()
                async for chunk in request.stream:
                    received.append(chunk)
                return httpx.Response(200, json={"ok": True, "sessionId": DSH_SESSION_ID})

        state = _write_state(
            tmp_path / "state.json", 9,
            capabilities=["tracked-queue-v1"] if tracked else [],
        )
        class StreamingClient(httpx.AsyncClient):
            def build_request(self, method, url, **options):
                request = super().build_request(method, url, **options)
                return httpx.Request(
                    method, url, headers=request.headers, content=iter((request.content,)),
                )

        monkeypatch.setattr(dsh.httpx, "AsyncClient", lambda **options: StreamingClient(
            transport=Transport(), **options,
        ))
        driver = drivers((), dsh_state=state)["dsh"]

        if tracked:
            submission = driver.submit_tracked(
                DSH_SESSION_ID, MARKER, "private message", permitted=lambda: permitted,
            )
            expected = {"status": "busy"}
        else:
            submission = driver(DSH_SESSION_ID, None, "private message", permitted=lambda: permitted)
            expected = False
        async with asyncio.timeout(2):
            task = asyncio.create_task(submission)
            await connecting.wait()
            permitted = False
            connected.set()
            assert await task == expected
        assert received == []

    asyncio.run(scenario())


@pytest.fixture
def tracked_bridge(tmp_path):
    received = []
    replies = deque()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/wake/queue"
            assert self.headers["Authorization"] == f"Bearer {TOKEN}"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(request)
            reply = replies.popleft()
            if reply is None:
                return
            if isinstance(reply, tuple):
                status, payload = reply
            else:
                status = 200
                payload = {"sessionId": request["sessionId"], "requestId": request["requestId"], **reply}
            self.send_response(status)
            self.end_headers()
            self.wfile.write(payload if isinstance(payload, bytes) else json.dumps(payload).encode())

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            state = _write_state(
                tmp_path / "state.json", server.server_port, capabilities=["tracked-queue-v1"],
            )
            yield state, received, replies
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_tracked_dsh_uses_one_request_through_add_observe_edit_and_retract(tracked_bridge):
    state, received, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    assert driver.delivery_mode == "queue"
    assert driver.batch_tracking_available and driver.batch_updates_available
    assert not hasattr(driver, "submit_notice")
    first, second = "first mention", "first and second mentions"
    first_digest, second_digest = (sha256(text.encode()).hexdigest() for text in (first, second))
    replies.extend([
        {"status": "accepted"},
        {"status": "queued", "digest": first_digest, "itemId": ITEM_ID},
        {"status": "updated", "digest": second_digest, "itemId": ITEM_ID},
        {"status": "retracted", "digest": second_digest, "itemId": ITEM_ID},
    ])

    def permitted():
        return len(received) in (0, 2)

    async def run():
        assert await driver.submit_batch(DSH_SESSION_ID, MARKER, first, permitted=permitted) == {
            "status": "in_flight", "submission_id": None,
        }
        observation = await driver.inspect_batch(DSH_SESSION_ID, MARKER, None)
        assert (observation.status, observation.submission_id, observation.digest) == (
            "queued", ITEM_ID, first_digest,
        )
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, second, permitted=permitted,
        ) == "updated"
        assert (await driver.inspect_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, retract=True,
        )).status == "retracted"

    asyncio.run(run())
    common = {"sessionId": DSH_SESSION_ID, "requestId": REQUEST_ID}
    assert received == [
        {**common, "action": "submit", "text": first},
        {**common, "action": "observe"},
        {**common, "action": "edit", "itemId": ITEM_ID, "text": second},
        {**common, "action": "retract", "itemId": ITEM_ID},
    ]


def test_tracked_dsh_leaves_unproven_effects_unknown(tracked_bridge):
    state, received, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    digest = sha256(b"prompt").hexdigest()

    async def run():
        denied = await driver.submit_batch(DSH_SESSION_ID, MARKER, "prompt", permitted=lambda: False)
        assert denied["status"] == "busy"
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=lambda: False,
        ) == "blocked"
        assert received == []

        replies.append(None)
        lost = await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt")
        assert lost["status"] == "unknown"
        replies.append({"status": "updated", "requestId": "other-request"})
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=lambda: True,
        ) == "unknown"
        replies.extend([
            {"status": "blocked"},
            {"status": "completed", "itemId": "another-item", "digest": digest},
            {"status": "completed", "itemId": ITEM_ID},
            {"status": "completed", "itemId": ITEM_ID, "digest": digest},
            {"status": "completed", "itemId": ITEM_ID, "digest": digest},
        ])
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=lambda: True,
        ) == "blocked"
        for _ in range(2):
            assert (await driver.inspect_batch(DSH_SESSION_ID, MARKER, ITEM_ID)).status == "unknown"
        assert await driver.inspect_in_flight(
            DSH_SESSION_ID, MARKER, ITEM_ID, control_digest=sha256(b"different").hexdigest(),
        ) == "unknown"
        assert await driver.inspect_in_flight(
            DSH_SESSION_ID, MARKER, ITEM_ID, control_digest=digest,
        ) == "completed"

    asyncio.run(run())
    assert [request["action"] for request in received] == [
        "submit", "edit", "edit", "observe", "observe", "observe", "observe",
    ]


def test_tracked_dsh_recognizes_only_action_specific_receipts(tracked_bridge):
    state, received, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    replies.extend([
        {"status": "failed"},
        {"status": "unsupported"},
        {"status": "accepted", "itemId": ITEM_ID},
        {"status": "failed"},
        {"status": "updated"},
        {"status": "updated", "itemId": ITEM_ID, "digest": sha256(b"other").hexdigest()},
    ])

    async def run():
        assert (await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt"))["status"] == "failed"
        assert (await driver.submit_batch(
            DSH_SESSION_ID, MARKER, "prompt", permitted=lambda: True,
        ))["status"] == "unknown"
        assert await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt") == {
            "status": "in_flight", "submission_id": ITEM_ID,
        }
        for _ in range(3):
            assert await driver.update_batch(
                DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=lambda: True,
            ) == "unknown"

    asyncio.run(run())
    assert [request["action"] for request in received] == ["submit"] * 3 + ["edit"] * 3


def test_tracked_dsh_classifies_explicit_prewrite_bridge_errors(tracked_bridge):
    state, _, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    refusals = [
        (400, "invalid_session_id"),
        (400, "invalid_queue_request"),
        (400, "invalid_text"),
        (400, "Invalid JSON payload"),
        (401, "unauthorized"),
        (405, "method_not_allowed"),
        (413, "Request body too large"),
    ]
    replies.extend((status, {"ok": False, "error": error}) for status, error in refusals)
    replies.append((400, {"ok": False, "error": "invalid_text"}))
    missing_route = (404, {"ok": False, "error": "not_found"})
    replies.extend([missing_route] * 5)

    async def run():
        for _ in refusals:
            assert await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt") == {"status": "failed"}
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=lambda: True,
        ) == "blocked"
        assert await driver.submit_batch(
            DSH_SESSION_ID, MARKER, "prompt", permitted=lambda: True,
        ) == {"status": "unsupported"}
        assert await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt") == {"status": "busy"}
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=lambda: True,
        ) == "unsupported"
        for retract in (False, True):
            observed = await driver.inspect_batch(DSH_SESSION_ID, MARKER, ITEM_ID, retract=retract)
            assert observed.status == "unknown" and observed.submission_id is None

    asyncio.run(run())


def test_tracked_dsh_keeps_opaque_http_responses_unknown(tracked_bridge):
    state, _, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    opaque_responses = [
        (404, b"<html>not found</html>"),
        (404, {"error": "not_found"}),
        (404, {"ok": False, "error": "not_found", "requestId": REQUEST_ID}),
        (400, {"ok": False, "error": ["invalid_text"]}),
        (400, {"ok": False, "error": "unauthorized"}),
        (500, {"ok": False, "error": "invalid_text"}),
    ]
    replies.extend(opaque_responses)

    async def run():
        for _ in opaque_responses:
            assert await driver.submit_batch(
                DSH_SESSION_ID, MARKER, "prompt", permitted=lambda: True,
            ) == {"status": "unknown"}

    asyncio.run(run())


@pytest.mark.parametrize("bad_item_id", ["wrong/item", "x" * 129])
def test_tracked_dsh_keeps_malformed_positive_item_ids_unknown(tracked_bridge, bad_item_id):
    state, received, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    replies.extend([
        {"status": "accepted", "itemId": bad_item_id},
        {"status": "queued", "itemId": bad_item_id, "digest": sha256(b"prompt").hexdigest()},
    ])

    def permitted():
        pytest.fail("Invalid native ID must be rejected before any write")

    async def run():
        assert await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt") == {"status": "unknown"}
        observation = await driver.inspect_batch(DSH_SESSION_ID, MARKER, None)
        assert observation.status == "unknown" and observation.submission_id is None
        observation = await driver.inspect_batch(DSH_SESSION_ID, MARKER, bad_item_id, retract=True)
        assert observation.status == "unknown"
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, bad_item_id, "prompt", permitted=permitted,
        ) == "blocked"

    asyncio.run(run())
    assert [request["action"] for request in received] == ["submit", "observe"]


def test_tracked_dsh_requires_matching_control_digest_before_retraction(tracked_bridge):
    state, received, replies = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    expected = sha256(b"prompt").hexdigest()
    replies.extend([
        {"status": "queued", "itemId": ITEM_ID, "digest": sha256(b"other").hexdigest()},
        {"status": "queued", "itemId": ITEM_ID, "digest": expected},
        {"status": "retracted", "itemId": ITEM_ID, "digest": expected},
    ])

    async def run():
        assert await driver.inspect_in_flight(
            DSH_SESSION_ID, MARKER, None, retract=True, control_digest=expected,
        ) == "unknown"
        assert await driver.inspect_in_flight(
            DSH_SESSION_ID, MARKER, None, retract=True, control_digest=expected,
        ) == "retracted"

    asyncio.run(run())
    assert [request["action"] for request in received] == ["observe", "observe", "retract"]
    assert received[-1]["itemId"] == ITEM_ID


def test_tracked_dsh_capability_loss_precedes_write_permission_check(tracked_bridge):
    state, received, _ = tracked_bridge
    driver = drivers((), dsh_state=state)["dsh"]
    state_path = Path(state)
    record = json.loads(state_path.read_text())
    del record["capabilities"]
    state_path.write_text(json.dumps(record))

    def permitted():
        pytest.fail("Capability must be resolved before attempting a write")

    async def run():
        assert (await driver.submit_batch(
            DSH_SESSION_ID, MARKER, "prompt", permitted=permitted,
        ))["status"] == "unsupported"
        assert (await driver.submit_tracked(DSH_SESSION_ID, MARKER, "prompt"))["status"] == "busy"
        assert await driver.update_batch(
            DSH_SESSION_ID, MARKER, ITEM_ID, "prompt", permitted=permitted,
        ) == "unsupported"
        assert (await driver.inspect_batch(DSH_SESSION_ID, MARKER, ITEM_ID)).status == "unknown"

    asyncio.run(run())
    assert received == []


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
        reader.join(timeout=PROCESS_START_TIMEOUT)
        assert ready_line == ["READY"], (
            f"Node wake plugin did not become ready: {ready_line!r}"
        )
        assert state_path.exists()

        ok = asyncio.run(
            dsh.submit_dsh(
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


def test_plain_wake_not_found_fails_one_lease_without_disabling_the_driver(tmp_path):
    """A 404 not_found is a definitive failure for that lease, never a driver-wide disable."""
    mode = {"behavior": "ok"}
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/wake"
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            received.append(body["sessionId"])
            if mode["behavior"] == "not_found":
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"not_found"}')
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
        available = drivers((), dsh_state=state_file)
        driver = available["dsh"]

        mode["behavior"] = "not_found"
        assert asyncio.run(driver("stale-session", None, "hi")) is False
        assert "dsh" in available, "one stale session must not disable the driver"

        mode["behavior"] = "ok"
        assert asyncio.run(driver(DSH_SESSION_ID, None, "hi")) is True
        assert received == ["stale-session", DSH_SESSION_ID]
    finally:
        server.shutdown()
        thread.join(timeout=5)
