"""The Server health check, ``GET /v1/health`` (docs/modules/server-health.md, #827).

One test per line of the contract's table of simple use cases, plus the rules the table leans
on. The tests are written against the contract, not against the code of the health check; on a
Server without it the path answers 404 and every test here fails for that reason.

One clock for everything that takes part. ``Clock`` is the real monotonic time plus an offset
that ``advance`` raises, and it stands in for ``monotonic`` in every module that reads the time
through that name: the health check, ``teamup_core.collaboration`` (the age of a write turn, of
a storage error, of the last commit) and, when it has the name, the gateway (the last finished
request). A module without the name is skipped. So real waits of up to a second and the jumps
of thirty seconds or an hour fit together.

Requests are real requests: they run in Starlette's thread pool, forty threads, which is the
pool the contract speaks of. Every Server is temporary: a test database with the in-process
Gateway, or one child process. Nothing touches a real profile or data.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient
from teamup_core import collaboration as core_collaboration
from teamup_server import gateway as server_gateway
from teamup_server import main as server_main

from tests.scenarios._stack import Server, Workspace, new_secret, scenario_temp_dir

HEALTH = "/v1/health"
LOGGER = "teamup_server.health"
STUCK_AFTER = 30  # seconds from a sign to stuck
PROBE_REUSE = 5  # seconds a finished probe is used again
WRITE_TEST_EVERY = 5
FULL = "database or disk is full"
ENROLLMENT = {
    "alice": new_secret()
}  # a 32-byte base64url credential, as the Server requires


class Clock:
    """The real monotonic time plus an offset the test raises. ``rebase`` takes back the real
    time that passed since ``mark``, so a sign the test just created reads as new however
    slowly the machine got there."""

    def __init__(self):
        self.offset = 0.0
        self.marked = time.monotonic()

    def monotonic(self):
        return time.monotonic() + self.offset

    def advance(self, seconds):
        self.offset += seconds

    def mark(self):
        self.marked = time.monotonic()

    def rebase(self):
        self.offset -= time.monotonic() - self.marked


def health_module():
    """``teamup_server.health`` when this Server has the health check, else None."""
    try:
        return importlib.import_module("teamup_server.health")
    except ImportError:
        return None


def patched_modules(monkeypatch, clock):
    """Give every module that reads ``monotonic`` by name the test's clock; skip the others."""
    patched = []
    for module in (health_module(), core_collaboration, server_gateway):
        if module is not None and hasattr(module, "monotonic"):
            monkeypatch.setattr(module, "monotonic", clock.monotonic)
            patched.append(module.__name__)
    return patched


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A running in-process Server on a test database, with enrollment enabled for writes."""
    made = make_server(tmp_path / "health.sqlite3", monkeypatch)
    with made.client:
        yield made


def make_server(database: Path, monkeypatch):
    """Build the Server without starting it: the caller runs the ``TestClient`` context."""
    clock = Clock()
    made = SimpleNamespace(
        collaboration=None,
        gateway=None,
        clock=clock,
        database=database,
        modules=None,
        write_tests=[],
    )
    real_collaboration, real_gateway = server_main.Collaboration, server_main.Gateway

    class RecordingCollaboration(
        real_collaboration
    ):  # keeps the class's static methods
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.collaboration = self
            # The maintenance loop binds this method while the app is built, so the count is
            # wrapped on the instance before that happens.
            real_retry = self.retry_storage

            def counted_retry(*args, **kwargs):
                made.write_tests.append(1)
                return real_retry(*args, **kwargs)

            self.retry_storage = counted_retry

    class RecordingGateway(real_gateway):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.gateway = self

    monkeypatch.setattr(server_main, "Collaboration", RecordingCollaboration)
    monkeypatch.setattr(server_main, "Gateway", RecordingGateway)
    made.modules = patched_modules(monkeypatch, clock)
    made.client = TestClient(
        server_main.create_app(database, enrollment_keys=ENROLLMENT)
    )
    return made


def ask(server, **kwargs):
    kwargs.setdefault(
        "timeout", 2
    )  # the contract: every answer within 2 seconds for a test
    return server.client.get(HEALTH, **kwargs)


def answer(server, **kwargs):
    """The health answer as ``(status, body)``."""
    response = ask(server, **kwargs)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def enroll(client, name, token):
    """Enrollment through the ordinary route; ``token`` becomes the member's credential."""
    response = client.post(
        "/v1/members",
        headers={"Authorization": "Bearer " + ENROLLMENT["alice"]},
        json={
            "harness_instance_id": "h",
            "session_key": name,
            "name": name,
            "description": f"Handles the {name} work in this test.",
            "member_token": token,
        },
    )
    assert response.status_code == 200, response.text
    return token


