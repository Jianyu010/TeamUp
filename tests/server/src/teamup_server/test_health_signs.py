"""The health check neither loses a fault nor calls a broken Server healthy (#1020).

Written against docs/modules/server-health.md. Each case names its finding from the list in
#1020. Where the order of two things matters, the test makes that order: it interrupts the
code at each of its steps in turn, or waits until a condition holds. No order depends on a
pause. Every Server and database is temporary.
"""

from __future__ import annotations

import asyncio
import gc
import itertools
import json
import logging
import sqlite3
import sys
import threading
import time
import tracemalloc
from contextlib import contextmanager
from types import SimpleNamespace

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from starlette.concurrency import run_in_threadpool
from teamup_core import collaboration as core_module
from teamup_server import gateway as gateway_module
from teamup_server import health as health_module
from teamup_server import main as main_module
from teamup_server.collaboration import Collaboration, CollaborationError

from tests._env import allow
from tests.scenarios._stack import new_secret

OK = (200, {"status": "ok"})
SLOW = (200, {"status": "slow"})
STUCK = (503, {"status": "stuck"})
STUCK_AFTER = 30


def wait_until(condition, what):
    deadline = time.monotonic() + allow(15)
    while not condition():
        assert time.monotonic() < deadline, f"never happened: {what}"
        time.sleep(0.01)


# --- the record of storage errors ------------------------------------------------------------


@pytest.fixture
def core(tmp_path):
    """Collaboration alone: no Server loop writes or commits behind the test's back."""
    core = Collaboration(tmp_path / "signs.sqlite3", {})
    with core._transaction(write=True) as connection:
        connection.execute("CREATE TABLE health_signs (n)")
    yield core
    assert core.close(timeout=allow(15))


def write(core):
    with core._transaction(write=True) as connection:
        connection.execute("INSERT INTO health_signs VALUES (1)")


def fail(core, code):
    """One of the Server's reads fails with this storage error."""
    error = sqlite3.OperationalError("planted by the test")
    error.sqlite_errorcode = code
    with pytest.raises(sqlite3.OperationalError), core._transaction():
        raise error


class Interruption:
    """Run ``action`` on another thread at the ``step``-th line that this thread runs in
    Collaboration while ``counting``. An action that has to wait for this thread goes on later."""

    def __init__(self, step, action):
        self.left, self.counting, self.fired = step, False, False
        self._thread = threading.Thread(target=action, daemon=True)

    def _trace(self, frame, event, arg):
        if frame.f_code.co_filename != core_module.__file__:
            return None
        if self.counting and not self.fired and event in ("call", "line"):
            self.left -= 1
            if not self.left:
                self.fired = True
                self._thread.start()
                self._thread.join(0.2)
        return self._trace

    @contextmanager
    def watching(self):
        before = sys.gettrace()
        sys.settrace(self._trace)
        try:
            yield
        finally:
            sys.settrace(before)
            if self.fired:
                self._thread.join(allow(15))
                assert not self._thread.is_alive(), "the interrupting call never ended"


def test_a_commit_during_the_health_check_never_breaks_the_answer_about_storage(core):
    """F5: ``storage_error()`` gives the oldest fault or ``None``, whenever a commit ends them."""
    broken, step = {}, 0
    while True:
        step += 1
        fail(core, sqlite3.SQLITE_IOERR)
        fail(core, sqlite3.SQLITE_CANTOPEN)
        interruption = Interruption(step, lambda: write(core))
        with interruption.watching():
            interruption.counting = True
            try:
                answer = core.storage_error()
            except Exception as error:  # noqa: BLE001 - every kind of error is the finding
                broken[step] = repr(error)
            else:
                assert answer is None or answer[0] == "SQLITE_IOERR", answer
            interruption.counting = False
        if not interruption.fired:
            break
        assert core.storage_error() is None, "the commit did not end the faults"
    assert step > 1, "no step was interrupted"
    assert not broken, f"storage_error() raised when a commit came at these steps: {broken}"


