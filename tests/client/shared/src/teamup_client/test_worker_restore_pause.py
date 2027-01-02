"""An unconfirmed restore whose event is already set pauses instead of spinning (#1119, F25).

A mention for a worker whose binding cannot be confirmed waits, and none of its time passes.
When the session's restoring event is already set, the wait returned at once, so the loop read
the journal again and again with no pause. The wait now pauses as long as the ordinary one,
which ends after half a second when the event is not set.

The same holds while the journal itself cannot be read (#1171, F3). Without a pause the wait never
gave control back: nothing else in the Client ran, and not even a cancellation reached it.

The real `await_restore` runs on a real journal with one held worker. Where passes are timed, the
third finds no worker, which ends the wait.
"""

import asyncio
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

import pytest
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
    if hasattr(supervisor, "opened"):  # Only the Client with saved answers has it (#1168).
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


SPINNING = 100  # Reads of the journal. A wait that gets here would go on forever, so it is broken off.


class Undecided:
    """A wait that cannot be decided yet, with its event already set, and the way out of it."""

    def __init__(self, supervisor, db, task, session, reason):
        self.supervisor, self.task, self.session, self.reason = supervisor, task, session, reason
        self.reads, real = 0, supervisor._held_worker
        event = asyncio.Event()
        event.set()
        supervisor.restoring[session] = event
        path = next(row[2] for row in db.execute("PRAGMA database_list"))
        self.other = sqlite3.connect(path, autocommit=True)
        db.execute("PRAGMA busy_timeout = 0")
        supervisor.wake_allowed = lambda *args: reason != "unconfirmed binding"

        async def no_answer(*args, **kwargs):
            raise ClientError("unavailable", "The Server did not answer")

        supervisor._child = no_answer
        if reason == "unreadable journal":
            self.other.execute("BEGIN EXCLUSIVE")

        def held(*args, **kwargs):
            self.reads += 1
            if self.reads > SPINNING:
                raise RuntimeError("the wait reads the journal without a pause")
            return real(*args, **kwargs)

        supervisor._held_worker = held

    def wait(self):
        return asyncio.create_task(self.supervisor.await_restore(self.session, 1))

    def resolve(self):
        """The journal can be read and the binding is permitted again, and the worker is back."""
        if self.reason == "unreadable journal":
            self.other.execute("ROLLBACK")
        self.supervisor.wake_allowed = lambda *args: True
        self.supervisor.active[self.session] = self.task


@posix_policy
@pytest.mark.parametrize("reason", ["unreadable journal", "unconfirmed binding"])
def test_an_undecided_wait_with_a_set_event_leaves_the_client_free(grant, reason):  # noqa: F811
    supervisor, db, task, session = held_worker(grant)
    with closing(db):
        undecided = Undecided(supervisor, db, task, session, reason)

        async def scenario():
            waiting = undecided.wait()
            # Something else in the same Client: it runs when its time has come.
            started = time.monotonic()
            await asyncio.sleep(1.2)
            late = time.monotonic() - started - 1.2
            assert not waiting.done(), f"the wait has ended: {waiting}"
            assert 2 <= undecided.reads <= 4, f"{undecided.reads} reads in 1.2 s"
            assert late < 1, f"the rest of the Client waited {late:.3f} s"

            # A cancellation from outside gets through while the reason is still there.
            waiting.cancel()
            done, _ = await asyncio.wait({waiting}, timeout=2)
            assert done and waiting.cancelled()

            # A new wait ends by itself once the reason is gone.
            waiting = undecided.wait()
            await asyncio.sleep(0.2)
            assert not waiting.done()
            undecided.resolve()
            await asyncio.wait_for(waiting, 5)

        with closing(undecided.other):
            asyncio.run(scenario())
