"""A request never goes out on a connection that is to be closed (#845).

Contract: docs/modules/client-server-v1.md, "Idle connections".
"""

import asyncio
import select
import socket
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from httpcore._async import http11
from teamup_client import _upstream
from teamup_client.ipc import ClientError

MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"
ANSWER = b'HTTP/1.1 200 OK\r\ncontent-length: 11\r\n\r\n{"ok":true}'


class LocalServer:
    """Real sockets. Counts what arrives, whole requests and loose bytes."""

    def __init__(self):
        self.opened = 0
        self.received = []
        self.partial = 0
        self.held = {}
        self.sockets = []

    async def serve(self, reader, writer):
        self.opened += 1
        self.sockets.append(writer.get_extra_info("socket"))
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = [
                    int(line.split(b":")[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ]
                await reader.readexactly(sum(length))
                path = head.split(b" ", 2)[1].decode().removeprefix("/v1")
                self.received.append(path)
                if path in self.held:
                    await self.held[path].wait()
                writer.write(ANSWER)
                await writer.drain()
        except asyncio.IncompleteReadError as error:
            self.partial += len(error.partial)
        except ConnectionError:
            pass
        finally:
            writer.close()


@asynccontextmanager
async def connected():
    local = LocalServer()
    server = await asyncio.start_server(local.serve, "127.0.0.1", 0)
    try:
        config = SimpleNamespace(
            managed_ssh=None, server_socket=None, tls=True,
            server_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        )
        async with _upstream.connect(config) as upstream:
            yield local, upstream
    finally:
        for gate in local.held.values():
            gate.set()
        server.close()


async def until(ready):
    async with asyncio.timeout(20):
        while not ready():
            await asyncio.sleep(0)


@pytest.fixture
def clock(monkeypatch):
    """The clock the pool reads. A stall is a step of it, so no test waits for one."""
    clock = SimpleNamespace(now=1000.0, readings=0)

    def monotonic():
        clock.readings += 1
        return clock.now

    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=monotonic))
    return clock


def pool_of(upstream, token):
    clients = upstream._request_clients
    return clients[hash(token) % len(clients)]._transport._pool


async def two_idle_connections(local, upstream):
    for path in ("/one", "/two"):
        local.held[path] = asyncio.Event()
    requests = []
    for path in ("/one", "/two"):
        requests.append(asyncio.create_task(upstream.request("GET", path, "token")))
        await until(lambda path=path: path in local.received)
    for gate in local.held.values():
        gate.set()
    await asyncio.gather(*requests)
    local.held.clear()
    local.received.clear()
    assert local.opened == 2
    return pool_of(upstream, "token").connections


def stall_before_use(connection):
    """Hold the request that was given this connection before it starts to use it."""
    begin = connection.handle_async_request
    waiting, go = asyncio.Event(), asyncio.Event()

    async def held(request):
        waiting.set()
        await go.wait()
        return await begin(request)

    connection.handle_async_request = held
    return waiting, go


async def send_while_another_request_clears_expired_connections(clock, *, begun=None, steps=None):
    """A send has a connection, the idle limit passes, and another request then clears
    the expired connections out.

    With ``begun``, the send starts to use its connection that many steps of the event
    loop before the other request decides. Without it, the send starts after the decision
    and gets ``steps`` steps before the first connection closes. Otherwise the close
    waits until the Server has the whole request.

    Returns what the send answered, how often the Server received it, and how many bytes
    of an incomplete request the Server received.
    """
    async with connected() as (local, upstream):
        first, second = await two_idle_connections(local, upstream)
        local.held["/busy"] = asyncio.Event()
        busy = asyncio.create_task(upstream.request("GET", "/busy", "token"))
        await until(lambda: "/busy" in local.received)  # Takes the first connection.

        # The Server answers the send only after the close, so the answer cannot hide it.
        local.held[MESSAGES] = asyncio.Event()
        waiting, go = stall_before_use(second)
        send = asyncio.create_task(
            upstream.request("POST", MESSAGES, "token", body={"text": "x"})
        )
        async with asyncio.timeout(20):
            await waiting.wait()
        local.held["/busy"].set()
        await busy
        assert first.is_idle() and second.is_idle()

        close_first = first.aclose

        async def slow_close():
            go.set()
            if steps is None:
                await until(lambda: MESSAGES in local.received)
            else:
                for _ in range(steps):
                    await asyncio.sleep(0)
            await close_first()

        first.aclose = slow_close
        if begun is not None:
            go.set()
            for _ in range(begun):
                await asyncio.sleep(0)
        clock.now += _upstream.IDLE_REUSE_SECONDS + 0.5
        async with asyncio.timeout(20):
            assert await upstream.request("GET", "/other", "token") == {"ok": True}
            local.held[MESSAGES].set()
            try:
                outcome = await send
            except ClientError as error:
                outcome = error.code
        assert first.is_closed()
    assert clock.readings, "HTTPX did not read the patched clock"
    return outcome, local.received.count(MESSAGES), local.partial


