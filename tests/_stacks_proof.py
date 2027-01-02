"""Show that faulthandler's timer dump hangs a busy process, and that the safe one does not.

    python tests/_stacks_proof.py old|new|sync [SECONDS] [INTERVAL] [FILE]

A busy test run is threads starting and ending while the main thread calls a variety of
functions, so that is what this program does for SECONDS seconds. Every INTERVAL seconds it
dumps every thread's stacks:

old   ``faulthandler.dump_traceback_later(repeat=True)``, whose timer reads the frames of
      running threads without the GIL (#902);
new   ``tests._stacks.log_stacks``, a daemon thread that writes ``sys._current_frames()``
      while it holds the GIL;
sync  ``faulthandler.dump_traceback(all_threads=True)`` from a Python thread, which holds
      the GIL: what ``tests/server/_stall_watch/sitecustomize.py`` does on demand.

It prints how many dumps it wrote and exits 0. A watchdog exits 3 when the program is still
inside the dump SECONDS + 15 later, which is the endless loop of the timer thread:
``cancel_dump_traceback_later()`` then never returns. A crash ends it without a line, as a
Windows access violation or as exit -11 on Linux.
"""

import faulthandler
import os
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

LABEL = "stall-dump"
HANG_GRACE_SECONDS = 15


def helper():
    """``tests._stacks.log_stacks``, whatever the current directory is."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from tests._stacks import log_stacks

    return log_stacks


def marker(mode):
    """The text that starts every dump of this mode."""
    return "Timeout (" if mode == "old" else f"{LABEL} is still running"


def count(path, mode):
    try:
        with open(path, encoding="utf-8", errors="replace") as source:
            return source.read().count(marker(mode))
    except OSError:
        return 0


def write(output, text):
    output.write(f"{text}\n")
    output.flush()


def sync_dump(output, interval, ended):
    """What the Server's stall watcher does: faulthandler, from a thread that holds the GIL."""
    while not ended.wait(interval):
        write(output, f"{LABEL} is still running")
        faulthandler.dump_traceback(file=output, all_threads=True)


@contextmanager
def dumps(mode, interval, output):
    """Dump every thread's stacks every ``interval`` seconds until the block ends."""
    if mode == "old":
        faulthandler.dump_traceback_later(interval, repeat=True, file=output)
        try:
            yield
        finally:
            faulthandler.cancel_dump_traceback_later()
    elif mode == "new":
        with helper()(LABEL, interval, lambda text: write(output, text)):
            yield
    else:
        ended = threading.Event()
        thread = threading.Thread(target=sync_dump, args=(output, interval, ended), daemon=True)
        thread.start()
        try:
            yield
        finally:
            ended.set()
            thread.join()


def call_varied(depth=4):
    """A variety of calls, so that frames come and go while a dump reads them."""
    total = 0
    for index in range(300):
        total += len(f"{index}:{total}") % 7
    if depth:
        total += call_varied(depth - 1)
    return total


def churn(stop):
    """Threads that start and end all the time."""
    while not stop.is_set():
        threads = [threading.Thread(target=call_varied) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()


def main(argv):
    mode = argv[1] if len(argv) > 1 else "old"
    seconds = float(argv[2]) if len(argv) > 2 else 20.0
    interval = float(argv[3]) if len(argv) > 3 else 0.05
    path = argv[4] if len(argv) > 4 else os.path.join(
        tempfile.gettempdir(), f"stall-dump-{mode}-{os.getpid()}.txt"
    )
    if sys.platform == "win32":
        # A crash must end the process, not wait for a Windows error report.
        import ctypes

        ctypes.windll.kernel32.SetErrorMode(0x0002)  # SEM_NOGPFAULTERRORBOX
    with open(path, "w", encoding="utf-8", buffering=1) as output:
        print(f"{mode}: dumping every {interval:g}s for {seconds:g}s into {path}", flush=True)

        def hung():
            print(f"{mode}: HUNG inside the dump after {count(path, mode)} dumps", flush=True)
            os._exit(3)

        watchdog = threading.Timer(seconds + HANG_GRACE_SECONDS, hung)
        watchdog.daemon = True
        watchdog.start()
        stop = threading.Event()
        busy = threading.Thread(target=churn, args=(stop,), daemon=True)
        busy.start()
        try:
            with dumps(mode, interval, output):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    call_varied()
        finally:
            stop.set()
            busy.join(timeout=5)
            watchdog.cancel()
        output.flush()
    print(f"{mode}: finished after {count(path, mode)} dumps", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