def test_a_fault_that_comes_while_a_commit_finishes_is_not_lost(core):
    """F24: the commit ends the old fault, never a new one of the same kind."""
    lost, step = [], 0
    while True:
        step += 1
        fail(core, sqlite3.SQLITE_IOERR)
        interruption = Interruption(step, lambda: fail(core, sqlite3.SQLITE_IOERR))

        def count_from_the_commit(statement, interruption=interruption):
            if statement.upper().startswith("COMMIT"):
                interruption.counting = True

        with interruption.watching(), core._transaction(write=True) as connection:
            connection.execute("INSERT INTO health_signs VALUES (1)")
            connection.set_trace_callback(count_from_the_commit)
        after = core.storage_error()
        if not interruption.fired:
            break
        if after is None:
            lost.append(step)
        write(core)
        assert core.storage_error() is None
    assert step > 1, "no step was interrupted"
    assert after is None, "a commit without a new fault ends the old one"
    assert not lost, f"the new fault was lost when it came at these steps after the commit: {lost}"


def test_a_fault_that_comes_while_a_commit_finishes_has_its_own_age(core, monkeypatch):
    """The commit ended the old fault, so a new one of the same kind counts from 0 seconds.

    The clock stands still from the commit until the question, so the age is exactly 0."""
    now, aged, step = 1000.0, {}, 0
    monkeypatch.setattr(core_module, "monotonic", lambda: now)
    while True:
        step += 1
        fail(core, sqlite3.SQLITE_IOERR)
        now += STUCK_AFTER + 10
        interruption = Interruption(step, lambda: fail(core, sqlite3.SQLITE_IOERR))

        def count_from_the_commit(statement, interruption=interruption):
            if statement.upper().startswith("COMMIT"):
                interruption.counting = True

        with interruption.watching(), core._transaction(write=True) as connection:
            connection.execute("INSERT INTO health_signs VALUES (1)")
            connection.set_trace_callback(count_from_the_commit)
        after = core.storage_error()
        if not interruption.fired:
            break
        if after is not None and after != ("SQLITE_IOERR", 0):  # a lost one is the case above
            aged[step] = after
        write(core)
        assert core.storage_error() is None
    assert step > 1, "no step was interrupted"
    assert not aged, f"a new fault did not count from 0, by step after the commit: {aged}"