SENT_ONCE = ({"ok": True}, 1, 0)


@pytest.mark.parametrize("steps", [*range(12), None])
def test_a_send_survives_its_connection_expiring_before_it_starts(clock, steps):
    """From a close before the send starts, through one in the middle of its writing, to
    one after the Server has received all of it."""
    assert asyncio.run(
        send_while_another_request_clears_expired_connections(clock, steps=steps)
    ) == SENT_ONCE


@pytest.mark.parametrize("begun", range(8))
def test_a_connection_does_not_expire_once_a_send_has_started_to_use_it(clock, begun):
    assert asyncio.run(
        send_while_another_request_clears_expired_connections(clock, begun=begun)
    ) == SENT_ONCE


def test_a_request_that_stalls_past_the_idle_limit_takes_another_connection(clock):
    """No other request is needed: the one that stalled sees the limit itself."""

    async def scenario():
        async with connected() as (local, upstream):
            await upstream.request("GET", "/one", "token")
            [connection] = pool_of(upstream, "token").connections
            waiting, go = stall_before_use(connection)
            send = asyncio.create_task(
                upstream.request("POST", MESSAGES, "token", body={"text": "x"})
            )
            async with asyncio.timeout(20):
                await waiting.wait()
            clock.now += _upstream.IDLE_REUSE_SECONDS + 0.5
            go.set()
            assert await send == {"ok": True}
            assert connection.is_closed()
            assert len(pool_of(upstream, "token").connections) == 1
        assert (local.opened, local.received) == (2, ["/one", MESSAGES])

    asyncio.run(scenario())


class Watched:
    """A connection of the Client, with the number of writes to it and its Server's side."""

    def __init__(self, local, connection):
        self.stream = connection._connection._network_stream
        port = self.stream.get_extra_info("client_addr")[1]
        [self._server] = [s for s in local.sockets if s.getpeername()[1] == port]
        self.writes = 0
        write = self.stream.write

        async def counted(*args, **options):
            self.writes += 1
            await write(*args, **options)

        self.stream.write = counted

    def drop(self):
        """The Server closes the connection, and the Client's machine knows it."""
        self._server.shutdown(socket.SHUT_WR)
        assert select.select([self.stream.get_extra_info("socket")], [], [], 20)[0]


def check_dropped_before_the_write(dropped, writes_then, outcomes):
    """A send that had not begun to write went elsewhere. One that had cannot know."""
    for connection, then, outcome in zip(dropped, writes_then, outcomes, strict=True):
        if then == 0:
            assert (outcome, connection.writes) == ({"ok": True}, 0)


async def outcome_of(operation):
    try:
        return await operation
    except ClientError as error:
        return error.code


@pytest.mark.parametrize("cleanup", [False, True], ids=["alone", "beside-another-request"])
@pytest.mark.parametrize("steps", range(10))
def test_a_send_leaves_a_connection_the_server_drops_after_its_answer(monkeypatch, steps, cleanup):
    """The send waits for the connection, gets it with the answer to the request before,
    and the Server, which closes after some answers, drops it that many steps later."""
    monkeypatch.setattr(_upstream, "POOL_CONNECTIONS", 1)

    async def scenario():
        async with connected() as (local, upstream):
            await upstream.request("GET", "/one", "token")
            [connection] = pool_of(upstream, "token").connections
            watched = Watched(local, connection)
            local.held["/busy"] = asyncio.Event()
            busy = asyncio.create_task(upstream.request("GET", "/busy", "token"))
            await until(lambda: "/busy" in local.received)
            watched.writes = 0
            send = asyncio.create_task(
                outcome_of(upstream.request("POST", MESSAGES, "token", body={"text": "x"}))
            )
            await asyncio.sleep(0)
            local.held["/busy"].set()
            await until(connection.is_idle)
            for _ in range(steps):
                await asyncio.sleep(0)
            writes = watched.writes
            watched.drop()
            async with asyncio.timeout(20):
                if cleanup:
                    await upstream.request("GET", "/other", "token")
                await busy
                check_dropped_before_the_write([watched], [writes], [await send])
        assert local.received.count(MESSAGES) == 1
        return writes

    writes = asyncio.run(scenario())
    assert steps or not writes, "The drop came too late to show anything"


