"""Remove a test's folder once the processes that used it have stopped."""

import shutil
import sys
import time
from pathlib import Path

REMOVE_WITHIN = 10


def remove_folder(root, *, within=REMOVE_WITHIN):
    """Remove ``root``, waiting up to ``within`` seconds for files still in use.

    Windows refuses to delete a file that another process has open, such as one
    that is just exiting or a virus scanner. This never raises, because it also
    runs while an earlier error unwinds. It names what it could not remove.
    """
    root = Path(root)
    deadline = time.monotonic() + within
    while True:
        errors = []
        shutil.rmtree(root, onexc=lambda _call, *failure, kept=errors: kept.append(failure))
        if not root.exists():
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    for path, error in errors:
        name = Path(path).relative_to(root).as_posix()
        print(
            f"cleanup: {name} is still there after {within:g}s: "
            f"{type(error).__name__} {getattr(error, 'winerror', None) or error.errno}",
            file=sys.stderr,
        )
