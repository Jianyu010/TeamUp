"""A page load must not lose a file because the Console was slow to accept connections."""

import asyncio
import socket
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from teamup_client import _console

BURST = 40


def connect_all(family, address):
    """Open the whole burst while nobody accepts, as during a stall."""
    with ExitStack() as opened:
        for _ in range(BURST):
            client = opened.enter_context(socket.socket(family, socket.SOCK_STREAM))
            client.settimeout(1)
            client.connect(address)


def test_every_listener_queues_a_burst_it_has_not_accepted():
    with _console._BrowserListener(("127.0.0.1", 0), None) as server:
        connect_all(socket.AF_INET, server.server_address)
    # The desktop login listener is a Unix socket, which Python on Windows does not serve.
    assert (_console._DesktopListener is None) == (sys.platform == "win32")
    if _console._DesktopListener is not None:
        with TemporaryDirectory(dir="/tmp") as directory:
            path = str(Path(directory) / "login.sock")
            with _console._DesktopListener(path, None):
                connect_all(socket.AF_UNIX, path)


def test_the_console_serves_every_file_of_a_burst_after_a_stall(monkeypatch):
    """The Console itself uses that listener, and it answers once it accepts again."""
    accept = threading.Event()
    take = _console._BrowserListener.get_request

    def stalled(self):
        accept.wait(10)
        return take(self)

    monkeypatch.setattr(_console._BrowserListener, "get_request", stalled)

    async def scenario():
        async with _console.serve_console(None) as endpoint:
            host, port = endpoint.split("/#")[0].removeprefix("http://").split(":")

            async def load():
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, int(port)), 5)
                writer.write(f"GET /console.js HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
                try:
                    return await reader.readline()
                finally:
                    writer.close()

            loads = [asyncio.create_task(load()) for _ in range(BURST)]
            try:
                await asyncio.sleep(0.3)
            finally:
                accept.set()
            assert {await task for task in loads} == {b"HTTP/1.0 200 OK\r\n"}

    asyncio.run(asyncio.wait_for(scenario(), 30))
