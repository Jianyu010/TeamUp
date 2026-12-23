"""Benchmark clients must not reuse a connection the Server is closing."""

import ast
import asyncio
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from tests.scenarios.perf import _http

PERF = Path(_http.__file__).parent
IDLE = uvicorn.Config(None).timeout_keep_alive


def test_every_benchmark_client_uses_the_shared_limits():
    checked = 0
    for path in PERF.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            if name == "httpx.Limits":
                assert path.name == "_http.py", f"{path.name}:{node.lineno}"
            if name == "httpx.AsyncClient":
                checked += 1
                assert any(k.arg == "limits" for k in node.keywords), (
                    f"{path.name}:{node.lineno}"
                )
    assert checked >= 10


async def _reuse_during_close(keepalive_expiry):
    """Send one request while the Server is about to close its idle connection.

    The client reads the first response late, as on a busy machine, so its idle
    timer runs behind. The Server is busy when its own timer fires, so the second
    request arrives after the decision to close and before the close itself.
    """
    late, sent = 0.6, threading.Event()

    async def app(scope, receive, send):
        assert scope["type"] == "http"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-length", b"2")],
            }
        )
        if not sent.is_set():
            loop, now = asyncio.get_running_loop(), time.monotonic()
            # Both calls and the idle timer are due when the first one returns.
            loop.call_at(loop.time() + IDLE - 0.05, time.sleep, 0.1)
            loop.call_at(loop.time() + IDLE - 0.04, time.sleep, 0.5)
            app.closing_at = now + IDLE
        await send({"type": "http.response.body", "body": b"ok"})
        sent.set()

    server = uvicorn.Server(
        uvicorn.Config(app, port=0, lifespan="off", log_level="error")
    )
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        pool = httpx.Limits(
            max_connections=4,
            max_keepalive_connections=4,
            keepalive_expiry=keepalive_expiry,
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", limits=pool, trust_env=False
        ) as client:

            async def fall_behind():
                while not sent.is_set():
                    await asyncio.sleep(0)
                time.sleep(late)  # noqa: ASYNC251 - block this loop on purpose

            await asyncio.gather(client.get("/"), fall_behind())
            await asyncio.sleep(app.closing_at + 0.3 - time.monotonic())
            return (await client.get("/")).status_code
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)


def test_equal_idle_limits_can_drop_a_request():
    with pytest.raises((httpx.ReadError, httpx.RemoteProtocolError)):
        asyncio.run(_reuse_during_close(IDLE))


def test_benchmark_limits_never_reuse_a_closing_connection():
    assert asyncio.run(_reuse_during_close(_http.IDLE_REUSE_SECONDS)) == 200
