"""Cancelled calls never leave a stuck connection (docs/modules/client-server-v1.md,
"Cancelled calls and pool capacity", #871; contract in pull request 988).

One test per simple use case 1.1 to 1.5, driven through the Client's public connection:
``_upstream.connect(config)`` against a local loopback HTTP/1.1 Server and
``upstream.request(...)``. The pool's own view (``AsyncConnectionPool.connections`` and each
connection's ``info()``) is read only to count the stuck ``CONNECTING`` connections the
contract names; reaching the pool from the ``Upstream`` goes through the httpx transport.
Waits are for events the Server or the pool can show, never fixed times, except a short
settle that ends as soon as a count is stable. The last test guards the parts of
``httpcore`` the fix reaches into. Nothing touches a real profile, Server or data.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpcore
import pytest
from teamup_client import _upstream

LIMIT = _upstream.POOL_CONNECTIONS  # 32
ROOM = "00000000-0000-4000-8000-000000000001"
SEND = f"/rooms/{ROOM}/messages"
ANSWER = json.dumps({"ok": True}).encode()
HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(ANSWER)


class LocalServer:
    """Accepts connections, counts open sockets, bytes and requests, and can hold answers."""

    def __init__(self):
        self.writers: dict[int, asyncio.StreamWriter] = {}  # by the Client's port
        self.received: dict[int, int] = {}  # every byte, also of half a request; kept after the close
        self.closed: list[int] = []
        self.requests: list[tuple[str, str]] = []  # ("METHOD path", client_message_id or "")
        self.hold = False
        self.release = asyncio.Event()
        self.release.set()

    def hold_answers(self):
        self.hold = True
        self.release = asyncio.Event()

    def release_answers(self):
        self.hold = False
        self.release.set()

    def served(self, prefix: str) -> int:
        return sum(1 for request in self.requests if request[0].startswith(prefix))

    async def drop(self, port):
        """Close the Server's side of one connection; the Client will see the FIN."""
        writer = self.writers[port]
        writer.close()
        await writer.wait_closed()

    async def serve(self, reader, writer):
        port = writer.get_extra_info("peername")[1]
        self.writers[port] = writer
        self.received[port] = 0
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                self.received[port] += len(head)
                body = b""
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        body = await reader.readexactly(int(line.split(b":")[1]))
                self.received[port] += len(body)
                first = head.split(b"\r\n")[0].decode()
                method, path = first.split(" ")[0], first.split(" ")[1]
                message_id = ""
                if body:
                    with_suppress = json.loads(body) if body.startswith(b"{") else {}
                    message_id = with_suppress.get("client_message_id", "")
                self.requests.append((f"{method} {path}", message_id))
                if self.hold:
                    await self.release.wait()
                writer.write(HEAD + ANSWER)
                await writer.drain()
        except asyncio.IncompleteReadError as end:
            self.received[port] += len(end.partial)
        except ConnectionError:
            self.received[port] += len(reader._buffer)  # what a reset connection leaves unread
        finally:
            self.closed.append(port)
            del self.writers[port]
            writer.close()


@asynccontextmanager
async def connected():
    """A local Server and the Client's public connection to it."""
    local = LocalServer()
    server = await asyncio.start_server(local.serve, "127.0.0.1", 0)
    config = SimpleNamespace(
        managed_ssh=None, server_socket=None, tls=True,
        server_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
    )
    try:
        async with _upstream.connect(config) as upstream:
            yield local, upstream
    finally:
        local.release_answers()
        server.close()


def pool_of(upstream, token="token"):
    """The request pool behind the Client's connection for ``token``: the Client spreads
    requests over several httpx clients by token; httpcore's pool sits in the transport."""
    clients = upstream._request_clients
    return clients[hash(token) % len(clients)]._transport._pool


def stuck(pool) -> int:
    """Connections left in the CONNECTING state, which never become usable again."""
    return sum(1 for connection in pool.connections if connection.info() == "CONNECTING")


async def until(predicate, *, what: str, timeout: float = 10, pause: float = 0.005):
    """Wait for an event the Server or the pool can show. ``pause=0`` yields one loop turn at
    a time, for windows that last a single turn."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(pause)
    assert predicate(), what


async def get(upstream, path):
    return await upstream.request("GET", path, "token")


async def send(upstream, message_id):
    return await upstream.request("POST", SEND, "token", body={"client_message_id": message_id, "text": "x"})


async def cancelled(task):
    with pytest.raises(asyncio.CancelledError):
        await task


async def usable(local, upstream) -> int:
    """How many requests reach the Server at once: the pool's usable capacity."""
    local.hold_answers()
    probes = [asyncio.create_task(get(upstream, f"/probe-{n}")) for n in range(LIMIT)]
    try:
        deadline = asyncio.get_running_loop().time() + 0.5
        last = -1
        while True:
            served = local.served("GET /v1/probe-")
            if served >= LIMIT:
                break
            now = asyncio.get_running_loop().time()
            if served != last:
                last, deadline = served, now + 0.5
            elif now >= deadline:
                break
            await asyncio.sleep(0.01)
        return local.served("GET /v1/probe-")
    finally:
        local.release_answers()
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)


