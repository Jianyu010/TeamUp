"""A Unix socket appears at its final path only once it is private and listening (#1173).

The Client binds, makes the socket private (chmod 0o600) and starts listening
(listen) before callers should see the final path. These tests pause a listener
before chmod and separately before listen and check whether the final path can
already be seen and used at that moment. Native Windows has no AF_UNIX; there
the same tests run the Unix publication helper with a stand-in socket.
"""

import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

import pytest
from teamup_client import _local

WINDOWS = sys.platform == "win32"


async def _answer(reader, writer):
    try:
        await reader.readline()
        writer.write(b'{"result":{"ok":true}}\n')
        await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


def _assert_endpoint_usable(path):
    """A caller that sees the final path now must be able to use it at once."""
    _local.private_socket(path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        probe.connect(os.fspath(path))


class _ServerThread:
    """Run the real ``listen`` on its own event loop until stopped."""

    def __init__(self, path):
        self.path = path
        self.stop = threading.Event()
        self.started = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    async def _serve(self):
        async with _local.listen(self.path, _answer):
            self.started.set()
            while not self.stop.is_set():
                await asyncio.sleep(0.01)

    def _run(self):
        try:
            asyncio.run(self._serve())
        except BaseException as error:  # noqa: BLE001 - raised again in the test thread
            self.error = error
        finally:
            self.started.set()

    def start(self):
        self.thread.start()
        return self

    def finish(self):
        self.stop.set()
        self.thread.join(5)
        assert not self.thread.is_alive(), "the listener thread did not stop"
        if self.error is not None:
            raise self.error


def _wait_for_published(server, path):
    deadline = time.monotonic() + 5
    while not os.path.lexists(path):
        if server.error is not None:
            raise server.error
        assert time.monotonic() < deadline, "the final socket path never appeared"
        time.sleep(0.001)


class _SocketProxy:
    """Stand-in for the ``socket`` module whose socket class hooks listen()."""

    def __init__(self, socket_type):
        self._socket_type = socket_type

    def __getattr__(self, name):
        return getattr(socket, name)

    def socket(self, *args, **kwargs):
        return self._socket_type(*args, **kwargs)


class _FakeUnixListener:
    """Stand-in for a Unix listening socket on native Windows."""

    def __init__(self, reached=None, release=None):
        self.reached = reached
        self.release = release
        self.closed = False
        self.bound = []
        self.backlog = None

    def bind(self, address):
        self.bound.append(address)
        Path(address).write_bytes(b"socket")

    def listen(self, backlog):
        self.backlog = backlog
        if self.reached is not None:
            self.reached.set()
            assert self.release.wait(5), "listen was not released"

    def close(self):
        self.closed = True


class _FakeSocketModule:
    AF_UNIX = "AF_UNIX"
    SOCK_STREAM = "SOCK_STREAM"
    SOMAXCONN = 128

    def __init__(self, listener):
        self.listener = listener

    def socket(self, *args, **kwargs):
        return self.listener


def _unix_helper():
    helper = getattr(_local, "_bind_unix_socket", None)
    assert helper is not None, "the Unix socket publication helper is missing"
    return helper


def _mock_waits_before(step, tmp_path, monkeypatch):
    """Native Windows: pause _bind_unix_socket before chmod or before listen."""
    helper = _unix_helper()
    # A short relative path keeps the temporary sibling name inside sun_path's
    # length budget, as a real Unix endpoint on this machine would be.
    monkeypatch.chdir(tmp_path)
    folder = Path("e")
    folder.mkdir()
    path = folder / "client.sock"
    reached = threading.Event()
    release = threading.Event()
    listener = _FakeUnixListener(reached if step == "listen" else None, release)
    monkeypatch.setattr(_local, "socket", _FakeSocketModule(listener))
    if step == "chmod":
        original = Path.chmod

        def slow_chmod(self, mode, *args, **kwargs):
            reached.set()
            assert release.wait(5), "chmod was not released"
            return original(self, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "chmod", slow_chmod)
    result = []
    error = []

    def run():
        try:
            result.append(helper(path))
        except BaseException as exc:  # noqa: BLE001 - raised again on the test thread
            error.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert reached.wait(5), f"the listener never reached {step}"
        if os.path.lexists(path):
            raise AssertionError(f"the final socket path appeared before {step}")
        release.set()
        thread.join(5)
        assert not thread.is_alive(), "the publication thread did not stop"
        if error:
            raise error[0]
        _listener, owned_path, _entry = result[0]
        assert owned_path == path
        assert os.path.lexists(path)
        assert list(folder.iterdir()) == [path]
    finally:
        release.set()
        if thread.is_alive():
            thread.join(5)


def _mock_failure_cleanup(tmp_path, monkeypatch):
    helper = _unix_helper()
    monkeypatch.chdir(tmp_path)
    folder = Path("e")
    folder.mkdir()
    path = folder / "client.sock"
    listener = _FakeUnixListener()
    monkeypatch.setattr(_local, "socket", _FakeSocketModule(listener))

    def refuse_chmod(self, mode, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "chmod", refuse_chmod)
    with pytest.raises(PermissionError):
        helper(path)
    assert listener.closed
    assert list(folder.iterdir()) == []


def test_the_unix_socket_final_path_does_not_appear_before_chmod(tmp_path, monkeypatch):
    if WINDOWS:
        _mock_waits_before("chmod", tmp_path, monkeypatch)
        return
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tu-") as directory:
        path = Path(directory) / "client.sock"
        reached = threading.Event()
        release = threading.Event()
        original = Path.chmod

        def slow_chmod(self, mode, *args, **kwargs):
            reached.set()
            assert release.wait(5), "chmod was not released"
            return original(self, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "chmod", slow_chmod)
        server = _ServerThread(path).start()
        try:
            assert reached.wait(5), "the listener never reached chmod"
            if os.path.lexists(path):
                # The socket is published early: a caller sees it before it is
                # private and listening, so the call fails.
                _assert_endpoint_usable(path)
                raise AssertionError("the final socket path appeared before chmod")
            release.set()
            _wait_for_published(server, path)
            _assert_endpoint_usable(path)
        finally:
            release.set()
            server.finish()
        assert list(Path(directory).iterdir()) == []


def test_the_unix_socket_final_path_does_not_appear_before_listen(tmp_path, monkeypatch):
    if WINDOWS:
        _mock_waits_before("listen", tmp_path, monkeypatch)
        return
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tu-") as directory:
        path = Path(directory) / "client.sock"
        reached = threading.Event()
        release = threading.Event()

        class HookedSocket(socket.socket):
            def listen(self, backlog):
                reached.set()
                assert release.wait(5), "listen was not released"
                return super().listen(backlog)

        monkeypatch.setattr(_local, "socket", _SocketProxy(HookedSocket))
        server = _ServerThread(path).start()
        try:
            assert reached.wait(5), "the listener never reached listen"
            if os.path.lexists(path):
                # The socket is published before listen: the connect is refused.
                _assert_endpoint_usable(path)
                raise AssertionError("the final socket path appeared before listen")
            release.set()
            _wait_for_published(server, path)
            _assert_endpoint_usable(path)
        finally:
            release.set()
            server.finish()
        assert list(Path(directory).iterdir()) == []


def test_a_failed_unix_listen_removes_its_temporary_socket(tmp_path, monkeypatch):
    if WINDOWS:
        _mock_failure_cleanup(tmp_path, monkeypatch)
        return
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tu-") as directory:
        path = Path(directory) / "client.sock"

        def refuse_chmod(self, mode, *args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "chmod", refuse_chmod)

        async def attempt():
            async with _local.listen(path, _answer):
                pass

        with pytest.raises(PermissionError):
            asyncio.run(attempt())
        assert list(Path(directory).iterdir()) == []
