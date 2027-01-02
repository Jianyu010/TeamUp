"""An unconfirmed restore whose event is already set pauses instead of spinning (#1119, F25).

A mention for a worker whose binding cannot be confirmed waits, and none of its time passes.
When the session's restoring event is already set, the wait returned at once, so the loop read
the journal again and again with no pause. The wait now pauses as long as the ordinary one,
which ends after half a second when the event is not set.

The real `await_restore` runs on a real journal with one held worker. Three passes are timed:
the third finds no worker, which ends the wait.
"""

import asyncio
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

from teamup_client._workers import Supervisor
from teamup_client.ipc import ClientError
from test_workers import grant, posix_policy  # noqa: F401 - the policy fixture and its marker

JOURNAL = """
    CREATE TABLE launches (
        task TEXT PRIMARY KEY, grant_id TEXT NOT NULL, number INTEGER,
        kind TEXT, session TEXT UNIQUE, member TEXT, epoch INTEGER, state TEXT,
        pid INTEGER, pgid INTEGER, started TEXT, reply_event TEXT,
        install_id TEXT, room_id TEXT, lead_id TEXT
    );
    CREATE TABLE replies (task TEXT, event INTEGER, state TEXT, PRIMARY KEY(task, event));
"""


def held_worker(grant):  # noqa: F811
    """A Supervisor with a real journal that holds one worker for a session."""
    config, path, _ = grant
    supervisor = Supervisor(config, path, run_turn=None)
    journal = config.socket_path.with_name(config.socket_path.name + ".workers.sqlite3")
    db = sqlite3.connect(journal, autocommit=True)
    db.executescript(JOURNAL)
    task, session, member = str(uuid4()), "worker-session", str(uuid4())
    db.execute(
        "INSERT INTO launches(task, grant_id, number, kind, session, member, epoch, state) "
        "VALUES (?, ?, 1, 'dsh', ?, ?, 1, 'active')",
        (task, supervisor.policy.digest, session, member),
    )
    supervisor.db = db
    supervisor.enabled = True
    supervisor.opened.set()
    return supervisor, db, task, session


def three_passes(supervisor, session):
    """How long three passes of the real wait take, each one a real journal read."""
    passes, real = [], supervisor._held_worker

    def held(session_key, *, raise_unreadable=False):
        passes.append(time.monotonic())
        return real(session_key, raise_unreadable=raise_unreadable) if len(passes) < 3 else None

    supervisor._held_worker = held
    try:
        started = time.monotonic()
        asyncio.run(supervisor.await_restore(session, 1))
        return time.monotonic() - started, len(passes)
    finally:
        supervisor._held_worker = real


@posix_policy
def test_an_unconfirmed_restore_with_a_set_event_pauses_like_the_ordinary_wait(grant):  # noqa: F811
    supervisor, db, _task, session = held_worker(grant)
    with closing(db):
        supervisor.wake_allowed = lambda *args: False  # the binding is not permitted

        async def no_answer(*args, **kwargs):
            raise ClientError("unavailable", "The Server did not answer")

        supervisor._child = no_answer  # so the binding stays unconfirmed
        supervisor.restoring[session] = asyncio.Event()  # the event is not set: the ordinary wait
        ordinary, passes = three_passes(supervisor, session)
        assert passes == 3
        assert ordinary >= 0.9, f"the ordinary wait took {ordinary:.3f} s for three passes"

        event = asyncio.Event()
        event.set()
        supervisor.restoring[session] = event  # the event is already set
        elapsed, passes = three_passes(supervisor, session)
        assert passes == 3
        assert elapsed >= 0.9, f"three passes took {elapsed:.3f} s: the wait did not pause"


@posix_policy
def test_a_confirmed_restore_returns_at_once(grant):  # noqa: F811
    supervisor, db, task, session = held_worker(grant)
    with closing(db):
        supervisor.wake_allowed = lambda *args: True

        async def answers(*args, **kwargs):
            return {"state": "bound"}

        supervisor._child = answers
        supervisor.active[session] = task  # the session is active again
        event = asyncio.Event()
        event.set()
        supervisor.restoring[session] = event
        elapsed, passes = three_passes(supervisor, session)
        assert passes == 1
        assert elapsed < 0.5, f"a confirmed restore waited {elapsed:.3f} s"