@pytest.mark.parametrize("steps", range(6))
def test_sends_leave_the_connections_of_a_server_that_restarts(steps):
    """The Server closes all its idle connections while a burst of sends begins."""
    count = 8

    async def scenario():
        async with connected() as (local, upstream):
            local.held["/warm"] = asyncio.Event()
            warm = [
                asyncio.create_task(upstream.request("GET", "/warm", "token"))
                for _ in range(count)
            ]
            await until(lambda: len(local.received) == count)
            local.held["/warm"].set()
            await asyncio.gather(*warm)
            watched = [
                Watched(local, connection) for connection in pool_of(upstream, "token").connections
            ]
            assert len(watched) == count
            sends = [
                asyncio.create_task(
                    outcome_of(upstream.request("POST", MESSAGES, "token", body={"text": "x"}))
                )
                for _ in range(count)
            ]
            for _ in range(steps):
                await asyncio.sleep(0)
            began = sum(connection.writes > 0 for connection in watched)
            for connection in watched:
                connection.drop()
            async with asyncio.timeout(20):
                outcomes = await asyncio.gather(*sends)
            # Only a send that had begun to write may be unknown.
            assert outcomes.count({"ok": True}) >= count - began
            assert sum(connection.writes > 0 for connection in watched) == began
            assert steps or not began, "The drop came too late to show anything"

    asyncio.run(scenario())


def test_a_server_that_drops_every_new_connection_causes_an_error():
    """The Client does not go on looking for a connection that stays open."""

    async def scenario():
        opened = 0

        async def drop(_reader, writer):
            nonlocal opened
            opened += 1
            writer.close()

        server = await asyncio.start_server(drop, "127.0.0.1", 0)
        async with server:
            config = SimpleNamespace(
                managed_ssh=None, server_socket=None, tls=True,
                server_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            )
            async with _upstream.connect(config) as upstream, asyncio.timeout(20):
                assert await outcome_of(
                    upstream.request("POST", MESSAGES, "token", body={"text": "x"})
                ) == "outcome_unknown"
                assert await outcome_of(upstream.request("GET", "/rooms", "token")) == "unavailable"
        assert opened == 3  # One for the send, and two because a GET is repeated once.

    asyncio.run(scenario())


def test_a_connection_within_the_idle_limit_is_still_reused(clock):
    async def scenario():
        async with connected() as (local, upstream):
            for _ in range(5):
                await upstream.request("POST", MESSAGES, "token", body={"text": "x"})
                clock.now += _upstream.IDLE_REUSE_SECONDS - 0.1
        assert (local.opened, len(local.received)) == (1, 5)

    asyncio.run(scenario())


def test_httpcore_still_calls_the_methods_the_client_overrides(monkeypatch):
    """A later httpcore that stops calling one would silently undo #845 or #846."""
    called = set()
    overrides = [
        (_upstream._Pool, "create_connection"),
        (_upstream._Connection, "has_expired"),
        (_upstream._Connection, "handle_async_request"),
        (_upstream._Network, "connect_tcp"),
    ]

    def record(owner, name):
        original = getattr(owner, name)

        def recorded(self, *args, **options):
            # The Client's own call of has_expired says nothing about httpcore.
            if sys._getframe(1).f_globals["__name__"].startswith("httpcore."):
                called.add(name)
            return original(self, *args, **options)

        monkeypatch.setattr(owner, name, recorded)

    for owner, name in overrides:
        record(owner, name)

    async def scenario():
        async with connected() as (_, upstream):
            for _ in range(2):
                await upstream.request("GET", "/rooms", "token")

    asyncio.run(scenario())
    missing = [name for _, name in overrides if name not in called]
    assert not missing, f"httpcore no longer calls {missing}; review teamup_client._upstream"
