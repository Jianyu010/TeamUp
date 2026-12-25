"""A Console listener stops at once, but not before a running request has its answer."""

import asyncio
import json
import selectors
import socket
import sys
import threading

from teamup_client import _console

LISTENERS = ["browser"] + (["desktop"] if sys.platform != "win32" else [])


class Reader:
    def __init__(self):
        self.held = asyncio.Event()
        self.release = asyncio.Event()

    async def access(self, **_):
        self.held.set()
        await self.release.wait()
        return {"state": "ready", "owner": "first"}


def console(reader):
    session = _console.ConsoleSession(reader, None, None)
    return _console.serve_console(reader, session=session, desktop="desktop" in LISTENERS)


def request(endpoint, listener):
    """Send one read over a plain socket, so that nothing but the Console can answer it."""
    base, secrets = endpoint.split("/#")
    token, *path = secrets.split("\n")
    host = base.removeprefix("http://")
    if listener == "desktop":
        client = socket.socket(socket.AF_UNIX)
        client.connect(path[0])
    else:
        name, port = host.split(":")
        client = socket.create_connection((name, int(port)))
    client.settimeout(10)
    client.sendall(
        f"GET /api/access HTTP/1.0\r\nHost: {host}\r\nAuthorization: Bearer {token}\r\n\r\n".encode()
    )
    return client


def test_an_idle_listener_sleeps_until_it_is_woken(monkeypatch):
    """No timed wait: a stop has no interval to wait out, however slow the machine is."""
    waits = []

    def recorded(select):
        def wrapper(self, timeout=None):
            waits.append((threading.current_thread(), timeout))
            return select(self, timeout)
        return wrapper

    for kind in vars(selectors).values():
        if isinstance(kind, type) and "select" in vars(kind):
            monkeypatch.setattr(kind, "select", recorded(kind.select))

    async def scenario():
        before = set(threading.enumerate())
        async with console(Reader()):
            accepting = set(threading.enumerate()) - before
            assert len(accepting) == len(LISTENERS)
        assert not any(thread.is_alive() for thread in accepting)
        assert {timeout for thread, timeout in waits if thread in accepting} == {None}

    asyncio.run(asyncio.wait_for(scenario(), 40))


def test_a_stop_releases_the_address_and_waits_for_the_running_request(monkeypatch):
    # Far beyond what a slow machine needs. The stop ends with the request, not with this limit.
    monkeypatch.setattr(_console, "LISTENER_STOP_SECONDS", 60)

    async def scenario(listener, kind, patch):
        loop = asyncio.get_running_loop()
        closed = asyncio.Event()
        close = kind.server_close

        def closing(self):
            close(self)
            assert self.fileno() == -1
            loop.call_soon_threadsafe(closed.set)

        patch.setattr(kind, "server_close", closing)
        reader = Reader()
        serving = console(reader)
        endpoint = await serving.__aenter__()
        with request(endpoint, listener) as client:
            await reader.held.wait()
            stopping = asyncio.create_task(serving.__aexit__(None, None, None))
            await closed.wait()
            # Time for a stop that does not wait to finish. A correct one cannot, however long.
            await asyncio.wait({stopping}, timeout=0.2)
            assert not stopping.done()
            reader.release.set()
            await stopping
            # Read without giving the loop another turn, as when the Client exits here.
            answer = b""
            while chunk := client.recv(4096):
                answer += chunk
        head, body = answer.split(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.0 200 ")
        assert json.loads(body)["owner"] == "first"

    kinds = {"browser": _console._BrowserListener, "desktop": _console._DesktopListener}
    for listener in LISTENERS:
        with monkeypatch.context() as patch:
            asyncio.run(asyncio.wait_for(scenario(listener, kinds[listener], patch), 40))


def test_a_stop_does_not_wait_for_a_request_that_never_ends(monkeypatch):
    monkeypatch.setattr(_console, "LISTENER_STOP_SECONDS", 0.01)

    async def scenario():
        reader = Reader()
        async with console(reader) as endpoint:
            client = request(endpoint, "browser")
            await reader.held.wait()
        # The stop returned although only this ends the request.
        with client:
            reader.release.set()
            answer = await asyncio.to_thread(client.recv, 4096)
        assert answer.startswith(b"HTTP/1.0 200 ")

    asyncio.run(asyncio.wait_for(scenario(), 40))


def test_a_stop_outlasts_an_accept_but_not_a_connection_that_vanished(monkeypatch):
    taken, closed = threading.Event(), threading.Event()
    closed_during_accept = []
    handle = _console._BrowserListener.handle_request
    close = _console._BrowserListener.server_close

    def late(self):
        if not taken.is_set():
            self.socket.accept()[0].close()  # The waiting connection is gone.
            taken.set()
            closed_during_accept.append(closed.wait(0.2))
        handle(self)

    def closing(self):
        closed.set()
        close(self)

    monkeypatch.setattr(_console._BrowserListener, "handle_request", late)
    monkeypatch.setattr(_console._BrowserListener, "server_close", closing)

    async def scenario():
        async with console(Reader()) as endpoint:
            with request(endpoint, "browser"):
                assert await asyncio.to_thread(taken.wait, 30)

    asyncio.run(asyncio.wait_for(scenario(), 40))
    assert closed_during_accept == [False]
