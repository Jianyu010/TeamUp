"""GET /v1/health tells a working Server from a slow and a stuck one (#827)."""

import asyncio
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
import teamup_server.health as health_module
import teamup_server.main as main_module
from fastapi.testclient import TestClient
from teamup_core import collaboration as core_module
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.gateway import Gateway
from teamup_server.health import Health
from teamup_server.presence import Presence

WAIT = 20


class World:
    """A health check whose clock, probe and write turns the test controls."""

    def __init__(self, monkeypatch):
        self.now, self.turn, self.since = 1000.0, None, 0.0
        self.storage_error, self.blocked = None, 0.0
        self.probes, self.error, self.takes = 0, None, 0.0
        self.free = threading.Event()  # Set: the probe can go on.
        self.free.set()
        monkeypatch.setattr(health_module, "monotonic", lambda: self.now)
        monkeypatch.setattr(health_module, "SLOW_SECONDS", 1.0)
        self.health = Health(
            self.probe, lambda: self.turn, lambda: self.since,
            lambda: self.storage_error, lambda: self.blocked,
        )

    def probe(self):
        self.probes += 1
        assert self.free.wait(WAIT)
        self.now += self.takes
        if self.error:
            raise self.error

    def judge(self):
        return self.health._judge()[0]

    async def later(self, seconds):
        """Ask again, without waiting a second for a probe that is known to be stuck."""
        self.now += seconds
        while self.health._running is not None and not self.probes:
            await asyncio.sleep(0.001)
        return self.judge()


@pytest.fixture
def world(monkeypatch):
    world = World(monkeypatch)
    yield world
    world.free.set()


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario, WAIT))


def test_a_quick_probe_is_ok_and_is_shared_for_five_seconds(world):
    async def scenario():
        assert await asyncio.gather(*(world.health.status() for _ in range(20))) == ["ok"] * 20
        world.now += 4.9
        assert await world.health.status() == "ok"
        assert world.probes == 1
        world.now += 0.1
        assert await world.health.status() == "ok"
        assert world.probes == 2

    run(scenario())


def test_a_probe_that_took_a_second_is_slow_until_the_next_one(world):
    async def scenario():
        world.takes = 1.0
        assert await world.health.status() == "slow"
        world.takes = 0.0
        assert await world.health.status() == "slow"
        world.now += 5
        assert await world.health.status() == "ok"

    run(scenario())


def test_one_write_turn_of_thirty_seconds_is_stuck_at_once(world):
    async def scenario():
        world.turn = ("enroll", 29.9)
        assert await world.health.status() == "ok"
        world.turn = ("enroll", 30.0)
        assert await world.health.status() == "stuck"
        world.turn = None
        assert await world.health.status() == "ok"

    run(scenario())


def test_a_waiting_probe_is_stuck_only_if_no_write_finishes(world):
    async def scenario():
        world.free.clear()
        world.since = 100.0
        assert await world.health.status() == "slow"
        assert await world.later(29.9) == "slow"
        assert await world.later(0.1) == "stuck"
        world.since = 29.9  # Another write has finished meanwhile.
        assert world.judge() == "slow"
        assert await world.later(3600) == "slow"
        assert world.probes == 1
        world.free.set()
        while world.health._running is not None:
            await asyncio.sleep(0.001)
        world.now += 5
        assert await world.health.status() == "ok"

    run(scenario())


def test_a_probe_without_a_thread_is_stuck_although_writes_finish(world, monkeypatch):
    async def scenario():
        never = asyncio.Event()

        async def no_thread(call):
            await never.wait()

        monkeypatch.setattr(health_module, "run_in_threadpool", no_thread)
        assert await world.health.status() == "slow"
        world.now += 29.9
        assert world.judge() == "slow"
        world.now += 0.1
        assert world.judge() == "stuck"

    run(scenario())


@pytest.mark.parametrize("thread", [False, True])
def test_an_old_failure_does_not_age_a_probe_that_only_begins_to_wait(world, monkeypatch, thread):
    async def scenario():
        world.error, world.since = OSError(), None
        assert await world.health.status() == "slow"
        world.error = None
        world.free.clear()
        world.probes = 0
        world.now += 3600  # Nobody asks for an hour.
        if not thread:

            async def no_thread(call):
                await asyncio.Event().wait()

            monkeypatch.setattr(health_module, "run_in_threadpool", no_thread)
        assert await world.health.status() == "slow"
        world.now += 29.9
        assert world.judge() == "slow"
        world.now += 0.1
        assert world.judge() == "stuck"
        world.free.set()

    run(scenario())


