"""The Server health check, ``GET /v1/health`` (docs/modules/server-health.md, #827).

One test per line of the contract's table of simple use cases, plus the rules the table leans
on. The tests are written against the contract, not against the code of the health check; on a
Server without it the path answers 404 and every test here fails for that reason.

The tests own the clock: ``Clock`` stands in for ``monotonic`` of ``teamup_server.health``, the
way ``test_maintenance_slow_pass`` stands in for ``monotonic`` of ``maintenance``. Where the
contract speaks of real time (every answer within about 1 second; one real frozen Server) the
tests use real time. Every Server is temporary: a test database with the in-process Gateway, or
one child process. Nothing touches a real profile or data.
"""

from __future__ import annotations

import importlib
import logging
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from teamup_server import main as server_main

from tests.scenarios._stack import Server, Workspace

HEALTH = "/v1/health"
LOGGER = "teamup_server.health"
STUCK_AFTER = 30  # seconds from a sign to stuck
PROBE_REUSE = 5  # seconds a finished probe is used again
WRITE_TEST_EVERY = 5
FULL = "database or disk is full"


class Clock:
    """The test's monotonic clock. ``advance`` moves it."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def health_module():
    """``teamup_server.health`` when this Server has the health check, else None."""
    try:
        return importlib.import_module("teamup_server.health")
    except ImportError:
        return None


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A running in-process Server on a test database; the test's clock drives the health check."""
    database = tmp_path / "health.sqlite3"
    clock = Clock()
    made = SimpleNamespace(collaboration=None, gateway=None)
    real_collaboration, real_gateway = server_main.Collaboration, server_main.Gateway

    class RecordingCollaboration(real_collaboration):  # keeps the class's static methods
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.collaboration = self

    class RecordingGateway(real_gateway):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.gateway = self

    collaboration, gateway = RecordingCollaboration, RecordingGateway

    monkeypatch.setattr(server_main, "Collaboration", collaboration)
    monkeypatch.setattr(server_main, "Gateway", gateway)
    module = health_module()
    if module is not None and hasattr(module, "monotonic"):
        monkeypatch.setattr(module, "monotonic", clock.monotonic)
    with TestClient(server_main.create_app(database)) as client:
        yield SimpleNamespace(
            client=client, clock=clock, database=database, module=module,
            collaboration=made.collaboration, gateway=made.gateway,
        )


def ask(server, **kwargs):
    kwargs.setdefault("timeout", 2)  # the contract: every answer within 2 seconds for a test
    return server.client.get(HEALTH, **kwargs)


def answer(server, **kwargs):
    """The health answer as ``(status, body)``; 404 is reported as such, not as a body."""
    response = ask(server, **kwargs)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def loop_of(server):
    """The Gateway's event loop, for scheduling work on its worker threads."""
    return server.client.portal.call(_running_loop)


def _running_loop():
    import asyncio

    return asyncio.get_running_loop()


def _settled(loop, futures):
    """Wait, from a test thread, for futures that belong to the Gateway's loop."""
    import asyncio

    async def wait():
        await asyncio.gather(*futures)

    asyncio.run_coroutine_threadsafe(wait(), loop).result(10)


def hold_write_turn(server):
    """A write that holds the write turn until the returned event is set: the Collaboration's
    real transaction, kept open the way a stuck sweep keeps it. Returns ``(event, thread)``."""
    held = threading.Event()

    def run():
        with server.collaboration._transaction(write=True):
            held.wait(60)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while server.collaboration.write_turn() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.collaboration.write_turn() is not None, "the write never got the turn"
    return held, thread


def release(held, thread):
    held.set()
    thread.join(10)