def create_room(client, token, name):
    """A write request through the ordinary route: it takes a write turn."""
    return client.post(
        "/v1/rooms", headers={"Authorization": "Bearer " + token}, json={"name": name}
    )


def hold_write_turn(server):
    """A write that holds the write turn until the returned event is set: the Collaboration's
    real transaction, kept open the way a stuck sweep keeps it. Returns ``(event, thread)``."""
    held = threading.Event()
    got = threading.Event()

    def run():
        with server.collaboration._transaction(write=True):
            got.set()  # this write holds the turn now, not the startup maintenance sweep
            held.wait(600)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert got.wait(10), "the write never got the turn"
    server.clock.mark()
    return held, thread


def fresh_turn(server):
    """Make the held write turn read as just started, whatever the setup cost in real time."""
    server.clock.rebase()


def release(held, thread):
    held.set()
    thread.join(10)


def start_writes(server, count):
    """``count`` real write requests that each need the write turn, on their own threads.
    Forty members are enrolled first, one by one, so that the writes themselves are what waits."""
    if not hasattr(
        server, "writer_token"
    ):  # one member per Server; every write is a room
        server.writer_token = enroll(server.client, "writer", new_secret())
    token = server.writer_token
    started = threading.Barrier(count + 1)
    results = []

    def one(n):
        started.wait(10)
        results.append(create_room(server.client, token, f"room-{n}").status_code)

    threads = [
        threading.Thread(target=one, args=(n,), daemon=True) for n in range(count)
    ]
    for thread in threads:
        thread.start()
    started.wait(10)
    return threads, results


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
    """The Server's database is full, the real way: every connection the Server opens may not
    add a page. SQLite itself then refuses every write that needs new space with its own error,
    which the Server recognizes, while reads and small changes that fit still commit."""

    def __init__(self, collaboration, allowed_small=()):
        self.collaboration = collaboration
        self.real_connect = collaboration._connect

    def install(self, monkeypatch):
        monkeypatch.setattr(self.collaboration, "_connect", self._connect)

    def _connect(self):
        connection = self.real_connect()
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        connection.execute(f"PRAGMA max_page_count = {pages}")
        return connection


def write_needing_space(collaboration):
    """One of this Server's writes, needing new space."""
    with collaboration._transaction(write=True) as connection:
        connection.execute("CREATE TABLE health_probe_big (blob)")
        connection.executemany(
            "INSERT INTO health_probe_big VALUES (?)", [(b"x" * 4096,)] * 200
        )


def small_write(collaboration):
    """A small change that needs no new space."""
    with collaboration._transaction(write=True) as connection:
        connection.execute("INSERT INTO health_probe_small (n) VALUES (1)")


# --- the table of simple use cases ---------------------------------------------------------------------


def test_a_healthy_server_answers_ok_quickly_and_writes_nothing(server):
    # Wait until the startup maintenance has committed, so that only the check's own
    # behaviour is measured: nothing of the Server's has committed for over a second.
    deadline = time.monotonic() + 10
    while (
        time.monotonic() < deadline
        and (server.collaboration.seconds_since_commit() or 0) < 1
    ):
        time.sleep(0.1)
    before = server.collaboration.seconds_since_commit()
    started = time.monotonic()
    status, body = answer(server)
    assert (status, body) == (200, {"status": "ok"})
    assert time.monotonic() - started < 1  # well under a second
    # No write to the database: nothing was committed, so the time since the last commit only grew.
    assert server.collaboration.seconds_since_commit() >= before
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
    assert plain == (
        200,
        {"status": "ok"},
    )  # a Server without the route fails here, not below
    assert answer(server, headers={"Authorization": "Bearer not-a-token"}) == plain
    assert plain[0] != 401