def test_1_1_cancelled_32_times_during_idle_cleanup_leaves_32_usable_slots():
    """1.1: each cancellation lands while the pool closes a Server-dropped idle connection
    for the caller. Afterwards no CONNECTING connection remains, 32 requests reach the Server
    at once, and a GET and a POST send succeed."""
    async def scenario():
        async with connected() as (local, upstream):
            pool = pool_of(upstream)
            for n in range(LIMIT):
                await get(upstream, f"/warm-{n}")
                await until(lambda: any(c.is_idle() for c in pool.connections), what="the warmed connection is idle")
                idle = [connection for connection in pool.connections if connection.is_idle()]
                stream = idle[-1]._network.stream
                await local.drop(stream.get_extra_info("client_addr")[1])
                await until(lambda seen=stream: seen.get_extra_info("is_readable"), what="FIN seen by the Client")
                task = asyncio.create_task(get(upstream, f"/cancel-{n}"))
                await until(lambda: stuck(pool) >= 1, what="a CONNECTING connection assigned during the cleanup", pause=0)
                task.cancel()
                await cancelled(task)
            assert stuck(pool) == 0
            assert await usable(local, upstream) == LIMIT
            await get(upstream, "/after-cleanup")
            await send(upstream, "after-cleanup-1")
            assert ("POST /v1" + SEND, "after-cleanup-1") in local.requests

    asyncio.run(scenario())


def test_1_2_queued_callers_cancelled_after_assignment_leave_32_usable_slots():
    """1.2: 32 active requests, 32 queued callers; the active ones are cancelled, and the
    queued ones are cancelled as the pool assigns new connections to them."""
    async def scenario():
        async with connected() as (local, upstream):
            pool = pool_of(upstream)
            local.hold_answers()
            active = [asyncio.create_task(get(upstream, f"/active-{n}")) for n in range(LIMIT)]
            await until(lambda: local.served("GET /v1/active-") == LIMIT, what="32 active at the Server")
            queued = [asyncio.create_task(get(upstream, f"/queued-{n}")) for n in range(LIMIT)]
            await asyncio.sleep(0)  # the queued callers are waiting in the pool
            for task in active:
                task.cancel()
            await until(
                lambda: len(pool._requests) == LIMIT and all(r.connection is not None for r in pool._requests),
                what="a new connection assigned to every queued caller", pause=0,
            )
            for task in queued:
                task.cancel()
            await asyncio.gather(*active, *queued, return_exceptions=True)
            local.release_answers()
            assert stuck(pool) == 0
            assert await usable(local, upstream) == LIMIT

    asyncio.run(scenario())


def test_1_3_cancelled_active_and_queued_send_then_a_fresh_send_is_served_once():
    """1.3: 32 active, one queued POST send. Cancel one active and the queued send, then send
    fresh with a distinct request ID: the cancelled send never reaches the Server, the fresh
    one exactly once, no stuck connection, no socket left when the pool closes."""
    async def scenario():
        async with connected() as (local, upstream):
            pool = pool_of(upstream)
            local.hold_answers()
            active = [asyncio.create_task(get(upstream, f"/active-{n}")) for n in range(LIMIT)]
            await until(lambda: local.served("GET /v1/active-") == LIMIT, what="32 active at the Server")
            queued = asyncio.create_task(send(upstream, "cancelled-send"))
            await asyncio.sleep(0)
            active[0].cancel()
            await until(lambda: stuck(pool) == 1, what="a new connection assigned to the queued send", pause=0)
            queued.cancel()
            await asyncio.gather(active[0], queued, return_exceptions=True)
            local.release_answers()
            await asyncio.gather(*active[1:], return_exceptions=True)
            await send(upstream, "fresh-send")
            sends = [request for request in local.requests if request[0] == "POST /v1" + SEND]
            assert sends == [("POST /v1" + SEND, "fresh-send")]
            assert stuck(pool) == 0
            before = len(local.writers)
            for client in upstream._request_clients:
                await client.aclose()
            await until(lambda: not local.writers, what="every socket closed with the pool")
            assert before >= 1

    asyncio.run(scenario())


