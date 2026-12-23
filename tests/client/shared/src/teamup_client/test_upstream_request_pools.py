"""A burst reuses each pool's connections instead of opening one per request."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client import _upstream
from teamup_client._console import CONSOLE_REQUEST_SECONDS
from teamup_client.ipc import CALL_SECONDS, ClientError

LIMIT = _upstream.POOL_CONNECTIONS
MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


class LocalServer:
    """Real sockets, because the limit lives in the Client's own connection pools."""

    def __init__(self):
        self.opened = 0
        self.paths = []
        self.answer_seconds = 0.005
        self.release = asyncio.Event()

    async def serve(self, reader, writer):
        self.opened += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                self.paths.append(head.split(b" ", 2)[1].decode())
                length = [
                    int(line.split(b":")[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ]
                await reader.readexactly(sum(length))
                await self.release.wait()
                await asyncio.sleep(self.answer_seconds)
                writer.write(b'HTTP/1.1 200 OK\r\ncontent-length: 11\r\n\r\n{"ok":true}')
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


@asynccontextmanager
async def connected():
    local = LocalServer()
    server = await asyncio.start_server(local.serve, "127.0.0.1", 0)
    async with server:
        config = SimpleNamespace(
            managed_ssh=None, server_socket=None, tls=True,
            server_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        )
        try:
            async with _upstream.connect(config) as upstream:
                yield local, upstream
        finally:
            local.release.set()  # A failed test must not leave the server holding requests.


async def until(ready):
    async with asyncio.timeout(20):
        while not ready():
            await asyncio.sleep(0.01)


def test_a_stuck_pool_answers_before_the_shortest_caller_gives_up():
    assert _upstream.POOL_WAIT_SECONDS < min(CALL_SECONDS, CONSOLE_REQUEST_SECONDS)


def test_a_moving_queue_is_not_cut_off_at_the_wait_limit(monkeypatch):
    """The limit restarts whenever a connection frees up, so only a stuck pool reaches it."""
    monkeypatch.setattr(_upstream, "POOL_WAIT_SECONDS", 1)

    async def scenario():
        async with connected() as (local, upstream):
            local.release.set()
            local.answer_seconds = 0.4
            began = asyncio.get_running_loop().time()
            await asyncio.gather(
                *(upstream.request("GET", "/rooms", "token") for _ in range(5 * LIMIT))
            )
            assert asyncio.get_running_loop().time() - began > 1.5
        assert len(local.paths) == 5 * LIMIT

    asyncio.run(scenario())


def test_a_burst_on_one_pool_reuses_its_connections():
    async def scenario():
        burst = 3 * LIMIT
        async with connected() as (local, upstream):
            local.release.set()
            for _ in range(4):
                # One token, so every request lands on the same pool.
                results = await asyncio.gather(
                    *(upstream.request("GET", "/rooms", "token") for _ in range(burst))
                )
                assert results == [{"ok": True}] * burst
        # Twice the limit: a pause of over 5 s expires idle connections once.
        assert local.opened <= 2 * LIMIT, f"{local.opened} connections for {4 * burst} requests"

    asyncio.run(scenario())


@pytest.mark.parametrize("read_seconds", [10, 30], ids=["usual", "windows"])
@pytest.mark.parametrize(
    ("method", "path", "code"),
    [("POST", MESSAGES, "not_sent"), ("GET", "/rooms", "unavailable")],
)
def test_a_request_that_never_gets_a_connection_was_not_sent(
    monkeypatch, method, path, code, read_seconds
):
    monkeypatch.setattr(_upstream, "SERVER_READ_SECONDS", read_seconds)
    # Set before connecting. The held requests have connections, so only the late one waits.
    monkeypatch.setattr(_upstream, "POOL_WAIT_SECONDS", 0.5)

    async def scenario():
        async with connected() as (local, upstream), asyncio.TaskGroup() as group:
            for _ in range(LIMIT):
                group.create_task(upstream.request("GET", "/held", "token"))
            await until(lambda: len(local.paths) == LIMIT)
            with pytest.raises(ClientError) as failed:
                async with asyncio.timeout(5):
                    await upstream.request(method, path, "token")
            local.release.set()
        assert failed.value.code == code
        assert isinstance(failed.value, _upstream.NoTurn) == (method == "GET")
        assert local.paths == ["/v1/held"] * LIMIT

    asyncio.run(scenario())


def test_cancelled_requests_free_their_connections():
    async def scenario():
        async with connected() as (local, upstream):
            tasks = [
                asyncio.create_task(upstream.request("GET", "/held", "token"))
                for _ in range(2 * LIMIT)
            ]
            await until(lambda: len(local.paths) == LIMIT)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            local.release.set()
            async with asyncio.timeout(20):
                await asyncio.gather(
                    *(upstream.request("GET", "/after", "token") for _ in range(2 * LIMIT))
                )
        assert local.paths.count("/v1/after") == 2 * LIMIT

    asyncio.run(scenario())