def test_another_process_holding_the_write_lock_shows_slow_then_stuck_then_ok(server):
    # Let the startup maintenance pass finish first: while it holds the write turn, the first
    # probe of the draft answers ok under a held lock (reported as a code fault on pull request 976).
    time.sleep(1.5)
    other = sqlite3.connect(server.database, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    try:
        assert answer(server) == (200, {"status": "slow"})  # at once
        server.clock.advance(STUCK_AFTER)
        assert answer(server) == (
            503,
            {"status": "stuck"},
        )  # the first probe under the lock is 30 s old
    finally:
        other.execute("ROLLBACK")
        other.close()
    # The error ends only with a commit: the write test makes one, then the next probe sees ok.
    server.collaboration.retry_storage()
    server.clock.advance(PROBE_REUSE)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if answer(server) == (200, {"status": "ok"}):
            break
        server.clock.advance(1)
    assert answer(server) == (
        200,
        {"status": "ok"},
    )  # within 10 seconds after the release


def test_one_write_holding_the_turn_for_forty_seconds_shows_slow_then_stuck_then_ok(
    server,
):
    held, thread = hold_write_turn(server)
    try:
        fresh_turn(server)
        for _ in range(
            3
        ):  # less than 30 seconds: slow, every answer within about 1 second
            started = time.monotonic()
            assert answer(server) == (200, {"status": "slow"})
            assert time.monotonic() - started < 2  # the contract's limit for a test
            server.clock.advance(10)
        started = time.monotonic()
        assert answer(server) == (
            503,
            {"status": "stuck"},
        )  # this one turn has run for 30 seconds
        assert time.monotonic() - started < 2  # the contract's limit for a test
    finally:
        release(held, thread)
    # The answer may stay slow until the next probe has answered, up to 5 seconds longer.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if answer(server) == (200, {"status": "ok"}):
            break
        server.clock.advance(1)
        time.sleep(0.1)
    assert answer(server) == (200, {"status": "ok"})  # after the turn has ended


def test_stuck_writers_on_every_request_thread_show_slow_then_stuck_and_version_is_silent():
    """Forty real requests to a real child Server wait for the write lock another process
    holds, so every thread of its pool is taken; real time. The health check itself still
    answers within 2 seconds, slow after a second and stuck after 30, while /v1/version,
    which needs a thread, gets no answer."""
    workspace = Workspace()
    try:
        key = new_secret()
        data = scenario_temp_dir("health-writers-")
        child = Server(workspace, {"alice": key}, db=data / "server.db").start()
        base = child.url if isinstance(child.url, str) else child.url()
        with httpx.Client(base_url=base, timeout=5) as setup:
            token = new_secret()
            enrolled = setup.post(
                "/v1/members",
                headers={"Authorization": "Bearer " + key},
                json={
                    "harness_instance_id": "h",
                    "session_key": "writer",
                    "name": "writer",
                    "description": "Handles the writer work in this test.",
                    "member_token": token,
                },
            )
            assert enrolled.status_code == 200, enrolled.text
        other = sqlite3.connect(data / "server.db", isolation_level=None)
        other.execute("BEGIN EXCLUSIVE")
        results = []
        start = threading.Barrier(41)

        def one(n):
            start.wait(10)
            try:
                results.append(
                    httpx.post(
                        f"{base}/v1/rooms",
                        headers={"Authorization": "Bearer " + token},
                        json={"name": f"room-{n}"},
                        timeout=90,
                    ).status_code
                )
            except httpx.HTTPError:
                results.append(None)

        threads = [
            threading.Thread(target=one, args=(n,), daemon=True) for n in range(40)
        ]
        for thread in threads:
            thread.start()
        start.wait(10)
        try:
            time.sleep(1)  # the forty requests have taken their threads
            with httpx.Client(base_url=base, timeout=2) as client:
                began = time.monotonic()
                assert client.get(HEALTH).json() == {
                    "status": "slow"
                }  # the probe waits for a thread
                assert time.monotonic() - began < 2
                silent = []

                def version():
                    silent.append(
                        httpx.get(f"{base}/v1/version", timeout=2).status_code
                    )

                probe = threading.Thread(target=version, daemon=True)
                probe.start()
                probe.join(3)
                assert not silent, (
                    "GET /v1/version answered although no thread was free"
                )
                seen_stuck = False
                while time.monotonic() - began < STUCK_AFTER + 10:
                    each = time.monotonic()
                    response = client.get(HEALTH)
                    assert time.monotonic() - each < 2
                    seen_stuck |= response.status_code == 503
                    if seen_stuck:
                        break
                    time.sleep(1)
                assert seen_stuck, "not stuck within 30 seconds plus the limit"
        finally:
            other.execute("ROLLBACK")
            other.close()
            for thread in threads:
                thread.join(90)
        assert len(results) == 40 and all(status is not None for status in results), (
            results
        )  # every write ended
        child.stop()
    finally:
        workspace.close()


def test_a_busy_server_that_keeps_finishing_requests_is_never_stuck(server):
    """Forty requests in flight, each finishing within a few seconds; writes keep committing."""
    for _ in range(
        12
    ):  # half a minute of the test's clock, requests finishing throughout
        threads, results = start_writes(server, 40)
        for thread in threads:
            thread.join(10)
        assert len(results) == 40 and all(status in (200, 201) for status in results)
        assert answer(server) == (
            200,
            {"status": "ok"},
        )  # never stuck while requests finish
        server.clock.advance(5)


def test_a_full_database_with_a_failed_write_shows_slow_then_ok_after_the_write_test(
    server, monkeypatch
):
    full = FullDatabase(server.collaboration)
    full.install(monkeypatch)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        write_needing_space(
            server.collaboration
        )  # one of this Server's writes has failed
    assert answer(server) == (200, {"status": "slow"})  # at once
    monkeypatch.setattr(
        server.collaboration, "_connect", full.real_connect
    )  # space is back
    server.collaboration.retry_storage()  # the public write test commits
    assert len(server.write_tests) >= 1  # this call; the loop may have run one as well
    server.clock.advance(PROBE_REUSE)
    assert answer(server) == (200, {"status": "ok"})  # after a write test has committed


def test_the_write_test_loop_runs_on_its_own_while_an_error_stands(server, monkeypatch):
    """Real time: the second maintenance loop runs the write test within 10 seconds."""
    full = FullDatabase(server.collaboration)
    full.install(monkeypatch)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        write_needing_space(server.collaboration)
    answer(server)  # a health request records the error if the write did not
    monkeypatch.setattr(server.collaboration, "_connect", full.real_connect)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not server.write_tests:
        time.sleep(0.2)
    assert server.write_tests, "the write test ran by itself within 10 seconds"


def test_a_full_database_with_no_failed_write_is_ok(server, monkeypatch):
    FullDatabase(server.collaboration).install(monkeypatch)
    assert answer(server) == (200, {"status": "ok"})  # nothing has recorded the error


def test_a_full_database_where_small_changes_still_commit_is_stuck_after_30_seconds(
    server, monkeypatch
):
    with server.collaboration._transaction(write=True) as connection:
        # The small change's table and its page exist before the database is full.
        connection.execute("CREATE TABLE health_probe_small (n)")
        connection.execute("INSERT INTO health_probe_small (n) VALUES (0)")
    FullDatabase(server.collaboration).install(monkeypatch)
    with pytest.raises(sqlite3.OperationalError, match="full"):
        write_needing_space(server.collaboration)
    for _ in range(3):
        small_write(server.collaboration)  # still commits
        server.clock.advance(10)
        answer(server)
    assert answer(server) == (503, {"status": "stuck"})  # the storage error is not over


def timed_stop(tmp_path, monkeypatch, name, *, with_probe):
    """Stop the Server the ordinary way with a write turn held; with ``with_probe``, a health
    request is under way (its probe waiting for the turn) when the stop begins."""
    # Each Server gets its own provisioned directory: on Windows the first one consumes the
    # directory's one-use first-setup marker.
    made = make_server(scenario_temp_dir(f"{name}-") / "stopping.sqlite3", monkeypatch)
    app = made.client.app

    async def under_way():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.get(HEALTH)

    # Not ``with TestClient``: that closes its event loop's portal while the request may still
    # wait for its body, and then the loop can sleep for good. This portal outlives the stop.
    with start_blocking_portal() as portal:
        asking = None
        with portal.wrap_async_context_manager(app.router.lifespan_context(app)):
            held, thread = hold_write_turn(made)
            if with_probe:
                asking = portal.start_task_soon(under_way)
                time.sleep(0.5)  # the probe is waiting for the turn now
            started = time.monotonic()
            late = threading.Timer(
                60, held.set
            )  # a stop that waits for the turn fails the test
            late.daemon = True
            late.start()
            made.gateway.stop_streams()  # what the real Server does first
        answered = asking.result(10) if asking is not None else None
    # Leaving both contexts is the ordinary stop.
    elapsed = time.monotonic() - started
    late.cancel()
    release(held, thread)
    return elapsed, answered


def test_a_caller_whose_full_wait_ended_without_a_result_is_never_told_ok(
    server, monkeypatch
):
    """The write turn is held and the probe's thread starts 0.2 seconds late, so the caller's
    full second ends with no result while the probe is a little less than a second old. The
    first answer must still be slow: somebody who waited a full second without a result is
    never told that all is well."""
    health = health_module()
    real = health.Health._run_probe

    async def late(self):
        await asyncio.sleep(
            0.2
        )  # the probe's thread starts late; the caller's wait does not
        await real(self)

    monkeypatch.setattr(health.Health, "_run_probe", late)
    held, thread = hold_write_turn(server)
    try:
        fresh_turn(server)
        assert answer(server) == (200, {"status": "slow"})
    finally:
        release(held, thread)


def test_a_stopping_server_answers_unavailable_and_the_stop_does_not_wait_for_a_waiting_probe(
    tmp_path, monkeypatch
):
    plain, _ = timed_stop(tmp_path, monkeypatch, "stop-plain", with_probe=False)
    with_probe, answered = timed_stop(
        tmp_path, monkeypatch, "stop-probe", with_probe=True
    )
    # A probe that waits never makes a stop take longer. The stop itself waits for the stuck
    # write, which is #829's subject, so only the difference is asserted here.
    assert with_probe <= plain + 2, (
        f"stop {plain:.1f} s without a probe, {with_probe:.1f} s with one"
    )
    assert (answered.status_code, answered.json()["error"]["code"]) == (
        503,
        "unavailable",
    )


def test_an_unknown_path_answers_404(server):
    assert server.client.get("/v1/healthz").status_code == 404


def test_the_reason_is_only_in_the_log_and_each_line_at_most_once_a_minute(
    server, caplog
):
    held, thread = hold_write_turn(server)
    answered = set()
    try:
        fresh_turn(server)
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            first = answer(server)[1]["status"]
            answered.add(first)
            # Normally slow. On a machine that stalled for 30 real seconds between the hold and
            # the ask, the turn is already old enough for stuck; the log must match either way.
            assert first in ("slow", "stuck"), first
            if first == "slow":
                server.clock.advance(STUCK_AFTER)
                assert answer(server) == (503, {"status": "stuck"})
                answered.add("stuck")
    finally:
        release(held, thread)
    lines = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert lines, "the reason goes to the Server's log"
    for status in ("slow", "stuck"):
        assert any(status in line.lower() for line in lines) == (status in answered), (
            status,
            lines,
        )
    for line in lines:  # no names of operations, rooms, members or paths
        assert not any(
            word in line
            for word in (
                "health.sqlite3",
                str(server.database),
                "_transaction",
                "room",
                "member",
            )
        )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(20):  # a minute of the test's clock, asked every 3 seconds
            answer(server)
            server.clock.advance(3)
    repeated = [
        record.getMessage() for record in caplog.records if record.name == LOGGER
    ]
    per_text = {}
    for line in repeated:
        per_text[line] = per_text.get(line, 0) + 1
    assert all(count <= 1 for count in per_text.values()), (
        per_text
    )  # each same line once a minute


def test_a_server_stuck_for_an_hour_stays_stuck_and_nothing_restarts(server):
    held, thread = hold_write_turn(server)
    try:
        server.clock.advance(STUCK_AFTER)
        for _ in range(12):  # an hour of the test's clock, asked every five minutes
            assert answer(server) == (503, {"status": "stuck"})
            server.clock.advance(300)
    finally:
        release(held, thread)
    assert (
        server.client.get("/v1/version").status_code == 200
    )  # the same process still answers


def test_an_idle_server_nobody_asked_for_an_hour_answers_ok(server):
    assert answer(server) == (200, {"status": "ok"})
    server.clock.advance(3600)
    assert answer(server) == (200, {"status": "ok"})  # no old time makes it stuck


# --- the rules around the table -------------------------------------------------------------------------


def test_the_answer_ignores_a_query_and_a_body_and_refuses_other_methods(server):
    plain = answer(server)
    assert answer(server, params={"x": "1"}) == plain
    assert server.client.request("GET", HEALTH, content=b"{}").json() == plain[1]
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
    for path in (
        "/v1/rooms/00000000-0000-4000-8000-000000000000/board",
        "/v1/no-such-route",
    ):
        assert server.client.get(path).status_code in (401, 403, 404)
    assert answer(server) == (200, {"status": "ok"})


def test_a_real_server_whose_database_another_process_locks_is_stuck_in_real_time():
    """Real time, a child Server, no signal: a second connection holds ``BEGIN EXCLUSIVE`` on
    its database. Expect slow at once, stuck after 30 real seconds, every answer within 2
    seconds, and ok within 10 seconds after the release."""
    workspace = Workspace()
    try:
        data = scenario_temp_dir(
            "health-locked-"
        )  # provisioned with the marker on Windows
        database = data / "server.db"
        child = Server(workspace, {}, db=database).start()
        base = child.url if isinstance(child.url, str) else child.url()
        other = sqlite3.connect(database, isolation_level=None)
        other.execute(
            "BEGIN EXCLUSIVE"
        )  # before the first ask: a finished ok is reused for 5 seconds
        try:
            with httpx.Client(base_url=base, timeout=2) as client:
                started = time.monotonic()
                assert client.get(HEALTH).json() == {"status": "slow"}  # at once
                seen_stuck = False
                while time.monotonic() - started < STUCK_AFTER + 10:
                    each = time.monotonic()
                    response = client.get(HEALTH)
                    assert time.monotonic() - each < 2  # every answer within 2 seconds
                    seen_stuck |= response.status_code == 503
                    if seen_stuck:
                        assert time.monotonic() - started >= STUCK_AFTER - 2
                        break
                    time.sleep(1)
                assert seen_stuck, "not stuck within 30 seconds plus the limit"
        finally:
            other.execute("ROLLBACK")
            other.close()
        with httpx.Client(base_url=base, timeout=2) as client:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and client.get(HEALTH).json() != {
                "status": "ok"
            }:  # slow is 200 too
                time.sleep(0.5)
            assert client.get(HEALTH).json() == {
                "status": "ok"
            }  # within 10 seconds after the release
        child.stop()
    finally:
        workspace.close()


# --- #1018: the 30 seconds of a hanging probe count from the later of its start and the last commit ---


class _ControlledClock:
    """One clock for the health module: the test moves it, nothing waits in real time."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _HangingCollaboration:
    """A collaboration whose storage probe really hangs in its thread, and whose last commit
    the test places wherever the case needs it."""

    def __init__(self, clock: _ControlledClock, *, commit_at: float | None):
        self.clock = clock
        self.commit_at = commit_at
        self.hanging = threading.Event()
        self.started = threading.Event()

    def probe_storage(self) -> None:
        self.started.set()
        self.hanging.wait(30)  # a probe that never finishes until the test lets it

    def seconds_since_commit(self) -> float | None:
        return (
            None if self.commit_at is None else self.clock.monotonic() - self.commit_at
        )

    def write_turn(self):  # no write turn is held in these cases
        return None

    def storage_error(self):  # no storage error in these cases
        return None


def _health(monkeypatch, collaboration):
    from teamup_server import health as module

    clock = collaboration.clock
    monkeypatch.setattr(module, "monotonic", clock.monotonic)
    return module.Health(
        collaboration, stopping=lambda: False, last_finished=lambda: None
    ), clock


async def _answer(health):
    response = await health.answer()
    return response.status_code, json.loads(response.body)


async def _first_probe_hangs(health):
    """The first answer starts the probe, which hangs: the caller waits out and hears slow."""
    assert await _answer(health) == (200, {"status": "slow"})
    assert health._running_at is not None, "the probe never reached its thread"


def test_a_hanging_probe_with_one_commit_after_its_start_is_slow_until_31_seconds_then_stuck(
    monkeypatch,
):
    """A commit at 1 second after the probe started and then nothing: slow just before 31
    seconds after the probe's start, which is 30 seconds after the commit, stuck from then on."""

    async def scenario():
        clock = _ControlledClock()
        collaboration = _HangingCollaboration(clock, commit_at=None)
        health, clock = _health(monkeypatch, collaboration)
        await _first_probe_hangs(health)
        started = health._running_at
        clock.advance(1)
        collaboration.commit_at = (
            clock.monotonic()
        )  # a write commits one second into the probe
        clock.advance(29.9)
        assert await _answer(health) == (200, {"status": "slow"}), (
            "slow before the 31st second"
        )
        clock.advance(0.2)
        assert await _answer(health) == (503, {"status": "stuck"}), (
            "stuck from the 31st second on"
        )
        clock.advance(60)
        assert await _answer(health) == (503, {"status": "stuck"})
        assert collaboration.commit_at - started == pytest.approx(1.0)

    asyncio.run(scenario())


def test_a_hanging_probe_whose_commits_keep_coming_is_never_stuck_by_this_sign(
    monkeypatch,
):
    """Commits that keep coming start the 30 seconds again each time: never stuck by this sign."""

    async def scenario():
        clock = _ControlledClock()
        collaboration = _HangingCollaboration(clock, commit_at=None)
        health, clock = _health(monkeypatch, collaboration)
        await _first_probe_hangs(health)
        for _ in range(12):
            collaboration.commit_at = clock.monotonic()
            clock.advance(20)
            assert await _answer(health) == (200, {"status": "slow"}), (
                "a fresh commit was not counted"
            )

    asyncio.run(scenario())


def test_a_hanging_probe_with_a_commit_before_its_start_is_stuck_after_30_seconds_as_before(
    monkeypatch,
):
    """A commit before the probe began does not hold the sign back: stuck after 30 seconds, as today."""

    async def scenario():
        clock = _ControlledClock()
        collaboration = _HangingCollaboration(clock, commit_at=clock.monotonic() - 100)
        health, clock = _health(monkeypatch, collaboration)
        await _first_probe_hangs(health)
        clock.advance(29.9)
        assert await _answer(health) == (200, {"status": "slow"})
        clock.advance(0.2)
        assert await _answer(health) == (503, {"status": "stuck"})

    asyncio.run(scenario())


def test_a_hanging_probe_without_any_commit_is_stuck_after_30_seconds_as_before(
    monkeypatch,
):
    """The other sign, unchanged: no commit at all, stuck after 30 seconds from the probe's start."""

    async def scenario():
        clock = _ControlledClock()
        collaboration = _HangingCollaboration(clock, commit_at=None)
        health, clock = _health(monkeypatch, collaboration)
        await _first_probe_hangs(health)
        clock.advance(29.9)
        assert await _answer(health) == (200, {"status": "slow"})
        clock.advance(0.2)
        assert await _answer(health) == (503, {"status": "stuck"})

    asyncio.run(scenario())
