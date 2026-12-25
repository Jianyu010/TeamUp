"""Closing the Client's connections ends the requests that still run on them (#846).

Contract: docs/modules/client-server-v1.md, "Idle connections", "Closing".
"""

import asyncio
import gc
import time
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import anyio
import pytest
from teamup_client import _upstream
from teamup_client.ipc import ClientError

# Far below the shortest limit that would end a running request by itself, which is 10 s,
# and far above the milliseconds that closing takes.
CLOSING_SECONDS = 5
MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


class SilentServer:
    """Accepts connections and reads, but answers only when told to."""

    def __init__(self):
        self.opened = 0
        self.open = 0
        self.bytes = b""
        self.answer = False

    async def serve(self, reader, writer):
        self.opened += 1
        self.open += 1
        try:
            while data := await reader.read(65536):
                self.bytes += data
                if self.answer:
                    # Late, so that requests that start together do not share a connection.
                    await asyncio.sleep(0.1)
                    writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}")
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


@asynccontextmanager
async def connected(config):
    """The Client's connections, which must close without waiting for any request's limit."""
    async with AsyncExitStack() as stack:
        yield await stack.enter_async_context(_upstream.connect(config))
        began = time.monotonic()
        await stack.aclose()
        assert time.monotonic() - began < CLOSING_SECONDS, "Closing waited for its requests"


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
            async with connected(config) as upstream:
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
            async with connected(config) as upstream:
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
            async with connected(config) as upstream:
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


def test_a_send_that_is_cut_off_inside_its_headers_is_unknown():
    """Bytes of it may have arrived, so it was not "not sent"."""

    async def scenario():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def reads_nothing(_reader, writer):
            writer.transport.pause_reading()
            started.set()
            try:
                await finish.wait()
            finally:
                writer.transport.abort()

        server = await asyncio.start_server(reads_nothing, "127.0.0.1", 0)
        async with server:
            config = SimpleNamespace(
                managed_ssh=None, server_socket=None, tls=True,
                server_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            )
            async with connected(config) as upstream:
                # More than the socket buffers hold, so the headers never go out in full.
                token = "t" * 32_000_000
                send = asyncio.create_task(
                    code(upstream.request("POST", MESSAGES, token, body={"text": "x"}))
                )
                async with asyncio.timeout(20):
                    await started.wait()
                client = upstream._request_clients[hash(token) % len(upstream._request_clients)]
                [connection] = client._transport._pool.connections
                await until(lambda: "ACTIVE" in connection.info())
                for _ in range(10):
                    await asyncio.sleep(0)
                assert not send.done()
            finish.set()  # A failure must not leave the server waiting.
            assert await finished([send]) == ["outcome_unknown"]

    asyncio.run(scenario())


@pytest.mark.parametrize("steps", range(12))
@pytest.mark.parametrize("cancels", [1, 3])
def test_cancelling_the_owner_during_closing_leaves_no_socket(steps, cancels):
    """The owner is cancelled at each step of closing connections in use."""

    async def scenario():
        async with silent("http") as (local, config):
            tasks = []
            close = asyncio.Event()

            async def own():
                async with _upstream.connect(config) as upstream:
                    tasks.extend(requests(upstream))
                    await close.wait()

            owner = asyncio.create_task(own())
            await until(lambda: local.bytes.count(b'"x"') == 4 and local.open == len(tasks))
            close.set()
            for _ in range(steps):
                await asyncio.sleep(0)
            closing = not owner.done()
            for _ in range(cancels):
                owner.cancel()
                await asyncio.sleep(0)
            await asyncio.wait({owner}, timeout=20)
            assert owner.cancelled() == closing, "The cancellation of the owner was lost"
            assert await finished(tasks) == ["outcome_unknown", "unavailable", "unavailable"] * 4
            await until(lambda: local.open == 0)

    gc.disable()  # Collecting a forgotten connection would close its socket.
    try:
        asyncio.run(scenario())
    finally:
        gc.enable()


@pytest.mark.parametrize("steps", range(12))
def test_cancelling_the_owner_during_closing_closes_every_idle_connection(steps):
    async def scenario():
        async with silent("http") as (local, config):
            local.answer = True
            close = asyncio.Event()
            ready = asyncio.Event()

            async def own():
                async with _upstream.connect(config) as upstream:
                    await asyncio.gather(
                        *(upstream.request("GET", "/rooms", "token") for _ in range(16))
                    )
                    ready.set()
                    await close.wait()

            owner = asyncio.create_task(own())
            async with asyncio.timeout(20):
                await ready.wait()
            assert local.open == 16
            close.set()
            for _ in range(steps):
                await asyncio.sleep(0)
            owner.cancel()
            await asyncio.wait({owner}, timeout=20)
            await until(lambda: local.open == 0)

    gc.disable()
    try:
        asyncio.run(scenario())
    finally:
        gc.enable()


@pytest.mark.parametrize("cancelled", [False, True], ids=["undisturbed", "owner-cancelled"])
def test_closing_waits_until_every_request_has_ended(monkeypatch, cancelled):
    """Also for one whose connection attempt takes long to give up."""

    async def scenario():
        connecting = 0

        async def slow_to_give_up(*_args, **_options):
            nonlocal connecting
            connecting += 1
            try:
                await asyncio.Event().wait()
            finally:
                with anyio.CancelScope(shield=True):
                    for _ in range(500):
                        await asyncio.sleep(0)

        monkeypatch.setattr(anyio, "connect_tcp", slow_to_give_up)
        async with silent("http") as (_, config):
            tasks = []
            close = asyncio.Event()

            async def own():
                async with _upstream.connect(config) as upstream:
                    tasks.extend(requests(upstream))
                    await close.wait()

            owner = asyncio.create_task(own())
            await until(lambda: tasks and connecting == len(tasks))
            close.set()
            if cancelled:
                for _ in range(20):
                    await asyncio.sleep(0)
                assert not owner.done()
                owner.cancel()
            await asyncio.wait({owner}, timeout=20)
            assert await finished(tasks) == ["not_sent", "unavailable", "unavailable"] * 4
            assert owner.cancelled() == cancelled

    asyncio.run(scenario())
