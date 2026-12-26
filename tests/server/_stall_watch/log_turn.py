"""One writer at a time on the shared stall log.

The children append their dumps to ``TEAMUP_TEST_STALL_DUMP_LOG`` and the
parent appends the ``=== <test>`` header before it asks for them. Both go
through :func:`append`, so a header cannot land inside a dump. Windows seeks
to the end and then writes, which is why this is a byte-range lock on a side
file rather than append mode alone. A writer that cannot take the lock within
``LOG_TURN_SECONDS`` says so on stderr and leaves the log alone.
"""

import sys
import time
from contextlib import contextmanager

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


def append(kept, text):
    """Append one block to the shared log, or say on stderr why it was skipped."""
    try:
        with turn(kept), open(kept, "a", encoding="utf-8") as log:
            log.write(text)
    except OSError as error:
        print(
            f"stall-watch: shared log skipped ({type(error).__name__})",
            file=sys.stderr,
            flush=True,
        )
