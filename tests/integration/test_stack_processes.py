"""The scenario fixtures end every process they started before they report it stopped (#898)."""

import socket
import sys
from contextlib import closing

import pytest

from tests._env import allow
from tests.scenarios._stack import Server, Workspace, free_port, tcp_ready, wait_for

# Holds a port until someone sends it a byte, so that a survivor can always be ended.
LISTENER = """
import socket, sys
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


def test_nothing_answers_once_a_process_is_stopped(ws, port):
    """On Windows the interpreter itself is a launcher, so this is the real race."""
    answered = []
    for attempt in range(20):
        listen(ws, port).stop()
        if tcp_ready(port):
            answered.append(attempt)
            wait_for(lambda: not tcp_ready(port), what="the stopped listener to end")
    assert not answered, f"the old process still answered after {len(answered)} of 20 stops"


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