def end_a_commit(core, how, during):
    """Commit, run ``during`` on this thread while SQLite commits, and end as ``how`` says."""
    seen = []

    def on_commit(statement):
        if statement.upper().startswith("COMMIT") and not seen:
            seen.append(True)
            during()

    if how == "write test":  # its own connection, so the callback is set where it opens one
        connect = core._connect

        def traced(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_trace_callback(on_commit)
            return connection

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(core, "_connect", traced)
            core.retry_storage()
    else:
        try:
            with core._transaction(write=True) as connection:
                if how == "refused":  # SQLite looks at this reference only when it commits
                    connection.execute("CREATE TABLE health_parent (n INTEGER PRIMARY KEY)")
                    connection.execute(
                        "CREATE TABLE health_child (n REFERENCES health_parent DEFERRABLE INITIALLY DEFERRED)")
                    connection.execute("INSERT INTO health_child VALUES (1)")
                else:
                    connection.execute("INSERT INTO health_signs VALUES (1)")
                connection.set_trace_callback(on_commit)
        except sqlite3.IntegrityError:
            assert how == "refused"
        else:
            assert how == "ordinary"
    assert seen, "nothing was committed"


@pytest.mark.parametrize("code, name, how, age", [
    (sqlite3.SQLITE_IOERR, "SQLITE_IOERR", "ordinary", 5),
    (sqlite3.SQLITE_IOERR, "SQLITE_IOERR", "refused", 45),
    (sqlite3.SQLITE_FULL, "SQLITE_FULL", "ordinary", 45),
    (sqlite3.SQLITE_FULL, "SQLITE_FULL", "refused", 45),
    (sqlite3.SQLITE_FULL, "SQLITE_FULL", "write test", 5),
])
def test_only_a_successful_commit_that_ends_the_fault_gives_it_a_new_age(
    core, monkeypatch, code, name, how, age
):
    """The same fault comes again during a commit, 40 seconds after the first and 5 before the end.

    Until the commit has succeeded nothing is over, so the Server must not look better meanwhile.
    An ordinary commit never ends a full database; the write test does."""
    now, meanwhile = 1000.0, []
    monkeypatch.setattr(core_module, "monotonic", lambda: now)
    fail(core, code)
    now += 40

    def during():
        nonlocal now
        fail(core, code)
        meanwhile.append(core.storage_error())
        now += 5
        meanwhile.append(core.storage_error())

    end_a_commit(core, how, during)
    after = core.storage_error()
    assert meanwhile == [(name, 40), (name, 45)], "the fault looked new before the commit had succeeded"
    assert after == (name, age)


# --- the probe and the log, with a clock that only the test moves ----------------------------


class Storage:
    """The part of Collaboration that the health check reads, set by the test."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.commit_at = self.fault = None
        self.reading = lambda: 0.0  # how long it takes to read the time of the last commit
        self.probe = lambda: None
        monkeypatch.setattr(health_module, "monotonic", lambda: self.now)
        self.health = health_module.Health(self, stopping=lambda: False, last_finished=lambda: None)

    async def answer(self):
        response = await self.health.answer()
        return response.status_code, json.loads(response.body)

    def probe_storage(self):
        self.probe()

    def seconds_since_commit(self):
        self.now += self.reading()
        return None if self.commit_at is None else self.now - self.commit_at

    def write_turn(self):
        return None

    def storage_error(self):
        return self.fault


@pytest.mark.parametrize("commit, expected", [("before the failure", SLOW), ("after the failure", OK)])
def test_a_commit_ends_only_a_probe_failure_that_came_before_it(monkeypatch, commit, expected):
    """F13: a write commits while the probe runs, and then the probe fails."""
    storage = Storage(monkeypatch)
    running, go_on = threading.Event(), threading.Event()

    def probe():
        running.set()
        go_on.wait(allow(15))
        raise RuntimeError("planted by the test")

    def commit_now():
        storage.now += 0.1
        storage.commit_at = storage.now
        storage.now += 0.1

    async def scenario():
        storage.probe = probe
        asking = asyncio.create_task(storage.answer())
        try:
            await asyncio.to_thread(wait_until, running.is_set, "the probe runs")
            if commit == "before the failure":
                commit_now()
        finally:
            go_on.set()
        await asking
        await storage.answer()  # the probe has failed by now, however slow the first answer was
        if commit == "after the failure":
            commit_now()
        assert await storage.answer() == expected

    asyncio.run(scenario())


def broken():
    raise RuntimeError("planted by the test")


def test_one_failure_after_a_commit_is_not_enough_for_stuck(monkeypatch):
    """The commit ended the old failure. What counts is the first probe that failed after it,
    not the time since the commit, when nobody asked."""
    storage = Storage(monkeypatch)
    storage.probe = broken
    start, answers = storage.now, {}

    async def scenario():
        for second in (0, 50, 60, 70, 79, 85):
            if second == 50:
                storage.commit_at = start + 5
            storage.now = start + second
            answers[second] = await storage.answer()

    asyncio.run(scenario())
    assert answers == {0: SLOW, 50: SLOW, 60: SLOW, 70: SLOW, 79: SLOW, 85: STUCK}


async def fail_after_a_commit_during_the_probe(storage, *, commit, failure):
    """A probe starts now, a write commits and then the probe fails, so many seconds later."""
    running, go_on, start = threading.Event(), threading.Event(), storage.now

    def probe():
        running.set()
        go_on.wait(allow(15))
        broken()

    storage.probe = probe
    asking = asyncio.create_task(storage.answer())
    try:
        await asyncio.to_thread(wait_until, running.is_set, "the probe runs")
        await asking  # waited its second, so nobody reads the clock while the test moves it
        storage.commit_at = start + commit
        storage.now = start + failure
    finally:
        go_on.set()
    probing = storage.health._probe
    await asyncio.wait({probing}, timeout=allow(15))
    assert probing.done()
    storage.probe = broken


@pytest.mark.parametrize("failed_before", [False, True], ids=["first failure", "failed before"])
def test_a_probe_that_fails_after_a_commit_counts_from_the_commit(monkeypatch, failed_before):
    """The probe was already running at the commit, so it was failing from then on."""
    storage = Storage(monkeypatch)
    answers = {}

    async def scenario():
        if failed_before:
            storage.probe = broken
            assert await storage.answer() == SLOW
            storage.now += 10
        start = storage.now
        await fail_after_a_commit_during_the_probe(storage, commit=10, failure=20)
        for second in (30, 39, 45):
            storage.now = start + second
            answers[second] = await storage.answer()

    asyncio.run(scenario())
    assert answers == {30: SLOW, 39: SLOW, 45: STUCK}


def test_a_server_that_keeps_failing_stays_stuck_however_long_reading_the_clock_takes(monkeypatch):
    """The Server works out the time of the commit from two readings of the clock, so the same
    commit comes out a little different each time. That must not count as a new commit."""
    storage = Storage(monkeypatch)
    readings = itertools.cycle((0.004, 0.0, 0.002, 0.007, 0.001))
    storage.reading = lambda: next(readings)
    answers = {}

    async def scenario():
        start = storage.now
        await fail_after_a_commit_during_the_probe(storage, commit=10, failure=20)
        for second in range(30, 151, 6):
            storage.now = start + second
            answers[second] = await storage.answer()

    asyncio.run(scenario())
    assert answers == {second: SLOW if second < 40 else STUCK for second in answers}


async def cancel_a_running_probe(storage, *, after):
    """A probe starts now and is cancelled so many seconds later, while it still runs."""
    running, go_on = threading.Event(), threading.Event()

    def probe():
        running.set()
        go_on.wait(allow(15))

    storage.probe = probe
    before = asyncio.all_tasks()
    asking = asyncio.create_task(storage.answer())
    try:
        await asyncio.to_thread(wait_until, running.is_set, "the probe runs")
        await asking  # waited its second, so only the probe is left
        (probing,) = asyncio.all_tasks() - before
        storage.now += after
        probing.cancel()
        go_on.set()
        await asyncio.wait({probing}, timeout=allow(15))
        assert probing.cancelled(), "the cancellation did not go on to the outside"
    finally:
        go_on.set()


@pytest.mark.parametrize("failed_before, stuck_at", [(False, 50), (True, 30)], ids=["nothing before", "failed before"])
def test_a_cancelled_probe_is_no_result(monkeypatch, failed_before, stuck_at):
    """F12: it neither begins a row of failures nor ends one, and nobody gets it as an answer.
    The probe runs from second 10 to 20. Every other probe fails."""
    storage = Storage(monkeypatch)
    start, answers, probes = storage.now, {}, []

    def failing():
        probes.append(storage.now - start)
        broken()

    async def scenario():
        if failed_before:
            storage.probe = failing
            assert await storage.answer() == SLOW
        storage.now = start + 10
        await cancel_a_running_probe(storage, after=10)
        probes.clear()
        storage.probe = failing
        for second in range(20, 56, 5):
            storage.now = start + second
            answers[second] = await storage.answer()

    asyncio.run(scenario())
    assert probes[0] == 20, "the request after the cancellation got a result that does not exist"
    assert answers == {second: SLOW if second < stuck_at else STUCK for second in answers}


def test_a_cancelled_probe_does_not_make_a_working_server_slow(monkeypatch):
    """F12: the next request asks again and gets that answer."""
    storage = Storage(monkeypatch)

    async def scenario():
        await cancel_a_running_probe(storage, after=10)
        storage.probe = lambda: None
        assert await storage.answer() == OK

    asyncio.run(scenario())


def test_a_long_row_of_failures_stays_stuck_and_small_until_a_commit(monkeypatch):
    """Nothing has been committed for hours and every probe fails. The Server stays ``stuck``,
    keeps no entry for each probe, and starts counting again after a commit."""
    storage = Storage(monkeypatch)
    storage.probe = broken
    storage.commit_at = storage.now
    kept = []

    async def ask(times):
        answers = []
        for _ in range(times):
            storage.now += 5
            answers.append(await storage.answer())
        return answers

    def kept_by_the_health_check():
        gc.collect()
        mine = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(True, health_module.__file__)])
        return sum(trace.size for trace in mine.traces)

    async def scenario():
        assert await ask(7) == [SLOW] * 6 + [STUCK]
        for probes in (1000, 3000):
            assert all(answer == STUCK for answer in await ask(probes))
            kept.append(kept_by_the_health_check())
        storage.commit_at = storage.now + 1
        assert await ask(7) == [SLOW] * 6 + [STUCK]

    tracemalloc.start()
    try:
        asyncio.run(scenario())
    finally:
        tracemalloc.stop()
    # One number for each probe would already be 24,000 bytes.
    assert kept[1] - kept[0] < 12_000, f"3000 more failed probes added {kept[1] - kept[0]} bytes"


def test_a_warning_that_keeps_coming_back_is_logged_once_a_minute_with_its_count(monkeypatch, caplog):
    """F20: a fault comes and goes for a minute. Every answer is right, the log stays short."""
    storage = Storage(monkeypatch)

    async def scenario():
        for ask in range(21):  # every 3 seconds, from second 0 to second 60
            storage.fault = ("SQLITE_BUSY", 0.0) if ask % 2 == 0 else None
            assert await storage.answer() == (OK if storage.fault is None else SLOW)
            storage.now += 3

    with caplog.at_level(logging.WARNING, logger=health_module.__name__):
        asyncio.run(scenario())
    lines = [record.getMessage() for record in caplog.records]
    warning = "Health is slow: storage error (SQLITE_BUSY)"
    # Seconds 6, 12, ... 54 are the nine times that got no line of their own.
    assert [line for line in lines if "slow" in line] == [
        warning, f"{warning} (9 times since the last such line)",
    ]
    assert len(lines) == 3  # and one "Health is ok"


# --- worker threads, on a whole Server -------------------------------------------------------


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A whole Server in this process. Its clock is the real one plus ``ahead`` seconds."""
    made = SimpleNamespace(ahead=0.0, core=None, key=new_secret(), callers=[])

    class Recorded(main_module.Collaboration):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.core = self

    monkeypatch.setattr(main_module, "Collaboration", Recorded)
    for module in (core_module, gateway_module, health_module):
        monkeypatch.setattr(module, "monotonic", lambda: time.monotonic() + made.ahead)
    app = main_module.create_app(tmp_path / "threads.sqlite3", enrollment_keys={"alice": made.key})
    with TestClient(app) as made.client:

        async def limiter():
            return anyio.to_thread.current_default_thread_limiter()

        made.threads = made.client.portal.call(limiter)
        try:
            yield made
        finally:
            # Whatever they waited for is released by now, also after a failure.
            for caller in made.callers:
                caller.join(allow(15))
            assert not any(caller.is_alive() for caller in made.callers), "a request never ended"


def answer_within(server, seconds, method, path):
    """The answer of a request that must not need a worker thread. If it does need one, this
    fails after ``seconds``, and the test goes on to free the threads."""
    answers = []
    caller = threading.Thread(
        target=lambda: answers.append(server.client.request(method, path)), daemon=True
    )
    server.callers.append(caller)
    caller.start()
    caller.join(seconds)
    assert answers, f"{method} {path} gave no answer within {seconds} s"
    return answers[0]


def ask(server):
    response = answer_within(server, 2, "GET", "/v1/health")  # the contract's limit for a test
    return response.status_code, response.json()


@contextmanager
def every_thread_taken(server):
    """No request gets a worker thread, and whoever asks next has to queue."""
    release = threading.Event()

    async def occupy():
        return [
            asyncio.create_task(run_in_threadpool(release.wait))
            for _ in range(2 * int(server.threads.total_tokens))
        ]

    tasks = server.client.portal.call(occupy)
    try:
        threads = server.threads
        wait_until(
            lambda: threads.borrowed_tokens == threads.total_tokens
            and threads.statistics().tasks_waiting > 0,
            "every worker thread is taken",
        )
        yield
    finally:
        release.set()
        wait_until(lambda: all(task.done() for task in tasks), "the threads are free again")


def test_an_answer_without_a_worker_thread_does_not_hide_that_all_are_taken(server):
    """F11: a 405 needs no thread, so it proves nothing about them."""
    with every_thread_taken(server):
        assert ask(server) == SLOW
        server.ahead += STUCK_AFTER
        assert answer_within(server, allow(5), "DELETE", "/v1/version").status_code == 405
        assert ask(server) == STUCK, "a 405 counted as progress"


@pytest.mark.parametrize("code, status", [("unauthorized", 401), ("invalid_request", 422)])
def test_a_handler_that_ran_and_returned_is_progress_whatever_its_status(
    server, monkeypatch, code, status
):
    """F11, the other side: the handler's own 401 or 422 is progress."""
    running, go_on, answers = threading.Event(), threading.Event(), []

    def login(self, *args, **kwargs):
        running.set()
        go_on.wait(allow(30))
        raise CollaborationError(code)

    def request():
        body = {"username": "somebody", "password": "any password"}
        answers.append(server.client.post("/v1/auth/login", json=body).status_code)

    monkeypatch.setattr(main_module.Collaboration, "login", login)
    requesting = threading.Thread(target=request, daemon=True)
    requesting.start()
    server.callers.append(requesting)
    try:
        wait_until(running.is_set, "the handler runs")
        with every_thread_taken(server):
            assert ask(server) == SLOW
            server.ahead += STUCK_AFTER
            assert ask(server) == STUCK
            go_on.set()
            requesting.join(allow(15))
            assert answers == [status]
            assert ask(server) == SLOW, f"a handler that returned {status} was no progress"
    finally:
        go_on.set()


def test_writers_on_every_worker_thread_silence_the_version_but_not_the_health_check(server):
    """F21: asks only once the forty real writes have really taken every thread."""
    client, token = server.client, new_secret()
    enrolled = client.post(
        "/v1/members", headers={"Authorization": f"Bearer {server.key}"},
        json={"harness_instance_id": "h", "session_key": "writer", "name": "writer",
              "description": "Writes in this test.", "member_token": token},
    )
    assert enrolled.status_code == 200, enrolled.text
    has_turn, release, written, versions = threading.Event(), threading.Event(), [], []

    def hold():
        with server.core._transaction(write=True):
            has_turn.set()
            release.wait(allow(60))

    def create(n):
        written.append(client.post(
            "/v1/rooms", headers={"Authorization": f"Bearer {token}"}, json={"name": f"room-{n}"},
        ).status_code)

    def version():
        versions.append(client.get("/v1/version").status_code)

    count = int(server.threads.total_tokens)
    threads = [threading.Thread(target=hold, daemon=True)]
    threads += [threading.Thread(target=create, args=(n,), daemon=True) for n in range(count)]
    try:
        threads[0].start()
        wait_until(has_turn.is_set, "a write has the turn")
        for thread in threads[1:]:
            thread.start()
        wait_until(lambda: server.threads.borrowed_tokens == count, "every worker thread is taken")
        threads.append(threading.Thread(target=version, daemon=True))
        threads[-1].start()
        wait_until(lambda: server.threads.statistics().tasks_waiting > 0, "the version request waits")
        assert ask(server) == SLOW
        server.ahead += STUCK_AFTER
        assert ask(server) == STUCK
        assert not versions, "GET /v1/version answered although no worker thread was free"
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(allow(30))
    assert written == [200] * count
    assert versions == [200]