def test_1_4_in_flight_cancellations_with_no_queue_and_no_cleanup_are_clean():
    """1.4: the control. 32 requests wait for the Server; all are cancelled; every connection
    closes and 32 requests succeed at once afterwards. This passes today."""
    async def scenario():
        async with connected() as (local, upstream):
            pool = pool_of(upstream)
            local.hold_answers()
            active = [asyncio.create_task(get(upstream, f"/active-{n}")) for n in range(LIMIT)]
            await until(lambda: local.served("GET /v1/active-") == LIMIT, what="32 active at the Server")
            for task in active:
                task.cancel()
            local.release_answers()  # the Server can only see a close while it reads
            await asyncio.gather(*active, return_exceptions=True)
            await until(lambda: len(local.closed) == LIMIT, what="the Server saw all 32 connections close")
            assert stuck(pool) == 0
            assert await usable(local, upstream) == LIMIT

    asyncio.run(scenario())


def test_1_5_cancelled_after_the_socket_opened_and_before_any_byte_leaks_no_socket():
    """1.5: the pool has the open socket and HTTP/1.1 has not started when the caller is
    cancelled. The socket closes, the Server received zero bytes of that request, the caller
    sees the cancellation, and 32 slots stay usable."""
    async def scenario():
        async with connected() as (local, upstream):
            pool = pool_of(upstream)
            handed_over = asyncio.Event()
            real_handle = httpcore.AsyncHTTP11Connection.handle_async_request

            async def handle_async_request(self, request):
                # The connection owns the open socket here; no request byte has been written.
                handed_over.set()
                await asyncio.sleep(3600)
                return await real_handle(self, request)

            httpcore.AsyncHTTP11Connection.handle_async_request = handle_async_request
            try:
                task = asyncio.create_task(get(upstream, "/never-sent"))
                await asyncio.wait_for(handed_over.wait(), 10)
                await until(lambda: local.writers, what="the Server accepted the socket")
                [port] = local.writers  # Read it now: the close can be over before the caller returns.
                task.cancel()
                await cancelled(task)
            finally:
                httpcore.AsyncHTTP11Connection.handle_async_request = real_handle
            await until(lambda: port in local.closed, what="the opened socket closed", timeout=5)
            assert local.received[port] == 0  # zero request bytes
            assert stuck(pool) == 0
            assert await usable(local, upstream) == LIMIT

    asyncio.run(scenario())


def test_httpcore_still_has_the_parts_the_fix_relies_on():
    """Pull request 988 names the parts the fix overrides or reads; a later httpcore that
    renames, moves or stops calling one of them must be noticed here, not silently skipped."""
    assert httpcore.__version__.startswith("1."), httpcore.__version__
    # The Client package's own manifest, at the repository's client/shared, not the test tree.
    pin = (Path(__file__).resolve().parents[5] / "client" / "shared" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'httpcore>=1.0.9,<1.1' in pin, "the httpcore pin moved"
    pool = httpcore.AsyncConnectionPool
    connection = httpcore.AsyncHTTPConnection
    # The pool: the override of _assign_requests_to_connections and what it reads.
    assert callable(getattr(pool, "_assign_requests_to_connections", None))
    assert callable(getattr(pool, "_close_connections", None))
    assigning = inspect.getsource(pool._assign_requests_to_connections)
    assert "closing_connections" in assigning  # the pass names the connections to close
    handling = inspect.getsource(pool.handle_async_request)
    # The cleanup window of case 1.1: after the pass, the handler closes what it named,
    # and a queued caller wakes through wait_for_connection (case 1.2).
    assert "_close_connections(" in handling
    assert "wait_for_connection" in handling
    assert isinstance(getattr(pool, "connections", None), property)
    assert callable(getattr(pool, "create_connection", None))
    initialising = inspect.getsource(pool.__init__)
    assert "self._requests" in initialising and "self._connections" in initialising
    # The unwind the fix depends on: the request is removed, then the assignment pass runs.
    assert "except BaseException" in handling
    assert "_requests.remove(pool_request)" in handling
    assert "_assign_requests_to_connections()" in handling
    from httpcore._async.connection_pool import AsyncPoolRequest

    assert "connection" in inspect.getsource(AsyncPoolRequest)  # the field the fix reads
    assert callable(getattr(AsyncPoolRequest, "wait_for_connection", None))
    # The connection: the overrides of is_closed, has_expired and aclose, and the field
    # that tells an unstarted connection from one with an open socket.
    for name in ("is_closed", "has_expired", "is_idle", "aclose", "handle_async_request"):
        assert callable(getattr(connection, name, None)), name
    assert "_connection" in inspect.getsource(connection.__init__)
    assert "info" in inspect.getsource(connection.info)
    assert callable(getattr(httpcore.AnyIOBackend, "connect_tcp", None))
    # HTTP/1.1 starts through the connection's handler, the window of case 1.5.
    assert callable(getattr(httpcore.AsyncHTTP11Connection, "handle_async_request", None))
