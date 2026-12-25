"""GET /v1/health tells a working Server from a slow and a stuck one (#827)."""

import asyncio
import sqlite3
import threading
from contextlib import contextmanager

import pytest
import teamup_server.health as health_module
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
        self.probes, self.error, self.takes = 0, None, 0.0
        self.free = threading.Event()  # Set: the probe can go on.
        self.free.set()
        monkeypatch.setattr(health_module, "monotonic", lambda: self.now)
        monkeypatch.setattr(health_module, "SLOW_SECONDS", 1.0)
        self.health = Health(self.probe, lambda: self.turn, lambda: self.since)

    def probe(self):
        self.probes += 1
        assert self.free.wait(WAIT)
        self.now += self.takes
        if self.error:
            raise self.error

    async def later(self, seconds):
        """Ask again, without waiting a second for a probe that is known to be stuck."""
        self.now += seconds
        while self.health._running is not None and not self.probes:
            await asyncio.sleep(0.001)
        return self.health._judge()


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
        assert world.health._judge() == "slow"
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
        assert world.health._judge() == "slow"
        world.now += 0.1
        assert world.health._judge() == "stuck"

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
    assert [(r.getMessage(), r.exc_info) for r in caplog.records] == [
        ("The health probe failed (storage_closed)", None)
    ] * 2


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
    assert core.seconds_since_write_turn() is not None
    assert client.get("/v1/health").json() == {"status": "ok"}
    assert len(used) == 1 and used[0] is not client.portal.call(loop_thread)
    monkeypatch.undo()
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


def test_a_refused_write_is_no_progress(server, monkeypatch):
    core, _, _ = server
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.05)
    core.probe_storage()
    ended = core._write_turn_ended
    with held_turn(core, monkeypatch, 0):
        with pytest.raises(CollaborationError):
            core.create_account("late", "a sufficiently long password")
        assert core._write_turn_ended == ended
    assert core._write_turn_ended > ended


