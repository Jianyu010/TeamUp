"""The scenario fixtures end every process they started before they report it stopped (#898)."""

import os
import socket
import subprocess
import sys
from contextlib import closing, contextmanager

import pytest

from tests._env import allow
from tests.scenarios._stack import Server, Workspace, free_port, tcp_ready, wait_for

# Holds a port until someone sends it a byte, so that a survivor can always be ended.
LISTENER = """
import os, socket, sys
print(os.getpid(), flush=True)
with socket.create_server(("127.0.0.1", int(sys.argv[1]))) as listener:
    while True:
        connection, _ = listener.accept()
        with connection:
            try:
                if connection.recv(1):
                    break
            except OSError:
                pass
"""

# Starts the listener as its own child, as the python.exe of a Windows venv does.
LAUNCHER = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", sys.argv[2], sys.argv[1]])
if sys.argv[3] == "wait":
    child.wait()
"""


@pytest.fixture
def ws():
    with closing(Workspace()) as workspace:
        yield workspace


@pytest.fixture
def port():
    number = free_port()
    yield number
    try:
        with socket.create_connection(("127.0.0.1", number), timeout=0.2) as survivor:
            survivor.sendall(b"q")
    except OSError:
        pass  # Nothing survived.


def listen(ws, port):
    proc = ws.spawn("listener", [sys.executable, "-c", LISTENER, str(port)])
    wait_for(lambda: tcp_ready(port), proc, what="the listener")
    return proc


def launch(ws, port, then):
    argv = [sys.executable, "-c", LAUNCHER, str(port), LISTENER, then]
    proc = ws.spawn("launcher", argv)
    wait_for(lambda: tcp_ready(port), what="the launcher's child")
    return proc


@contextmanager
def watching(pid):
    """Yield a check that tells whether the process running as ``pid`` now has ended."""
    if os.name != "nt":
        def ended():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False

        yield ended
        return
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    assert handle, ctypes.WinError(ctypes.get_last_error())
    try:
        yield lambda: kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


def test_stop_returns_only_when_the_program_itself_has_ended(ws, port):
    """On Windows the venv's own python.exe is a launcher, so this is the real race."""
    survived = []
    for _ in range(20):
        proc = listen(ws, port)
        pid = int(proc.text())
        with watching(pid) as ended:
            proc.stop()
            if not ended():
                survived.append((proc.child.pid, pid))
                wait_for(ended, what="the stopped program to end")
        assert not tcp_ready(port)
    assert not survived, f"still running after {len(survived)} of 20 stops (started, real): {survived}"


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows starts programs through a launcher")
@pytest.mark.parametrize("then", ["wait", "exit"])
def test_stop_ends_a_child_that_outlives_its_launcher(ws, port, then):
    proc = launch(ws, port, then)
    if then == "exit":
        assert proc.child.wait(timeout=allow(10)) == 0
        assert tcp_ready(port)
    proc.stop()
    assert not tcp_ready(port)


def test_a_server_does_not_start_while_its_port_still_answers(ws, port):
    old = listen(ws, port)
    server = Server(ws, {}, port=port)
    with pytest.raises(AssertionError, match=f"port {port} still answers"):
        server.start()
    assert ws.procs == [old] and server.proc is None
    old.stop()
    server.start()
    assert server.proc.alive()


@pytest.mark.parametrize("end", ["stop", "kill"])
def test_a_process_that_already_ended_can_be_stopped_again(ws, end):
    proc = ws.spawn("short", [sys.executable, "-c", "print('done')"])
    assert proc.child.wait(timeout=allow(10)) == 0
    getattr(proc, end)()
    proc.stop()
    assert proc.returncode() == 0
    assert proc.text().strip() == "done"


def test_a_program_that_cannot_start_leaves_nothing_behind(ws):
    with pytest.raises(FileNotFoundError):
        ws.spawn("missing", [str(ws.path("missing.exe"))])
    assert ws.procs == []


