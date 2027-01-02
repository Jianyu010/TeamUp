"""client_is_ready() waits for a Unix socket that accepts connections (#1173).

On macOS and Linux the Client creates its socket file before it makes the file
private and calls listen(); a caller that only checks the file can reach the
Client too early and get "unavailable". These tests prove the helper connects
before it reports ready, and that the Windows TCP endpoint check is unchanged.
"""

import json
import os
import socket
import sys
import tempfile
import types
from pathlib import Path

import test_loop
from test_loop import client_is_ready


class _FakeUnixConnection:
    def __init__(self, outcome):
        self.outcome = outcome
        self.closed = False
        self.timeout = None
        self.address = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.closed = True
        return False

    def settimeout(self, timeout):
        self.timeout = timeout

    def connect(self, address):
        self.address = address
        if self.outcome is not None:
            raise self.outcome


def _fake_unix_socket_module(outcomes):
    created = []
    pairs = []

    def factory(*args, **kwargs):
        family = kwargs.get("family", args[0] if args else None)
        kind = kwargs.get("type", args[1] if len(args) > 1 else None)
        pairs.append((family, kind))
        sock = _FakeUnixConnection(outcomes.pop(0) if outcomes else None)
        created.append(sock)
        return sock

    module = types.SimpleNamespace(
        AF_UNIX="AF_UNIX", SOCK_STREAM="SOCK_STREAM", socket=factory
    )
    return module, created, pairs


def test_client_is_ready_waits_for_unix_socket_to_listen(tmp_path, monkeypatch):
    if sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
        # Windows has no AF_UNIX here: stand in for the bound socket file with a
        # file whose is_socket() is true, and for the connection with a fake.
        path = tmp_path / "client.sock"
        path.write_bytes(b"")
        fake, created, _pairs = _fake_unix_socket_module(
            [ConnectionRefusedError(61, "Connection refused"), None]
        )
        monkeypatch.setattr(test_loop, "WINDOWS_ENDPOINT", False)
        monkeypatch.setattr(test_loop, "socket", fake)
        monkeypatch.setattr(Path, "is_socket", lambda self: True)
        assert client_is_ready(path) is False
        assert client_is_ready(path) is True
        assert len(created) == 2
        assert all(sock.closed for sock in created)
        return
    # macOS pytest's tmp_path under /private/var/folders can be longer than the
    # AF_UNIX path limit; a short folder under /tmp keeps the socket path short.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tu-") as directory:
        path = Path(directory) / "client.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(os.fspath(path))
            assert path.is_socket()
            # The file exists after bind, before chmod and listen().
            assert client_is_ready(path) is False
            path.chmod(0o600)
            # Private now, but listen() has not been called yet.
            assert client_is_ready(path) is False
            listener.listen(1)
            assert client_is_ready(path) is True
        finally:
            listener.close()
        if path.exists():
            assert client_is_ready(path) is False


def test_client_is_ready_closes_each_unix_probe_and_handles_connect_errors(
    tmp_path, monkeypatch
):
    path = tmp_path / "client.sock"
    path.write_bytes(b"")
    fake, created, pairs = _fake_unix_socket_module(
        [
            ConnectionRefusedError(61, "Connection refused"),
            None,
            FileNotFoundError(2, "No such file or directory"),
            OSError(95, "Operation not supported"),
        ]
    )
    monkeypatch.setattr(test_loop, "WINDOWS_ENDPOINT", False)
    monkeypatch.setattr(test_loop, "socket", fake)
    monkeypatch.setattr(Path, "is_socket", lambda self: True)
    assert [client_is_ready(path) for _ in range(4)] == [False, True, False, False]
    assert pairs == [("AF_UNIX", "SOCK_STREAM")] * 4
    assert all(sock.closed for sock in created)
    assert all(sock.timeout == 0.1 for sock in created)
    assert all(sock.address == os.fspath(path) for sock in created)


def test_client_is_ready_keeps_windows_tcp_endpoint_check(tmp_path, monkeypatch):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    path = tmp_path / "client.json"
    path.write_text(json.dumps({"port": port}), encoding="utf-8")
    monkeypatch.setattr(test_loop, "WINDOWS_ENDPOINT", True)
    try:
        assert client_is_ready(path) is False
        server.listen(1)
        assert client_is_ready(path) is True
    finally:
        server.close()
