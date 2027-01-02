"""Log where every thread of this process is while something runs for long.

Standard library only, so that a child process can use it as well.

Not ``faulthandler.dump_traceback_later``: its timer reads the frames of running threads
without the GIL, which can crash or hang a healthy process (seen on Python 3.12 and 3.13).
The thread here holds the GIL while it reads them. It therefore cannot show a thread that
blocks in C while that thread holds the GIL: then nothing is written.
"""

import sys
import threading
import traceback
from contextlib import contextmanager, suppress


def stacks():
    """Where every other thread is. It returns text only: a kept frame keeps files open."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    lines = []
    for ident, frame in sys._current_frames().items():
        if ident != threading.get_ident():
            lines.append(f"Thread {names.get(ident, ident)} (most recent call first):")
            lines += [
                f'  File "{at.f_code.co_filename}", line {line} in {at.f_code.co_name}'
                for at, line in traceback.walk_stack(frame)
            ]
    return "\n".join(lines)


@contextmanager
def log_stacks(label, interval, write, name="log-stacks"):
    """Call ``write`` with ``label`` and the stacks each ``interval`` seconds until the end.

    ``write`` takes one text without a final newline, and is called on another thread.
    ``name`` is that thread's name; a caller that keeps its watcher for longer than one
    block gives it a name of its own, so that a block's own thread stays recognisable.
    """
    ended = threading.Event()

    def watch():
        while not ended.wait(interval):
            with suppress(OSError):  # such as a full disk; the next one may succeed
                write(f"{label} is still running\n{stacks()}")

    thread = threading.Thread(target=watch, name=name, daemon=True)
    thread.start()
    try:
        yield
    finally:
        ended.set()
        thread.join()
