"""Benchmark clients must not reuse a connection the Server is closing."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
from httpcore._async import http11
from teamup_server.http_limits import IDLE_CONNECTION_SECONDS

from tests.scenarios.perf import _http

PERF = Path(_http.__file__).parent
IDLE = IDLE_CONNECTION_SECONDS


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


async def _request_after(idle, keepalive_expiry, monkeypatch):
    """Send a second request after ``idle`` seconds on HTTPX's clock.

    The Server closes any reused connection without answering, as when a request
    meets its idle close. Only HTTPX's clock moves, so no real waiting decides the
    result. Returns the status and the number of connections.
    """
    now, readings, connections = 1000.0, 0, 0

    def monotonic():
        nonlocal readings
        readings += 1
        return now

    async def serve(reader, writer):
        nonlocal connections
        connections += 1
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=monotonic))
    pool = httpx.Limits(
        max_connections=4,
        max_keepalive_connections=4,
        keepalive_expiry=keepalive_expiry,
    )
    async with (
        asyncio.timeout(10),
        await asyncio.start_server(serve, "127.0.0.1", 0) as server,
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            limits=pool,
            trust_env=False,
        ) as client,
    ):
        assert (await client.get("/")).status_code == 200
        # If HTTPX reads its clock elsewhere one day, this test must not pass quietly.
        assert readings, "HTTPX did not read the patched clock"
        now += idle
        try:
            status = (await client.get("/")).status_code
        except (httpx.ReadError, httpx.RemoteProtocolError):
            status = None
        return status, connections


def test_equal_idle_limits_reuse_a_connection_the_server_may_be_closing(monkeypatch):
    almost = IDLE - 0.1
    assert asyncio.run(_request_after(almost, IDLE, monkeypatch)) == (None, 1)


def test_the_shared_limits_open_a_new_connection_instead(monkeypatch):
    almost, expiry = IDLE - 0.1, _http.limits().keepalive_expiry
    assert asyncio.run(_request_after(almost, expiry, monkeypatch)) == (200, 2)


def test_the_shared_limits_stay_well_below_the_servers_idle_limit():
    # The same 3 s the Client keeps (Client-Server v1, "Idle connections").
    # Measured against this Server's limit, not the 5 s of older Servers, because the
    # benchmarks only ever run against the current Server.
    assert 0 < _http.limits().keepalive_expiry <= IDLE - 3