def test_failures_that_each_take_long_are_stuck_too(world):
    """Whoever asks sees only a probe that has just begun to wait, never its failure."""
    async def scenario():
        world.error, world.since = OSError(), None
        for expected in ("slow", "slow", "stuck", "stuck"):
            world.probes = 0
            world.free.clear()
            assert await world.health.status() == expected
            world.now += 5
            world.free.set()
            while world.health._running is not None:
                await asyncio.sleep(0.001)
            world.now += 25

    run(scenario())


def test_a_commit_ends_what_was_counted_before_it(world):
    async def scenario():
        world.error, world.since = OSError(), None
        assert await world.health.status() == "slow"
        world.now += 40
        assert await world.health.status() == "stuck"
        world.now += 3600
        world.since = 35.0  # After the failures, though more than 30 seconds ago.
        world.free.clear()
        assert await world.health.status() == "slow"
        world.free.set()

    run(scenario())


def test_failing_probes_are_slow_and_then_stuck_and_recover(world, caplog):
    async def scenario():
        world.error, world.since = CollaborationError("storage_closed"), None
        assert await world.health.status() == "slow"
        assert await world.health.status() == "slow"
        assert world.probes == 1  # A failure is shared for five seconds too.
        world.now += 30
        assert await world.health.status() == "stuck"
        world.error, world.now = None, world.now + 5
        assert await world.health.status() == "ok"

    run(scenario())
    # One line per change, although the probe failed twice.
    assert [r.getMessage() for r in caplog.records] == [
        "Health is slow: the probe failed (storage_closed)",
        "Health is stuck: the probe failed (storage_closed)",
        "Health is ok",
    ]


@pytest.mark.parametrize(
    ("error", "blocked", "status"),
    [
        (None, 0.9, "ok"), (None, 1.0, "slow"), (None, 29.9, "slow"), (None, 30.0, "stuck"),
        (("SQLITE_FULL", 0.0), 0.0, "slow"), (("SQLITE_FULL", 29.9), 0.0, "slow"),
        (("SQLITE_FULL", 30.0), 0.0, "stuck"), (("SQLITE_FULL", 1.0), 30.0, "stuck"),
    ],
)
def test_storage_errors_and_missing_room_count_although_the_probe_succeeds(
    world, error, blocked, status
):
    async def scenario():
        world.storage_error, world.blocked = error, blocked
        assert await world.health.status() == status

    run(scenario())


def test_the_log_repeats_a_line_at_most_once_a_minute(world, caplog):
    async def scenario():
        for _ in range(29):  # 58 seconds.
            for world.blocked, status in ((2.0, "slow"), (0.0, "ok")):
                assert await world.health.status() == status  # The answer is never held back.
                world.now += 1
        assert len(caplog.records) == 2
        world.blocked = 30.0
        assert await world.health.status() == "stuck"  # Something new is logged at once.
        world.blocked = 0.0
        for _ in range(5):
            assert await world.health.status() == "ok"
            world.now += 1

    run(scenario())
    assert [r.getMessage() for r in caplog.records] == [
        "Health is slow: no slot for signed-in requests",
        "Health is ok",
        "Health is stuck: no slot for signed-in requests",
        "Health is ok (29 times since the last such line)",
    ]


def test_a_caller_that_goes_away_does_not_end_the_shared_probe(world):
    async def scenario():
        world.free.clear()
        first, second = (asyncio.create_task(world.health.status()) for _ in range(2))
        while not world.probes:
            await asyncio.sleep(0.001)
        first.cancel()
        world.free.set()
        assert await second == "ok"

    run(scenario())


@pytest.fixture
def server(tmp_path):
    collaboration = Collaboration(tmp_path / "team.sqlite3", {"alice": "k" * 43})
    collaboration.hold_database_open()
    gateway = Gateway(collaboration, Presence(collaboration))
    with TestClient(gateway.app) as client:
        yield collaboration, gateway, client
    assert collaboration.close()


