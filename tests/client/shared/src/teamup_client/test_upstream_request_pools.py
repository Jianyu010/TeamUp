"""A burst reuses each pool's connections instead of opening one per request."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _upstream
from teamup_client.ipc import ClientError

LIMIT = _upstream.POOL_REQUESTS
KEPT = _upstream.REQUEST_KEEPALIVE_CONNECTIONS // _upstream.REQUEST_POOL_COUNT
MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


def held_upstream(started, release):
    async def handler(request):
        started.append(request.url.path)
        await release.wait()
        return httpx.Response(200, json={"ok": True})

    http = httpx.AsyncClient(
        base_url="https://teamup.example.test", transport=httpx.MockTransport(handler)
    )
    return http, _upstream.Upstream([http], http)


async def until(ready):
    async with asyncio.timeout(20):
        while not ready():
            await asyncio.sleep(0.01)


def test_the_limit_stays_below_the_connections_a_pool_keeps():
    assert LIMIT < KEPT


def test_a_burst_on_one_pool_reuses_its_connections():
    """Real sockets and the Client's own pools: count what the Server accepts."""
    opened = busy = most_busy = 0
    burst = 3 * KEPT

    async def serve(reader, writer):
        nonlocal opened, busy, most_busy
        opened += 1
        try:
            while True:
                await reader.readuntil(b"\r\n\r\n")
                busy += 1
                most_busy = max(most_busy, busy)
                await asyncio.sleep(0.005)
                busy -= 1
                writer.write(b'HTTP/1.1 200 OK\r\ncontent-length: 11\r\n\r\n{"ok":true}')
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def scenario():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        async with server:
            config = SimpleNamespace(
                managed_ssh=None, server_socket=None, tls=True,
                server_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            )
            async with _upstream.connect(config) as upstream:
                for _ in range(4):
                    # One token, so every request lands on the same pool.
                    results = await asyncio.gather(
                        *(upstream.request("GET", "/rooms", "token") for _ in range(burst))
                    )
                    assert results == [{"ok": True}] * burst

    asyncio.run(scenario())
    assert most_busy <= LIMIT
    # Twice the limit: a pause of over 5 s expires idle connections once.
    assert opened <= KEPT, f"{opened} connections for {4 * burst} requests"


@pytest.mark.parametrize(
    ("method", "path", "code"),
    [("POST", MESSAGES, "not_sent"), ("GET", "/rooms", "unavailable")],
)
def test_a_request_that_never_gets_its_turn_was_not_sent(monkeypatch, method, path, code):
    async def scenario():
        started, release = [], asyncio.Event()
        http, upstream = held_upstream(started, release)
        async with http, asyncio.TaskGroup() as group:
            for _ in range(LIMIT):
                group.create_task(upstream.request("GET", "/held", "token"))
            await until(lambda: len(started) == LIMIT)
            monkeypatch.setattr(_upstream, "POOL_WAIT_SECONDS", 0.01)
            with pytest.raises(ClientError) as failed:
                async with asyncio.timeout(20):
                    await upstream.request(method, path, "token")
            release.set()
        assert failed.value.code == code
        assert started == ["/v1/held"] * LIMIT

    asyncio.run(scenario())


def test_failed_and_cancelled_requests_give_their_turn_back():
    async def scenario():
        started, release = [], asyncio.Event()
        http, upstream = held_upstream(started, release)
        async with http:
            tasks = [
                asyncio.create_task(upstream.request("GET", "/held", "token"))
                for _ in range(2 * LIMIT)
            ]
            await until(lambda: len(started) == LIMIT)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            release.set()
            async with asyncio.timeout(20):
                await asyncio.gather(
                    *(upstream.request("GET", "/after", "token") for _ in range(2 * LIMIT))
                )
        assert started.count("/v1/after") == 2 * LIMIT

    asyncio.run(scenario())