def file_state(path: Path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def counter(monkeypatch, obj, name):
    """Count the calls of a public method while it keeps working."""
    calls = []
    real = getattr(obj, name)

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(obj, name, counting)
    return calls


class FullDatabase:
    """The Server's database is full: its own connections fail every write that needs new
    space with SQLite's error, while reads and the small changes the test allows still work."""

    def __init__(self, collaboration, allowed_small=()):
        self.collaboration = collaboration
        self.allowed = tuple(allowed_small)
        self.real_connect = collaboration._connect

    def install(self, monkeypatch):
        monkeypatch.setattr(self.collaboration, "_connect", self._connect)

    def _connect(self):
        return _FullConnection(self.real_connect(), self.allowed)


class _FullConnection:
    def __init__(self, inner, allowed):
        self._inner = inner
        self._allowed = allowed

    def execute(self, sql, *args, **kwargs):
        text = " ".join(str(sql).split()).upper()
        needs_space = text.startswith(("INSERT", "CREATE", "UPDATE", "DELETE", "REPLACE", "ALTER"))
        if needs_space and not any(str(allow).upper() in text for allow in self._allowed):
            raise sqlite3.OperationalError(FULL)
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def write_needing_space(collaboration):
    """One of this Server's writes, needing new space."""
    with collaboration._transaction(write=True) as connection:
        connection.execute("CREATE TABLE health_probe_big (blob)")
        connection.executemany("INSERT INTO health_probe_big VALUES (?)", [(b"x" * 4096,)] * 200)


def small_write(collaboration):
    """A small change that needs no new space."""
    with collaboration._transaction(write=True) as connection:
        connection.execute("INSERT INTO health_probe_small (n) VALUES (1)")


# --- the table of simple use cases ---------------------------------------------------------------------


def test_a_healthy_server_answers_ok_quickly_and_writes_nothing(server):
    before = file_state(server.database)
    started = time.monotonic()
    status, body = answer(server)
    assert (status, body) == (200, {"status": "ok"})
    assert time.monotonic() - started < 1  # well under a second
    assert file_state(server.database) == before  # no write to the database
    assert ask(server).headers["cache-control"] == "no-store"


def test_ten_callers_at_once_share_exactly_one_probe(server, monkeypatch):
    probes = counter(monkeypatch, server.collaboration, "probe_storage")
    results = []
    start = threading.Barrier(10)

    def one():
        start.wait(5)
        results.append(answer(server))

    threads = [threading.Thread(target=one) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert results == [(200, {"status": "ok"})] * 10
    assert sum(probes) == 1


def test_a_caller_without_a_credential_gets_the_same_answer(server):
    plain = answer(server)
    assert plain == (200, {"status": "ok"})  # a Server without the route fails here, not below
    assert answer(server, headers={"Authorization": "Bearer not-a-token"}) == plain
    assert plain[0] != 401


def test_another_process_holding_the_write_lock_shows_slow_then_stuck_then_ok(server):
    other = sqlite3.connect(server.database, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        assert answer(server) == (200, {"status": "slow"})  # at once
        server.clock.advance(STUCK_AFTER)
        assert answer(server) == (503, {"status": "stuck"})  # the first probe under the lock is 30 s old
    finally:
        other.execute("ROLLBACK")
        other.close()
    server.clock.advance(PROBE_REUSE)
    assert answer(server) == (200, {"status": "ok"})  # within 10 seconds after the release


def test_one_write_holding_the_turn_for_forty_seconds_shows_slow_then_stuck_then_ok(server):
    held, thread = hold_write_turn(server)
    try:
        for _ in range(3):  # less than 30 seconds: slow, every answer within about 1 second
            started = time.monotonic()
            assert answer(server) == (200, {"status": "slow"})
            assert time.monotonic() - started < 1
            server.clock.advance(10)
        started = time.monotonic()
        assert answer(server) == (503, {"status": "stuck"})  # the turn has run for 30 seconds
        assert time.monotonic() - started < 1
    finally:
        release(held, thread)
    server.clock.advance(PROBE_REUSE)
    assert answer(server) == (200, {"status": "ok"})


def test_stuck_writers_on_every_request_thread_show_slow_then_stuck_and_version_is_silent(server):
    """Forty requests that never return take every worker thread; real threads, the test's clock."""
    release_all = threading.Event()
    loop = loop_of(server)
    for _ in range(40):
        loop.run_in_executor(None, release_all.wait, 60)
    try:
        server.clock.advance(1)
        started = time.monotonic()
        assert answer(server) == (200, {"status": "slow"})  # the probe waits for a worker thread
        assert time.monotonic() - started < 2
        server.clock.advance(STUCK_AFTER)
        started = time.monotonic()
        assert answer(server) == (503, {"status": "stuck"})  # no request has finished in that time
        assert time.monotonic() - started < 2
        with pytest.raises(httpx.HTTPError):
            server.client.get("/v1/version", timeout=1)  # no worker thread left for it
    finally:
        release_all.set()
        time.sleep(0.2)  # the worker threads return to the pool


def test_a_busy_server_that_keeps_finishing_requests_is_never_stuck(server):
    """Forty requests in flight, each finishing within a few seconds, writes committing."""
    loop = loop_of(server)
    for _ in range(12):  # half a minute of the test's clock, requests finishing throughout
        in_flight = [loop.run_in_executor(None, time.sleep, 0.05) for _ in range(40)]
        _settled(loop, in_flight)
        assert answer(server) == (200, {"status": "ok"})  # never stuck while requests finish
        server.clock.advance(5)


def test_a_full_database_with_a_failed_write_shows_slow_then_ok_after_the_write_test(server, monkeypatch):
    full = FullDatabase(server.collaboration)
    full.install(monkeypatch)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        write_needing_space(server.collaboration)  # one of this Server's writes has failed
    assert answer(server) == (200, {"status": "slow"})  # at once
    tests = counter(monkeypatch, server.collaboration, "retry_storage")
    server.clock.advance(WRITE_TEST_EVERY)
    answer(server)
    assert sum(tests) >= 1  # the write test runs every 5 seconds while the error stands
    monkeypatch.setattr(server.collaboration, "_connect", full.real_connect)  # space is back
    server.clock.advance(WRITE_TEST_EVERY)
    answer(server)
    server.clock.advance(PROBE_REUSE)
    assert answer(server) == (200, {"status": "ok"})  # after a write test has committed


def test_a_full_database_with_no_failed_write_is_ok(server, monkeypatch):
    FullDatabase(server.collaboration).install(monkeypatch)
    assert answer(server) == (200, {"status": "ok"})  # nothing has recorded the error


def test_a_full_database_where_small_changes_still_commit_is_stuck_after_30_seconds(server, monkeypatch):
    full = FullDatabase(server.collaboration, allowed_small=("HEALTH_PROBE_SMALL",))
    full.install(monkeypatch)
    with server.collaboration._transaction(write=True) as connection:
        connection.execute("CREATE TABLE health_probe_small (n)")  # before the limit
    with pytest.raises(sqlite3.OperationalError, match="full"):
        write_needing_space(server.collaboration)
    for _ in range(3):
        small_write(server.collaboration)  # still commits
        server.clock.advance(10)
        answer(server)
    assert answer(server) == (503, {"status": "stuck"})  # the storage error is not over


def test_a_stopping_server_answers_unavailable_and_a_waiting_probe_does_not_hold_the_stop(server, monkeypatch):
    monkeypatch.setattr(server.gateway, "_stopping", True)  # the Gateway's own stopping flag
    held, thread = hold_write_turn(server)  # a probe would wait for the turn
    try:
        started = time.monotonic()
        status, body = answer(server)
        assert status == 503 and "unavailable" in str(body)
        assert time.monotonic() - started < 2  # the stop does not wait for the probe
    finally:
        release(held, thread)


def test_an_unknown_path_answers_404(server):
    assert server.client.get("/v1/healthz").status_code == 404


def test_the_reason_is_only_in_the_log_and_not_often(server, caplog):
    held, thread = hold_write_turn(server)
    try:
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            answer(server)
            server.clock.advance(STUCK_AFTER)
            answer(server)
    finally:
        release(held, thread)
    lines = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert lines, "the reason goes to the Server's log"
    assert any("slow" in line.lower() for line in lines)
    assert any("stuck" in line.lower() for line in lines)
    for line in lines:  # no names of operations, rooms, members or paths
        assert not any(word in line for word in ("health.sqlite3", str(server.database), "_transaction", "room", "member"))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(20):  # a minute of the test's clock, asked every 3 seconds
            answer(server)
            server.clock.advance(3)
    repeated = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert len(repeated) <= 1, repeated  # the same line at most once a minute


def test_a_server_stuck_for_an_hour_stays_stuck_and_nothing_restarts(server):
    held, thread = hold_write_turn(server)
    try:
        server.clock.advance(STUCK_AFTER)
        for _ in range(120):  # an hour of the test's clock, asked every 30 seconds
            assert answer(server) == (503, {"status": "stuck"})
            server.clock.advance(30)
    finally:
        release(held, thread)
    assert server.client.get("/v1/version").status_code == 200  # the same process still answers


# --- the rules around the table -------------------------------------------------------------------------


def test_the_answer_ignores_a_query_and_a_body_and_refuses_other_methods(server):
    plain = answer(server)
    assert answer(server, params={"x": "1"}) == plain
    assert ask(server, content=b"{}").json() == plain[1]
    for method in ("post", "put", "delete", "patch"):
        assert getattr(server.client, method)(HEALTH).status_code == 405


def test_a_finished_probe_is_reused_for_five_seconds(server, monkeypatch):
    probes = counter(monkeypatch, server.collaboration, "probe_storage")
    ask(server)
    ask(server)
    assert sum(probes) == 1
    server.clock.advance(PROBE_REUSE)
    ask(server)
    assert sum(probes) == 2


def test_faults_of_callers_are_not_storage_errors(server):
    """401, 403, 404 and the like are no fault of the Server and never make it slow."""
    for path in ("/v1/rooms/00000000-0000-4000-8000-000000000000/board", "/v1/no-such-route"):
        assert server.client.get(path).status_code in (401, 403, 404)
    assert answer(server) == (200, {"status": "ok"})


def test_a_real_frozen_server_is_stuck_in_real_time():
    """The one test with real time: a child Server frozen whole is called stuck after 30 real
    seconds, and every answer that does come arrives within 2 seconds."""
    if sys.platform == "win32":
        pytest.skip("the child-process freeze uses POSIX signals")
    workspace = Workspace()
    try:
        server = Server(workspace, {}, db=workspace.path("frozen.db")).start()
        with httpx.Client(base_url=server.url(), timeout=2) as client:
            started = time.monotonic()
            assert client.get(HEALTH).json() == {"status": "ok"}
            server.proc.child.send_signal(signal.SIGSTOP)  # the whole Server freezes, turn and all
            try:
                seen_stuck = False
                while time.monotonic() - started < STUCK_AFTER + 10:
                    try:
                        response = client.get(HEALTH)
                    except httpx.HTTPError:
                        break  # a frozen Server answers nobody; that is the watcher's problem
                    seen_stuck |= response.status_code == 503
                    if seen_stuck:
                        break
                    time.sleep(1)
                # Either the frozen Server was called stuck within the limit, or it stopped
                # answering altogether, which the contract leaves to the watcher.
                assert seen_stuck or time.monotonic() - started >= STUCK_AFTER
            finally:
                server.proc.child.send_signal(signal.SIGCONT)
        server.stop()
    finally:
        workspace.close()