@contextmanager
def held_turn(core, monkeypatch, age):
    """A write turn, `age` seconds old, that ends when the test says so."""
    entered, release = threading.Event(), threading.Event()

    def secret_operation():
        with core._transaction(write=True):
            entered.set()
            assert release.wait(WAIT)

    writer = threading.Thread(target=secret_operation)
    writer.start()
    try:
        assert entered.wait(WAIT)
        name, started = core._write_turn
        core._write_turn = (name, started - age)
        yield
    finally:
        release.set()
        writer.join(WAIT)


@pytest.mark.parametrize(
    ("age", "status", "code"), [(None, "ok", 200), (10, "slow", 200), (31, "stuck", 503)]
)
def test_the_answer_is_one_word_and_needs_no_sign_in(server, monkeypatch, age, status, code):
    core, _, client = server
    if age is None:
        answer = client.get("/v1/health")
    else:
        with held_turn(core, monkeypatch, age):
            answer = client.get("/v1/health")
    assert (answer.status_code, answer.json()) == (code, {"status": status})
    assert answer.headers["cache-control"] == "no-store"
    assert set(answer.headers) == {"cache-control", "content-length", "content-type"}


def test_the_answer_comes_while_every_slot_and_queue_is_full(server, monkeypatch):
    _, gateway, client = server
    slots = gateway._slots
    # Any request that asks for a slot is refused at once.
    monkeypatch.setattr(slots, "at_once", lambda signed_in, writes: False)
    for lane in slots.lanes.values():
        monkeypatch.setattr(lane, "limits", lane.limits._replace(queue=0))
    assert client.get("/v1/members/me").status_code == 503
    for headers in ({}, {"Authorization": "Bearer unknown"}):
        answer = client.get("/v1/health", headers=headers)
        assert (answer.status_code, answer.json()) == (200, {"status": "ok"})


def test_a_stopping_server_refuses_like_everywhere_else(server):
    _, gateway, client = server
    gateway.stop()
    answer = client.get("/v1/health")
    assert answer.status_code == 503
    assert answer.json()["error"]["code"] == "unavailable"


def test_the_probe_uses_a_worker_thread_and_a_write_turn_but_changes_nothing(server, monkeypatch):
    core, _, client = server
    before, used, real = _content(core), [], core._wait_for_write_turn

    def wait():
        used.append(threading.current_thread())
        real()

    async def loop_thread():
        return threading.current_thread()

    monkeypatch.setattr(core, "_wait_for_write_turn", wait)
    wal = Path(f"{core._db_path}-wal")
    written, committed = wal.read_bytes(), core._committed_at
    assert client.get("/v1/health").json() == {"status": "ok"}
    assert len(used) == 1 and used[0] is not client.portal.call(loop_thread)
    monkeypatch.undo()
    assert wal.read_bytes() == written  # Not one byte goes to the disk.
    assert core._committed_at == committed
    assert _content(core) == before


def test_the_probe_fails_when_the_database_cannot_be_read(server, monkeypatch):
    core, _, _ = server
    real = core._transaction

    class Unreadable:
        def execute(self, *_):
            raise sqlite3.OperationalError("disk I/O error")

    @contextmanager
    def transaction(write=False):
        with real(write=write) as connection:
            yield connection if write else Unreadable()

    monkeypatch.setattr(core, "_transaction", transaction)
    with pytest.raises(sqlite3.OperationalError):
        core.probe_storage()


def _content(core):
    with core._transaction() as connection:
        return list(connection.iterdump())


def test_the_probe_waits_longer_than_other_writes_and_a_stop_ends_it(server, monkeypatch):
    core, _, _ = server
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.05)
    results = []

    def probe():
        try:
            results.append(core.probe_storage())
        except CollaborationError as error:
            results.append(error.code)

    with held_turn(core, monkeypatch, 0):
        with pytest.raises(CollaborationError):
            core.create_account("late", "a sufficiently long password")
        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(0.3)
        assert thread.is_alive()
        core.begin_stop()
        thread.join(WAIT)
        assert results == ["unavailable"]


