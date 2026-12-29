"""Dump every thread's stacks when one test runs for long, without endangering the run.

    python -m pytest -p tests._stall_dump -o stall_dump_timeout=300 ...

pytest's own ``faulthandler_timeout`` arms ``faulthandler.dump_traceback_later``, whose
timer reads the frames of running threads without the GIL. That can leave the timer thread
in an endless loop, so that ``cancel_dump_traceback_later()`` never returns, or crash the
process with exit -11, while a slow but busy test runs (#902). This plugin arms the shared
watcher of ``tests/_stacks.py`` instead: a daemon thread that writes ``sys._current_frames()``
while it holds the GIL. It arms it for each test as pytest does, after the same number of
seconds, and writes to the file descriptor pytest's dump wrote to, so the text reaches the
job's console at once and not a passing test's captured stderr. Where pytest's timer wrote
once per test, the watcher writes every ``stall_dump_timeout`` seconds until the test ends.

What it cannot show: a thread that blocks in C while that thread holds the GIL. Then the
watcher cannot run at all, so nothing is written, where faulthandler's timer would still
have printed something. What it does write is what ``tests/_stacks.py`` writes: file names,
line numbers and function names, never values.

``stall_dump_timeout`` is 0 by default, which arms nothing; so is a value that is not a
finite number. Once a debugger has been entered the watcher writes nothing more for that
test, as pytest's own plugin cancels its timer at the prompt.
"""

from __future__ import annotations

import math
import os
import sys
import threading

import pytest

from tests._stacks import log_stacks

TIMEOUT_INI = "stall_dump_timeout"
# A name of its own: a caller of log_stacks keeps its watcher for one block, this one
# keeps it for a whole test protocol.
WATCHER = "stall-dump"
STDERR_FD = pytest.StashKey[int]()
AT_PROMPT = threading.Event()


def pytest_addoption(parser):
    parser.addini(
        TIMEOUT_INI,
        "Seconds a test may run before tests/_stacks.py dumps every thread's stacks; "
        "0 arms nothing.",
        type="string",
        default="0",
    )


def _seconds(config):
    """The configured number of seconds; 0 when it is not a finite number."""
    try:
        seconds = float(config.getini(TIMEOUT_INI))
    except (TypeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) else 0.0


def _stderr_fileno():
    """The real stderr's descriptor, found the way pytest's own dump finds it."""
    try:
        fileno = sys.stderr.fileno()
        if fileno == -1:
            raise AttributeError
        return fileno
    except (AttributeError, ValueError):
        # pytest-xdist and the Twisted logger replace sys.stderr with an object that has
        # no descriptor behind it.
        return sys.__stderr__.fileno()


def pytest_configure(config):
    if _seconds(config) > 0:
        # A descriptor of its own: during a test pytest points fd 2 at its capture.
        config.stash[STDERR_FD] = os.dup(_stderr_fileno())


def pytest_unconfigure(config):
    if (fd := config.stash.get(STDERR_FD, None)) is not None:
        del config.stash[STDERR_FD]
        os.close(fd)


def pytest_enter_pdb(config, pdb):
    """A person is at the prompt now, and a dump would land in the middle of it.

    ``pytest_leave_pdb`` fires on ``continue`` alone, so the watcher stays quiet until the
    next test rather than write into a prompt that ``next`` or ``quit`` left standing.
    """
    AT_PROMPT.set()


def _write(fd, text):
    """One text, one write: the watcher must not interleave with a test's own output."""
    if AT_PROMPT.is_set():
        return
    data = f"{text}\n".encode("utf-8", "backslashreplace")
    while data:
        written = os.write(fd, data)
        if not written:  # a descriptor that takes nothing more
            return
        data = data[written:]


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtest_protocol(item):
    timeout = _seconds(item.config)
    fd = item.config.stash.get(STDERR_FD, None)
    if timeout <= 0 or fd is None:
        return (yield)
    AT_PROMPT.clear()  # a debugger entered in an earlier test must not silence this one
    # ``log_stacks`` completes the sentence: "<label> is still running".
    label = f"stall dump: {item.nodeid} after {timeout:g}s"
    with log_stacks(label, timeout, lambda text: _write(fd, text), name=WATCHER):
        return (yield)
