"""Test-only: dump the Server's stacks when a test asks for it.

Loaded by the child through PYTHONPATH only when ``live_server`` starts
``teamup_server.main`` with ``TEAMUP_TEST_SERVER_STALL_DUMP=1``. A daemon
thread watches a trigger file; when it appears the child dumps every thread's
stack to stderr, which ``live_server`` writes to a file beside the database.
The test creates the trigger when a request times out, so the dump lands at the
moment of the stall instead of on a fixed timer, and it needs no signal.
"""

import faulthandler
import os
import sys
import threading
import time

FLAG = "TEAMUP_TEST_SERVER_STALL_DUMP"
TRIGGER_ENV = "TEAMUP_TEST_SERVER_STALL_TRIGGER"
POLL_SECONDS = 0.05


def watch():
    if os.environ.get(FLAG) != "1":
        return
    trigger = os.environ.get(TRIGGER_ENV)
    if not trigger:
        return
    print("stall-watch armed: on demand", file=sys.stderr, flush=True)

    def poll():
        while True:
            if os.path.exists(trigger):
                faulthandler.dump_traceback(all_threads=True, file=sys.stderr)
                sys.stderr.flush()
                try:
                    os.remove(trigger)
                except OSError:
                    pass
            time.sleep(POLL_SECONDS)

    threading.Thread(target=poll, name="teamup-test-stall-watch", daemon=True).start()


watch()
