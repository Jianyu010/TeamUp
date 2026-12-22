"""Test-only: dump the Server's stacks while a test waits on a stalled request.

Loaded by the child through PYTHONPATH only when ``live_server`` starts
``teamup_server.main`` with ``TEAMUP_TEST_SERVER_STALL_DUMP=1``. The Server has
no readiness endpoint to cancel on, so the dump repeats: what we want is a
stack at the moment a request stalls partway through a run. The dumps land in
the child's stderr file, which the harness reads on a read timeout.
"""

import faulthandler
import os
import sys

FLAG = "TEAMUP_TEST_SERVER_STALL_DUMP"
SECONDS_ENV = "TEAMUP_TEST_SERVER_STALL_SECONDS"
DEFAULT_SECONDS = 4.0


def watch():
    if os.environ.get(FLAG) != "1":
        return
    seconds = float(os.environ.get(SECONDS_ENV, DEFAULT_SECONDS))
    print(f"stall-watch armed: {seconds}s", file=sys.stderr, flush=True)
    faulthandler.dump_traceback_later(seconds, exit=False, repeat=True)


watch()
