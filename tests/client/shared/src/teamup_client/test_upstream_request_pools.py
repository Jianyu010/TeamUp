"""A burst reuses each pool's connections instead of opening one per request."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _upstream
from teamup_client._console import CONSOLE_REQUEST_SECONDS
from teamup_client.ipc import CALL_SECONDS, ClientError

LIMIT = _upstream.POOL_REQUESTS
KEPT = _upstream.REQUEST_KEEPALIVE_CONNECTIONS // _upstream.REQUEST_POOL_COUNT
MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


def held_upstream(started, release, order=None):
    order = [] if order is None else order

    async def handler(request):
        started.append(request.url.path)
        order.append(request.headers["authorization"].removeprefix("Bearer "))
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


def test_the_limits_fit_the_pool_and_the_shortest_caller():
    assert LIMIT < KEPT
    assert _upstream.POOL_WAIT_SECONDS + 10 < min(CALL_SECONDS, CONSOLE_REQUEST_SECONDS)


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


def test_a_busy_session_does_not_hold_up_another_sessions_send():
    """The backlog of one token is far longer than the queue the send has to wait in."""

    async def scenario():
        started, release, order = [], asyncio.Event(), []
        http, upstream = held_upstream(started, release, order)
        async with http, asyncio.TaskGroup() as group:
            for _ in range(LIMIT + 200):
                group.create_task(upstream.request("GET", "/backlog", "busy"))
            await until(lambda: len(started) == LIMIT)
            group.create_task(upstream.request("POST", MESSAGES, "light"))
            group.create_task(upstream.request("GET", "/later", "busy"))
            await asyncio.sleep(0)
            release.set()
        assert order.index("light") <= LIMIT + 1
        assert started[-1] == "/v1/later"  # One token's requests keep their order.
        assert len(order) == LIMIT + 202

    asyncio.run(scenario())


def test_a_turn_given_to_a_cancelled_request_goes_to_the_next():
    async def scenario():
        turns = _upstream._Turns(1)
        await turns.take("a")
        cancelled = asyncio.create_task(turns.take("a"))
        waiting = asyncio.create_task(turns.take("b"))
        await asyncio.sleep(0)
        turns.give_back()  # The first waiter has its turn but hasn't run yet.
        cancelled.cancel()
        async with asyncio.timeout(20):
            await waiting
        assert cancelled.cancelled()
        turns.give_back()
        async with asyncio.timeout(20):
            await turns.take("c")

    asyncio.run(scenario())
