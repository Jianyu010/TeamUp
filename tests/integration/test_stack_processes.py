"""The scenario fixtures end every process they started before they report it stopped (#898)."""

import os
import socket
import subprocess
import sys
from contextlib import closing, contextmanager, suppress

import pytest

from tests._env import allow
from tests.scenarios import _stack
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


# Ignores the request to end, so only a kill ends it.
STUBBORN = """
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
while True:
    time.sleep(0.05)
"""


def spawn_stubborn(ws):
    proc = ws.spawn("stubborn", [sys.executable, "-c", STUBBORN])
    wait_for(lambda: "ready" in proc.text(), proc, what="the stubborn program")
    return proc


def expire(timeout):
    raise subprocess.TimeoutExpired("secret-command-line", timeout)


@pytest.mark.parametrize("end", ["stop", "kill"])
def test_a_process_that_does_not_end_is_named_on_every_call(monkeypatch, end):
    with closing(Workspace()) as ws:
        proc = spawn_stubborn(ws)
        try:
            ws.procs.clear()  # On Windows its end stays unproven, which close() would report.
            named = rf"^stubborn \(process {proc.child.pid}\) has not ended {allow(5):g}s after"
            with monkeypatch.context() as patch:
                patch.setattr(proc.child, "wait", expire)
                if os.name != "nt":
                    patch.setattr(proc.child, "kill", lambda: None)
                for call in (end, "stop", "kill"):
                    with pytest.raises(AssertionError, match=named):
                        getattr(proc, call)()
                    assert proc.alive() and proc.returncode() is None
            if os.name == "nt":
                with pytest.raises(AssertionError, match=named):
                    proc.stop()
            else:
                proc.kill()
                assert not proc.alive()
            proc.child.wait(timeout=allow(10))
        finally:
            # A failing test must leave no process behind (#900, finding F4): the
            # workspace no longer knows this one, so nothing else would end it.
            with suppress(AssertionError):  # already ended, or unproven on Windows
                proc.kill()
            with suppress(subprocess.TimeoutExpired):
                proc.child.wait(timeout=allow(10))


def test_a_server_does_not_start_while_its_earlier_process_runs(ws):
    server = Server(ws, {})
    server.proc = busy = spawn_stubborn(ws)  # It runs, but nothing answers on the port.
    with pytest.raises(AssertionError, match=f"earlier process {busy.child.pid} has not ended"):
        server.start()
    assert ws.procs == [busy] and server.proc is busy
    busy.kill()
    server.start()
    assert server.proc is not busy


@pytest.mark.parametrize("removal_raises", [False, True])
def test_closing_a_workspace_names_a_survivor_and_a_folder_it_left(monkeypatch, port, removal_raises):
    """The survivor really runs on, so Windows cannot remove the folder either."""
    workspace = Workspace()
    other = listen(workspace, port)
    stubborn = spawn_stubborn(workspace)

    def survive():
        raise AssertionError("has not ended")

    def refuse(_root):
        raise PermissionError("a file is in use")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(stubborn, "stop", survive)
            if removal_raises:
                patch.setattr(_stack, "remove_folder", refuse)
            with pytest.raises(AssertionError) as failure:
                workspace.close()
        message = str(failure.value)
        assert "stubborn: has not ended" in message
        assert ("a file is in use" in message) == removal_raises
        assert (workspace.root.name in message) == workspace.root.exists()
        assert stubborn.alive() and not other.alive() and not tcp_ready(port)
    finally:
        stubborn.kill()
        _stack.remove_folder(workspace.root)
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