def test_only_a_commit_is_progress_and_it_counts_from_its_end(server, monkeypatch):
    core, _, _ = server
    now = [1000.0]
    monkeypatch.setattr(core_module, "monotonic", lambda: now[0])
    core.create_account("first", "a sufficiently long password")
    now[0] += 7
    assert core.seconds_since_commit() == 7
    with pytest.raises(CollaborationError):  # A refusal is neither progress nor a fault.
        core.create_account("first", "a sufficiently long password")
    core.probe_storage()
    assert core.seconds_since_commit() == 7
    assert core.storage_error() is None
    with core._transaction(write=True):
        now[0] += 5  # A turn that takes long counts from its end.
    assert core.seconds_since_commit() == 0


@contextmanager
def locked(core):
    """Another process holds the database's write lock."""
    with closing(sqlite3.connect(core._db_path, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        yield
        other.rollback()


@contextmanager
def limited(core, monkeypatch, pages=0):
    """The database cannot grow, as if the disk were full."""
    real = core._configure

    def configure(connection):
        real(connection)
        size = connection.execute("PRAGMA page_count").fetchone()[0]
        connection.execute(f"PRAGMA max_page_count = {size + pages}")

    monkeypatch.setattr(core, "_configure", configure)
    yield
    monkeypatch.setattr(core, "_configure", real)


def test_a_locked_database_is_an_error_until_a_commit_succeeds(server, monkeypatch):
    core, _, client = server
    now = [1000.0]
    monkeypatch.setattr(core_module, "monotonic", lambda: now[0])
    real = core._configure

    def impatient(connection):
        real(connection)
        connection.execute("PRAGMA busy_timeout = 1")

    monkeypatch.setattr(core, "_configure", impatient)
    with locked(core):
        core.probe_storage()  # It notices without anybody writing.
        assert core.storage_error() == ("SQLITE_BUSY", 0)
        core._storage_errors.clear()
        for _ in range(2):  # Failed turns are no progress, and the first error counts.
            with pytest.raises(sqlite3.OperationalError):
                core.create_account("late", "a sufficiently long password")
            now[0] += 10
        assert core.storage_error() == ("SQLITE_BUSY", 20)
        assert core.retry_storage() is False
        assert core.storage_error() == ("SQLITE_BUSY", 20)
        assert client.get("/v1/health").json() == {"status": "slow"}
        now[0] += 10
        answer = client.get("/v1/health")
        assert (answer.status_code, answer.json()) == (503, {"status": "stuck"})
    core.create_account("late", "a sufficiently long password")
    assert core.storage_error() is None


def test_a_full_database_is_an_error_until_there_is_space(server, monkeypatch):
    core, _, _ = server
    before = _content(core)
    with limited(core, monkeypatch):
        with pytest.raises(sqlite3.OperationalError, match="full"), core._transaction(
            write=True
        ) as connection:
            connection.execute("CREATE TABLE big AS SELECT zeroblob(1000000) AS content")
        with core._transaction(write=True):
            pass  # It commits, but needs no new space.
        assert core.storage_error()[0] == "SQLITE_FULL"
        core.retry_storage()
        assert core.storage_error()[0] == "SQLITE_FULL"
    with limited(core, monkeypatch, pages=4):  # Too little to work with.
        core.retry_storage()
        assert core.storage_error()[0] == "SQLITE_FULL"
    core.retry_storage()
    assert core.storage_error() is None
    assert _content(core) == before


@pytest.mark.parametrize(
    ("raised", "noted"),
    [
        *((name, name) for name in core_module._STORAGE_ERRORS.values()),
        ("SQLITE_READONLY_DBMOVED", "SQLITE_READONLY"), ("SQLITE_IOERR_WRITE", "SQLITE_IOERR"),
        ("SQLITE_CONSTRAINT_UNIQUE", None), ("SQLITE_ERROR", None), ("SQLITE_INTERRUPT", None),
    ],
)
@pytest.mark.parametrize("write", [False, True])
def test_only_errors_of_the_storage_itself_count(server, raised, noted, write):
    core, _, _ = server
    error = sqlite3.OperationalError("failed")
    error.sqlite_errorcode = getattr(sqlite3, raised)
    with pytest.raises(sqlite3.OperationalError), core._transaction(write=write):
        raise error
    assert (core.storage_error() or (None,))[0] == noted


@pytest.mark.parametrize("order", [("FULL",), ("BUSY", "FULL"), ("FULL", "BUSY"),
                                   ("BUSY", "FULL", "IOERR"), ("READONLY", "IOERR", "FULL")])
def test_a_commit_ends_every_error_but_a_full_database_in_any_order(server, monkeypatch, order):
    core, _, _ = server
    now = [1000.0]
    monkeypatch.setattr(core_module, "monotonic", lambda: now[0])
    for name in order:
        core._note_storage_error(f"SQLITE_{name}")
        now[0] += 10
    assert core.storage_error() == (f"SQLITE_{order[0]}", 10 * len(order))
    with core._transaction(write=True):
        pass
    assert core.storage_error() == ("SQLITE_FULL", 10 * (len(order) - order.index("FULL")))
    core.retry_storage()
    assert core.storage_error() is None


def after_commit(core, monkeypatch, happens):
    """Let something happen right after each commit, as if on another thread."""
    real = core._connect

    class Connection:
        def __init__(self):
            self._real = real()

        def __getattr__(self, name):
            return getattr(self._real, name)

        def commit(self):
            self._real.commit()
            happens()

    monkeypatch.setattr(core, "_connect", Connection)


@pytest.mark.parametrize("known", [False, True])
def test_a_commit_does_not_end_an_error_that_came_after_it(server, monkeypatch, known):
    core, _, _ = server
    now = [1000.0]
    monkeypatch.setattr(core_module, "monotonic", lambda: now[0])
    if known:
        core._note_storage_error("storage_closed")
        now[0] += 29
    with monkeypatch.context() as patched:
        after_commit(core, patched, lambda: core._note_storage_error("storage_closed"))
        with core._transaction(write=True):
            pass
    now[0] += 5
    assert core.storage_error() == ("storage_closed", 5)  # The earlier one is over.
    with core._transaction(write=True):
        pass
    assert core.storage_error() is None


def test_a_database_that_fills_up_after_the_write_test_stays_an_error(server, monkeypatch):
    core, _, _ = server
    core._note_storage_error("SQLITE_FULL")
    with monkeypatch.context() as patched:
        after_commit(core, patched, lambda: core._note_storage_error("SQLITE_FULL"))
        core.retry_storage()
    assert (core.storage_error() or (None,))[0] == "SQLITE_FULL"
    core.retry_storage()
    assert core.storage_error() is None


def test_the_write_test_records_another_error_that_it_meets(server, monkeypatch):
    core, _, _ = server
    core._note_storage_error("SQLITE_BUSY")
    with limited(core, monkeypatch):
        core.retry_storage()
    assert set(core._storage_errors) == {"SQLITE_BUSY", "SQLITE_FULL"}


def test_a_read_only_database_is_slow_until_it_can_be_written(server, monkeypatch):
    core, _, client = server
    real = core._configure

    def read_only(connection):
        real(connection)
        connection.execute("PRAGMA query_only = 1")

    monkeypatch.setattr(core, "_configure", read_only)
    with pytest.raises(sqlite3.OperationalError):
        core.create_account("late", "a sufficiently long password")
    core.retry_storage()
    assert core.storage_error()[0] == "SQLITE_READONLY"
    assert client.get("/v1/health").json() == {"status": "slow"}
    monkeypatch.undo()
    core.retry_storage()
    assert core.storage_error() is None


def test_an_io_error_is_slow_until_a_commit_succeeds(server):
    core, _, client = server
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR_WRITE
    with pytest.raises(sqlite3.OperationalError), core._transaction(write=True):
        raise error
    assert client.get("/v1/health").json() == {"status": "slow"}
    core.create_account("late", "a sufficiently long password")
    assert client.get("/v1/health").json() == {"status": "ok"}


def test_a_health_request_costs_no_write_its_turn_during_a_lock(server):
    core, _, client = server
    answers, lock = [], locked(core)
    lock.__enter__()
    started = time.monotonic()
    asking = threading.Thread(target=lambda: answers.append(client.get("/v1/health").json()))
    asking.start()
    while core._write_turn is None and core.storage_error() is None:
        time.sleep(0.001)  # Until the probe has the turn, or has already given up.
    writing = threading.Thread(
        target=lambda: answers.append(core.create_account("late", "a sufficiently long password"))
    )
    writing.start()
    time.sleep(max(0, started + 4.6 - time.monotonic()))
    lock.__exit__(None, None, None)
    asking.join(WAIT)
    writing.join(WAIT)
    assert answers[0] == {"status": "slow"}
    assert len(answers) == 2  # The write succeeded, although it had to wait.


def test_the_probe_passes_on_every_other_error_of_its_write_turn(server, monkeypatch):
    core, _, _ = server
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR_LOCK

    def fail():
        raise error

    monkeypatch.setattr(core, "_wait_for_write_turn", fail)
    with pytest.raises(sqlite3.OperationalError):
        core.probe_storage()
    assert core.storage_error()[0] == "SQLITE_IOERR"


def test_a_lock_that_lasts_is_stuck_with_nobody_writing(server, monkeypatch, caplog):
    core, _, client = server
    now = [1000.0]
    for module in (core_module, health_module):
        monkeypatch.setattr(module, "monotonic", lambda: now[0])
    with locked(core):
        assert client.get("/v1/health").json() == {"status": "slow"}
        now[0] += 29
        assert client.get("/v1/health").json() == {"status": "slow"}
        now[0] += 1
        assert client.get("/v1/health").json() == {"status": "stuck"}
    assert [r.getMessage() for r in caplog.records if r.name == "teamup_server.health"] == [
        "Health is slow: storage error (SQLITE_BUSY)",
        "Health is stuck: storage error (SQLITE_BUSY)",
    ]


def test_the_write_test_gives_a_lock_up_at_once(server):
    core, _, _ = server
    core._note_storage_error("SQLITE_FULL")
    with locked(core):
        started = time.monotonic()
        core.retry_storage()
        assert time.monotonic() - started < 2.5  # Other writes wait up to 5 seconds.
    assert set(core._storage_errors) == {"SQLITE_FULL", "SQLITE_BUSY"}


def test_a_stopping_server_starts_no_write_test(server):
    core, _, _ = server
    core._note_storage_error("SQLITE_FULL")
    core.begin_stop()
    core.retry_storage()
    assert core.storage_error()[0] == "SQLITE_FULL"


def test_without_a_storage_error_nothing_is_written(server):
    core, _, _ = server
    committed = core._committed_at
    assert core.retry_storage() is False
    assert core._committed_at == committed


def test_a_storage_error_is_retried_without_any_request(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "STORAGE_RETRY_CADENCE", timedelta(seconds=0.02))
    app = main_module.create_app(tmp_path / "team.sqlite3", maintenance_cadence=timedelta(hours=1))
    retried = threading.Event()
    real = Collaboration.retry_storage

    def retry(core):
        had = core.storage_error() is not None
        real(core)
        if had and core.storage_error() is None:
            retried.set()
        return False

    noted = []

    def hold(core):
        if not noted:
            noted.append(core)
            core._note_storage_error("SQLITE_FULL")
        return retry(core)

    monkeypatch.setattr(Collaboration, "retry_storage", hold)
    with TestClient(app) as client:
        assert retried.wait(WAIT)
        assert client.get("/v1/health").json() == {"status": "ok"}


def test_a_guard_that_closes_the_storage_is_an_error(server, monkeypatch):
    core, _, _ = server

    class Moved:
        def verify(self):
            raise CollaborationError("private_path_changed")

        def release(self):
            pass

    monkeypatch.setattr(core, "_storage", Moved())
    monkeypatch.setattr(core, "_storage_state", "open")
    with pytest.raises(CollaborationError):
        core._verify_storage()
    assert core.storage_error()[0] == "storage_closed"
    monkeypatch.undo()


def test_a_health_request_under_way_at_a_stop_gets_no_word(server, monkeypatch):
    core, gateway, client = server
    entered, stopped, answers = threading.Event(), threading.Event(), []
    monkeypatch.setattr(core, "_wait_for_write_turn", lambda: (entered.set(), stopped.wait(WAIT)))
    asking = threading.Thread(target=lambda: answers.append(client.get("/v1/health")))
    asking.start()
    assert entered.wait(WAIT)
    client.portal.call(gateway._slots.stop)
    stopped.set()
    asking.join(WAIT)
    assert answers[0].status_code == 503
    assert answers[0].json()["error"]["code"] == "unavailable"
    monkeypatch.undo()
