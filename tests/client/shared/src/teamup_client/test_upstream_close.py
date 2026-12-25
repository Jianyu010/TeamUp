"""Closing the Client's connections ends the requests that still run on them (#846).

Contract: docs/modules/client-server-v1.md, "Idle connections", "Closing".
"""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import anyio
from teamup_client import _upstream
from teamup_client.ipc import ClientError

MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


class SilentServer:
    """Accepts connections and reads, but never answers."""

    def __init__(self):
        self.opened = 0
        self.open = 0
        self.bytes = b""

    async def serve(self, reader, writer):
        self.opened += 1
        self.open += 1
        try:
            while data := await reader.read(65536):
                self.bytes += data
        except ConnectionError:
            pass
        finally:
            self.open -= 1
            writer.close()


@asynccontextmanager
async def silent(scheme):
    local = SilentServer()
    server = await asyncio.start_server(local.serve, "127.0.0.1", 0)
    try:
        yield local, SimpleNamespace(
            managed_ssh=None, server_socket=None, tls=True,
            server_url=f"{scheme}://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        )
    finally:
        server.close()


async def until(ready):
    async with asyncio.timeout(20):
        while not ready():
            await asyncio.sleep(0.01)


async def code(operation):
    try:
        await operation
    except ClientError as error:
        return error.code
    return "answered"


async def open_events(upstream):
    async with upstream.events("token"):
        pass


def requests(upstream, count=4):
    """The same number of sends, reads and event streams, each running in its own task."""
    return [
        asyncio.create_task(code(operation))
        for _ in range(count)
        for operation in (
            upstream.request("POST", MESSAGES, "token", body={"text": "x"}),
            upstream.request("GET", "/rooms", "token"),
            open_events(upstream),
        )
    ]


async def finished(tasks):
    """What the requests answered by the time the connections were closed."""
    try:
        assert all(task.done() for task in tasks), "A request outlived its connections"
        return [task.result() for task in tasks]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_closing_ends_a_request_that_is_still_in_its_tls_handshake():
    """The Server never answers the handshake, so every socket is open and none is ready."""

    async def scenario():
        async with silent("https") as (local, config):
            async with _upstream.connect(config) as upstream:
                tasks = requests(upstream)
                await until(lambda: local.open == len(tasks))
            assert await finished(tasks) == ["not_sent", "unavailable", "unavailable"] * 4
            await until(lambda: local.open == 0)
            assert local.opened == len(tasks)

    asyncio.run(scenario())


def test_a_closed_pool_opens_no_new_connection(monkeypatch):
    connect_tcp = anyio.connect_tcp

    async def scenario():
        go = asyncio.Event()
        connecting = 0

        async def held(*args, **options):
            nonlocal connecting
            connecting += 1
            await go.wait()
            return await connect_tcp(*args, **options)

        monkeypatch.setattr(anyio, "connect_tcp", held)
        async with silent("http") as (local, config):
            async with _upstream.connect(config) as upstream:
                tasks = requests(upstream)
                await until(lambda: connecting == len(tasks))
            go.set()
            assert await finished(tasks) == ["not_sent", "unavailable", "unavailable"] * 4
            # Nor does a request that starts now.
            assert await code(upstream.request("POST", MESSAGES, "token", body={})) == "not_sent"
            assert await code(upstream.request("GET", "/rooms", "token")) == "unavailable"
            assert await code(open_events(upstream)) == "unavailable"
            assert (connecting, local.opened) == (len(tasks), 0)

    asyncio.run(scenario())


def test_a_send_that_may_have_arrived_is_unknown_and_a_waiting_one_was_not_sent():
    async def scenario():
        async with silent("http") as (local, config):
            async with _upstream.connect(config) as upstream:
                written = [
                    asyncio.create_task(
                        code(upstream.request("POST", MESSAGES, "token", body={"text": "written"}))
                    )
                    for _ in range(_upstream.POOL_CONNECTIONS)
                ]
                await until(lambda: local.bytes.count(b'"written"') == len(written))
                waiting = asyncio.create_task(
                    code(upstream.request("POST", MESSAGES, "token", body={"text": "waiting"}))
                )
                await asyncio.sleep(0)
            assert await finished(written) == ["outcome_unknown"] * len(written)
            assert await finished([waiting]) == ["not_sent"]
            await until(lambda: local.open == 0)
            assert local.opened == len(written)
            assert local.bytes.count(b'"written"') == len(written), "A send was repeated"
            assert b'"waiting"' not in local.bytes

    asyncio.run(scenario())


def test_a_caller_that_is_cancelled_is_still_cancelled():
    async def scenario():
        async with silent("http") as (local, config), AsyncExitStack() as stack:
            upstream = await stack.enter_async_context(_upstream.connect(config))
            [send, read, stream] = tasks = requests(upstream, 1)
            await until(lambda: local.open == len(tasks))
            for task in (send, read):
                task.cancel()
            await asyncio.wait({send, read})
            assert send.cancelled() and read.cancelled() and not stream.done()
            await stack.aclose()
            assert stream.done()
            await until(lambda: local.open == 0)

    asyncio.run(scenario())
