"""NP-09 connection freshness and bounded diagnostics on a loopback transport."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from tests.scenarios.perf import __main__ as perf
from tests.scenarios.perf.task_pressure import TaskTraffic, http_client


def test_tracer_retires_idle_connections_before_server_expiry():
    async def scenario():
        connections = 0

        async def serve(reader, writer):
            nonlocal connections
            connections += 1
            try:
                await reader.readuntil(b"\r\n\r\n")
                # Model the stale socket race. A second request reaching
                # this connection gets no response and must not be retried.
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
                await reader.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError:
                return
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(serve, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            server = SimpleNamespace(url=f"http://127.0.0.1:{port}", verify=True)
            async with http_client(server, tracer=True) as client:
                await client.get("/first")
                await asyncio.sleep(2.2)
                await client.get("/next")
            assert connections == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("fresh", [True, False])
def test_tracer_transport_error_preserves_context_without_retry(
    fresh, monkeypatch, tmp_path, inline_perf_children
):
    calls = 0

    async def fail(request):
        nonlocal calls
        calls += 1
        trace = request.extensions["trace"]
        if fresh:
            await trace("connection.connect_tcp.started", {})
        await trace("http11.send_request_headers.started", {})
        raise httpx.ReadError("sensitive details")

    async def scenario(ws, quick, profile):
        server = SimpleNamespace(
            proc=SimpleNamespace(returncode=lambda: None if fresh else 17)
        )
        member = SimpleNamespace(token="sensitive header")
        path = "/sensitive"
        payload = {"text": "sensitive"}
        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(fail), base_url="http://example.invalid"
            ) as client,
            asyncio.TaskGroup() as group,
        ):
            traffic = TaskTraffic(client, server=server, phase="seed-join")
            group.create_task(traffic.action(path, "join", member, json=payload))

    out = tmp_path / "perf.json"
    monkeypatch.setattr(
        perf, "benchmark_registry", lambda _: {"NP-09-tracer-off": ("Error", scenario)}
    )
    assert perf.main(["--suite", "weekly", "--out", str(out)]) == 1
    assert calls == 1
    [verdict] = json.loads(out.read_text())["scenarios"]
    assert verdict["status"] == "error"
    detail = verdict["detail"]
    assert "seed-join POST join: ReadError" in detail
    assert (
        "server=running, connection=new"
        if fresh
        else "server=exit=17, connection=reused"
    ) in detail
    assert "sensitive" not in detail
