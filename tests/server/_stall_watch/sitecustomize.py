"""Test-only: dump a child process's stacks when a test asks for it.

A test adds this directory to the child's PYTHONPATH and sets
``TEAMUP_TEST_SERVER_STALL_DUMP=1`` and a trigger path. A daemon thread waits
for that file to appear, writes every thread's stack to ``<trigger>.out`` and to
stderr, then removes the trigger. The test creates the file while a request is
still stalled, so there is no fixed timer and no signal (Windows has no usable
one). A dump holds file names, line numbers and function names, never values.

With ``TEAMUP_TEST_STALL_DUMP_LOG`` set, every dump is also appended to that file.
pytest hides a passing test's output, so a stall that recovers shows only there.
"""

import faulthandler
import os
import sys
import threading
import time
from contextlib import contextmanager

FLAG = "TEAMUP_TEST_SERVER_STALL_DUMP"
TRIGGER_ENV = "TEAMUP_TEST_SERVER_STALL_TRIGGER"
LOG_ENV = "TEAMUP_TEST_STALL_DUMP_LOG"
POLL_SECONDS = 0.05
# Well below the 5 seconds a test waits for the dump.
LOG_TURN_SECONDS = 2


@contextmanager
def turn(kept):
    """Let one process append at a time: Windows seeks to the end, then writes."""
    if sys.platform != "win32":
        yield
        return
    import msvcrt

    with open(f"{kept}.lock", "a+b") as lock:
        # LK_LOCK would retry only once a second. Windows releases it if this process is killed.
        deadline = time.monotonic() + LOG_TURN_SECONDS
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def dump(trigger):
    # A lag far above the poll interval means the process could not run.
    lag = time.time() - os.stat(trigger).st_mtime
    header = f"stall-watch dump, {max(lag, 0):.2f}s after it was asked for\n"
    sys.stderr.write(header)
    sys.stderr.flush()
    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    with open(f"{trigger}.out", "w", encoding="utf-8") as output:
        output.write(header)
        output.flush()
        faulthandler.dump_traceback(file=output, all_threads=True)
    if kept := os.environ.get(LOG_ENV):
        # "-m teamup_server.main": which program this is, without its arguments.
        program = " ".join(sys.orig_argv[1:3]) if "-m" in sys.orig_argv[1:2] else "-c"
        with open(f"{trigger}.out", encoding="utf-8") as output:
            text = f"--- {program}, pid {os.getpid()}: {output.read()}\n"
        # One write, because several processes append to this file.
        with turn(kept), open(kept, "a", encoding="utf-8") as log:
            log.write(text)


def consume(trigger):
    """Remove the trigger, which also tells the test that the dump is complete."""
    # Windows refuses while the test still has the new file open, so retry.
    for _ in range(100):
        try:
            os.remove(trigger)
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(POLL_SECONDS)
        else:
            return True
    return False


def poll(trigger):
    while True:
        if os.path.exists(trigger):
            try:
                dump(trigger)
            except OSError as error:
                print(f"stall-watch dump failed: {type(error).__name__}", file=sys.stderr)
            if not consume(trigger):
                # Stop, rather than dump again on every poll.
                print("stall-watch stopped: trigger not removed", file=sys.stderr)
                return
        time.sleep(POLL_SECONDS)


def watch():
    if os.environ.get(FLAG) != "1":
        return
    # A crash inside a library, such as a Windows access violation, also leaves stacks.
    faulthandler.enable()
    trigger = os.environ.get(TRIGGER_ENV)
    if not trigger:
        return
    # A process this one starts must not take its dump requests.
    del os.environ[TRIGGER_ENV]
    print("stall-watch armed: on demand", file=sys.stderr, flush=True)
    threading.Thread(
        target=poll, args=(trigger,), name="teamup-test-stall-watch", daemon=True
    ).start()


watch()
