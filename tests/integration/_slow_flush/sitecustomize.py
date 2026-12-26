"""Test-only: make the commit of a write transaction take time, as on a slow disk.

A test adds this directory to a child's ``PYTHONPATH`` and sets
``TEAMUP_TEST_SLOW_FLUSH_FILE`` to a control file. While that file exists, a
commit in that process whose transaction changed rows first sleeps for the
number of seconds the file holds, so the write becomes durable late, as behind
a slow flush or checkpoint. The sleep runs before SQLite executes the
``COMMIT``, so no busy timeout cuts the delayed commit short, and the
transaction stays open meanwhile: another writer of the same file waits for it
and gets ``database is locked`` once its own busy timeout passes. A reader is
not held back. The commit of a transaction that changed no row is not delayed,
read-only or not: SQLite flushes nothing for it, whatever the disk.

The stores commit in four ways: ``with db:`` (both Client stores),
``BEGIN IMMEDIATE`` under ``with db:`` and then ``db.commit()`` (the notices
store's schema), ``COMMIT`` inside an ``executescript`` (the room store's
schema), and an explicit ``commit()`` after ``BEGIN IMMEDIATE`` on an
``isolation_level=None`` connection (Server). On Python 3.12.14 each of them
runs a ``COMMIT`` statement, and ``set_trace_callback`` sees every statement
with the ``BEGIN`` that opened its transaction, so the delay goes there.
Overriding ``commit()`` in Python would miss ``with db:``, which commits in C.

With ``TEAMUP_TEST_SLOW_FLUSH_TRACE`` set to a path, each delayed commit
appends one JSON line to ``<path>.<pid>``: the wall time, the process role,
the database file, how many rows changed, and ``wrote``, the tables of the
transaction's top-level ``INSERT``, ``UPDATE`` and ``DELETE`` statements. What
triggers wrote is not in it.

Only one ``sitecustomize`` is imported. This one comes first on ``PYTHONPATH``,
so it loads the stall watchers that ``test_loop.process`` arms otherwise.
"""

import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import suppress
from pathlib import Path

CONTROL = os.environ.get("TEAMUP_TEST_SLOW_FLUSH_FILE")
TRACE = os.environ.get("TEAMUP_TEST_SLOW_FLUSH_TRACE")
_HERE = Path(__file__).resolve().parent
_WRITE = re.compile(r"(?:INSERT|REPLACE)(?: OR \w+)? INTO (\w+)|UPDATE (\w+) SET|DELETE FROM (\w+)")


def _delay():
    try:
        with open(CONTROL, encoding="ascii") as handle:
            return float(handle.read().strip())
    except (OSError, ValueError):
        return 0.0


def _role():
    """``server``, or ``client`` and the folder that holds the Client's config."""
    argv = sys.orig_argv
    if argv[1:3] == ["-m", "teamup_server.main"]:
        return "server"
    if argv[1:3] == ["-m", "teamup_client.main"] and "--config" in argv:
        return f"client {Path(argv[argv.index('--config') + 1]).parent.name}"
    return "other"


def _watchers():
    for index, (flag, path) in enumerate((
        ("TEAMUP_TEST_CLIENT_STALL_DUMP", _HERE.parent / "_stall_watch"),
        ("TEAMUP_TEST_SERVER_STALL_TRIGGER", _HERE.parent.parent / "server" / "_stall_watch"),
    )):
        if os.environ.get(flag):
            spec = importlib.util.spec_from_file_location(
                f"_slow_flush_watcher_{index}", path / "sitecustomize.py"
            )
            spec.loader.exec_module(importlib.util.module_from_spec(spec))


if CONTROL:
    _connect = sqlite3.connect
    ROLE = _role()

    def connect(*args, **kwargs):
        connection = _connect(*args, **kwargs)
        # Asked of the connection itself, not of the path it was given.
        database = os.path.basename(connection.execute("PRAGMA database_list").fetchone()[2])
        began = connection.total_changes
        wrote = []

        def follow(statement):
            nonlocal began, wrote
            words = statement.split(None, 1)
            if not words:
                return
            word = words[0].rstrip(";").upper()
            if word.startswith("BEGIN"):
                began, wrote = connection.total_changes, []
            elif word in ("COMMIT", "END"):
                pause()
            elif match := _WRITE.search(statement):
                table = next(group for group in match.groups() if group)
                if table not in wrote:
                    wrote.append(table)

        def pause():
            changed = connection.total_changes - began
            if changed <= 0 or not (seconds := _delay()):
                return
            if TRACE:
                # The delay must not depend on the trace being writable.
                with suppress(OSError), open(f"{TRACE}.{os.getpid()}", "a", encoding="ascii") as trace:
                    trace.write(json.dumps({
                        "at": time.time(), "role": ROLE, "db": database,
                        "wrote": wrote, "changes": changed, "delay": seconds,
                    }) + "\n")
            time.sleep(seconds)

        connection.set_trace_callback(follow)
        return connection

    sqlite3.connect = connect
    _watchers()
