"""Test-only: make SQLite commits take a controlled time, as a slow disk would.

A test adds this directory to a child's ``PYTHONPATH`` and sets
``TEAMUP_TEST_SLOW_FLUSH_FILE`` to a control file. While that file exists, every
``commit()`` in that process first sleeps for the number of seconds it holds, so
the write on the path is slow the way a slow flush or checkpoint is: it takes
time, and nothing waits on a lock.

Holding a lock instead is a different fault. Waiting for a lock ends after about
five seconds, so it cannot show what several slow flushes in one call do.

The delay is applied in ``commit()`` because that is where SQLite flushes; a
delay injected into ``os.fsync`` would not reach SQLite's own writes.
"""

import os
import sqlite3
import time

CONTROL = os.environ.get("TEAMUP_TEST_SLOW_FLUSH_FILE")


def _delay():
    try:
        with open(CONTROL, encoding="ascii") as handle:
            return float(handle.read().strip())
    except (OSError, ValueError):
        return 0.0


if CONTROL:
    _connect = sqlite3.connect

    class _SlowConnection(sqlite3.Connection):
        def commit(self):
            time.sleep(_delay())
            return super().commit()

    def connect(*args, **kwargs):
        kwargs.setdefault("factory", _SlowConnection)
        return _connect(*args, **kwargs)

    sqlite3.connect = connect
