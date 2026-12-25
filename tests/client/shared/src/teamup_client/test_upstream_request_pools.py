"""A burst reuses each pool's connections instead of opening one per request."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client import _upstream
from teamup_client._console import CONSOLE_REQUEST_SECONDS
from teamup_client.ipc import CALL_SECONDS, ClientError

LIMIT = _upstream.POOL_CONNECTIONS
MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


@pytest.fixture(autouse=True)
def no_idle_expiry(monkeypatch):
    """The contract lets the Client replace a connection that was idle for over 2 s.

    A stalled machine reaches that at any point, so these tests rule it out: every extra
    connection is a missed reuse. tests/contract/test_idle_connection_limits.py holds the 2 s.
    """
    monkeypatch.setattr(_upstream, "IDLE_REUSE_SECONDS", 3600)


class LocalServer:
    """Real sockets, because the limit lives in the Client's own connection pools."""

    def __init__(self):
        self.opened = 0
        self.paths = []
        self.answer_seconds = 0.005
        self.release = asyncio.Event()

    def answer_held(self):
        """Answer the requests held so far and hold the ones that follow."""
        self.release.set()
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


class HeldClock:
    """The event loop's clock, moved only by the test, so a stalled machine expires nothing.

    Every wait limit in the Client's connection pools runs on this clock. So does
    ``asyncio.sleep``: the server must answer without a delay while the clock is held.
    """

    def __init__(self, local):
        loop = asyncio.get_running_loop()
        self.now = loop.time()
        loop.time = lambda: self.now
        local.answer_seconds = 0

    async def advance(self, seconds):
        await self._settle()  # Waits that are about to begin start before the clock moves.
        self.now += seconds
        await self._settle()

    async def _settle(self):
        for _ in range(20):
            await asyncio.sleep(0)


async def burst(local, upstream, path, count):
    """Send requests together. If one fails, end the others before the pools close.

    A request that is still connecting when its pool closes keeps its connection open, and
    the server would wait for that connection forever instead of showing the failure.
    """
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(upstream.request("GET", path, "token")) for _ in range(count)]
        await all_done(local, tasks)
    return [task.result() for task in tasks]


async def until(local, ready):
    """Wait for ``ready``, and fail after 20 s in which the server got no new request.

    This is real time, because the loop's clock may be held. One step of the loop counts
    for at most 0.1 s, so a stall of any length cannot use the 20 s up.
    """
    arrived, stuck, last = len(local.paths), 0.0, time.monotonic()
    while not ready():
        await asyncio.sleep(0)
        now = time.monotonic()
        stuck, last = stuck + min(now - last, 0.1), now
        if len(local.paths) != arrived:
            arrived, stuck = len(local.paths), 0.0
        assert stuck < 20, f"No new request after {arrived}, and the test still waits"


async def all_done(local, tasks):
    """Wait for the tasks before their group does: with the clock held, no timeout ends them."""
    await until(local, lambda: all(task.done() for task in tasks))


def test_a_stuck_pool_answers_before_the_shortest_caller_gives_up():
    assert _upstream.POOL_WAIT_SECONDS < min(CALL_SECONDS, CONSOLE_REQUEST_SECONDS)


def test_a_moving_queue_is_not_cut_off_at_the_wait_limit():
    """The limit restarts whenever a connection frees up, so only a stuck pool reaches it."""

    async def scenario():
        async with connected() as (local, upstream), asyncio.TaskGroup() as group:
            clock = HeldClock(local)
            tasks = [
                group.create_task(upstream.request("GET", "/rooms", "token"))
                for _ in range(8 * LIMIT)
            ]
            # The last requests wait through seven turns, 2.8 times the limit in total.
            for turn in range(1, 9):
                await until(local, lambda turn=turn: len(local.paths) >= turn * LIMIT)
                await clock.advance(0.4 * _upstream.POOL_WAIT_SECONDS)
                local.answer_held()
            await all_done(local, tasks)
        assert len(local.paths) == 8 * LIMIT

    asyncio.run(scenario())


def test_a_burst_on_one_pool_reuses_its_connections():
    async def scenario():
        count = 3 * LIMIT
        async with connected() as (local, upstream):
            HeldClock(local)
            local.release.set()
            for _ in range(4):
                # One token, so every request lands on the same pool.
                assert await burst(local, upstream, "/rooms", count) == [{"ok": True}] * count
        assert local.opened <= LIMIT, f"{local.opened} connections for {4 * count} requests"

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

    async def refused(upstream):
        with pytest.raises(ClientError) as failed:
            await upstream.request(method, path, "token")
        return failed.value

    async def scenario():
        async with connected() as (local, upstream), asyncio.TaskGroup() as group:
            clock = HeldClock(local)
            held = [
                group.create_task(upstream.request("GET", "/held", "token")) for _ in range(LIMIT)
            ]
            await until(local, lambda: len(local.paths) == LIMIT)
            late = group.create_task(refused(upstream))
            await clock.advance(_upstream.POOL_WAIT_SECONDS)
            assert late.done(), "The request still waits after the limit"
            local.release.set()
            await all_done(local, held)
        assert late.result().code == code
        assert isinstance(late.result(), _upstream.NoTurn) == (method == "GET")
        assert local.paths == ["/v1/held"] * LIMIT

    asyncio.run(scenario())


def test_cancelled_requests_free_their_connections():
    async def scenario():
        async with connected() as (local, upstream):
            HeldClock(local)
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(upstream.request("GET", "/held", "token"))
                    for _ in range(2 * LIMIT)
                ]
                await until(local, lambda: len(local.paths) == LIMIT)
                for task in tasks:
                    task.cancel()
                await all_done(local, tasks)
            local.release.set()
            await burst(local, upstream, "/after", 2 * LIMIT)
        assert local.paths.count("/v1/after") == 2 * LIMIT

    asyncio.run(scenario())
