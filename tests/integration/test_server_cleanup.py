"""A failed native startup must not be replaced by a temporary-file error."""

import asyncio
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests._env import PROCESS_START_TIMEOUT
from tests.contract.backend_parity import _native_peers as native


def test_failure_after_server_ready(monkeypatch):
    failure = RuntimeError("listener failed after readiness")
    original = native.process
    servers = []

    @contextmanager
    def observe(*args, **kwargs):
        with original(*args, **kwargs) as child:
            servers.append((child, args[3].parent, args[2][-1]))
            yield child

    def fail(_harness):
        assert servers[0][0].poll() is None
        raise failure

    monkeypatch.setattr(native, "process", observe)
    monkeypatch.setattr(native, "_successor_environment", fail)

    async def enter():
        async with native.native_room("native", 2, successor=True):
            pytest.fail("listener failure did not stop startup")

    with pytest.raises(RuntimeError) as raised:
        asyncio.run(enter())
    assert raised.value is failure
    [(child, directory, port)] = servers
    assert child.returncode is not None
    assert not native.tcp_is_ready(port)
    assert not directory.exists()


def test_cleanup_keeps_both_failures():
    original = RuntimeError("startup")
    cleanup = PermissionError("cleanup")

    @contextmanager
    def broken():
        try:
            yield
        finally:
            raise cleanup

    with pytest.raises(ExceptionGroup) as raised, native._preserve_failure(broken()):
        raise original
    assert raised.value.exceptions == (original, cleanup)
    assert original.__traceback__ is not None
    with pytest.raises(PermissionError) as alone, native._preserve_failure(broken()):
        pass
    assert alone.value is cleanup


def test_client_cleanup_after_ready():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        dev = native.Developer(root, "alice", native.available_port())
        with dev.daemon() as child:
            assert child.poll() is None
        assert child.returncode is not None
    assert not root.exists()


if sys.platform == "win32":
    def test_tree_cleanup_after_launcher_exits(tmp_path):
        # A real child retains stdout while its parent exits normally.
        port = native.available_port()
        module = tmp_path / "launch_probe.py"
        worker = (
            "import socket; s=socket.socket(); "
            f"s.bind(('127.0.0.1', {port})); s.listen(); "
            "s.settimeout(30); s.accept(); s.accept()"
        )
        module.write_text(
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {worker!r}])\n"
        )
        log = tmp_path / "probe.log"
        with native.process("launch_probe", tmp_path, [], log) as child:
            assert child.wait(timeout=PROCESS_START_TIMEOUT) == 0
            native.wait_for_start(lambda: native.tcp_is_ready(port))
        assert not native.tcp_is_ready(port)
        log.unlink()