# Says goodbye when it is asked to end, which only POSIX systems can do.
POLITE = """
import signal, sys, time
def leave(*_):
    print("goodbye", flush=True)
    sys.exit(0)
signal.signal(signal.SIGTERM, leave)
print("ready", flush=True)
while True:
    time.sleep(0.05)
"""


@pytest.mark.parametrize("end, says_goodbye", [("stop", os.name != "nt"), ("kill", False)], ids=["stop", "kill"])
def test_only_a_stop_lets_the_program_leave_gracefully(ws, end, says_goodbye):
    proc = ws.spawn("polite", [sys.executable, "-c", POLITE])
    wait_for(lambda: "ready" in proc.text(), proc, what="the program")
    getattr(proc, end)()
    assert ("goodbye" in proc.text(), proc.returncode() == 0) == (says_goodbye, says_goodbye)


def never_ends(monkeypatch, proc):
    """Let every wait for ``proc`` run out of time; it is still killed."""
    def expire(*_args, timeout=5):
        raise subprocess.TimeoutExpired("secret-command-line", timeout)

    if sys.platform == "win32":
        from tests.integration import _windows_server

        monkeypatch.setattr(_windows_server, "_stop", expire)
    else:
        monkeypatch.setattr(proc.child, "wait", expire)


@pytest.mark.parametrize("end", ["stop", "kill"])
def test_a_process_that_does_not_end_is_named(ws, port, monkeypatch, end):
    proc = listen(ws, port)
    with monkeypatch.context() as patch:
        never_ends(patch, proc)
        with pytest.raises(AssertionError, match=rf"^listener \(process {proc.child.pid}\) has not ended"):
            getattr(proc, end)()
    proc.child.wait(timeout=allow(10))


def test_closing_a_workspace_stops_every_process_and_names_a_survivor(monkeypatch, port):
    workspace = Workspace()
    other = listen(workspace, port)
    stubborn = workspace.spawn("stubborn", [sys.executable, "-c", "input()"])

    end = stubborn.stop

    def survive():
        end()  # Really end it: Windows cannot remove the folder of a running process.
        raise AssertionError("stubborn has not ended")

    with monkeypatch.context() as patch:
        patch.setattr(stubborn, "stop", survive)
        with pytest.raises(AssertionError, match="stubborn has not ended"):
            workspace.close()
    assert not other.alive() and not tcp_ready(port)
    assert not workspace.root.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows owns the tree through a job")
def test_a_process_that_cannot_join_its_job_is_killed(ws, port, monkeypatch):
    from tests.integration import _windows_server

    api, popen, started = _windows_server._api, subprocess.Popen, []

    def refuse(name, *signature):
        return (lambda *_: 0) if name == "AssignProcessToJobObject" else api(name, *signature)

    def start(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(_windows_server, "_api", refuse)
    monkeypatch.setattr(subprocess, "Popen", start)
    with pytest.raises(OSError):
        listen(ws, port)
    assert [child.poll() is None for child in started] == [False]
    assert ws.procs == []


def test_only_the_reviewed_harness_files_may_import_the_process_tree(tmp_path, monkeypatch):
    """The import audit of the release matrix lets ``_stack`` use it, and no neighbour."""
    from tests.contract.backend_parity import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    scenarios = tmp_path / "tests/scenarios"
    folder.mkdir(parents=True)
    scenarios.mkdir()
    stack, neighbour = "tests.scenarios._stack", "tests.scenarios._room_sync"
    monkeypatch.setattr(run_matrix, "HERE", folder)
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", (stack, neighbour))
    use = f"from {run_matrix.WINPROC_MODULE} import process_tree"
    for name in ("_stack.py", "_room_sync.py"):
        (scenarios / name).write_text(use)
    (folder / "replay_release_helpers.py").write_text(use)
    assert run_matrix.audit_sources() == {
        f"_room_sync.py unapproved import {run_matrix.WINPROC_MODULE}",
        f"replay_release_helpers.py unapproved import {run_matrix.WINPROC_MODULE}",
    }
