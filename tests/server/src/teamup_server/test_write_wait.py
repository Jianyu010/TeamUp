"""How long a write waits for its turn, and what a stop does to it (server-health.md)."""

import json
import logging
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from shutil import copyfile
from uuid import uuid4

import pytest
import teamup_core.collaboration as core_module
from teamup_core._write_turns import WriteTurns
from teamup_server.collaboration import Collaboration, CollaborationError
from visibility_world import PASSWORD, World

WAIT = 30
ENDLESS = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n"


@pytest.fixture
def core(tmp_path):
    core = Collaboration(tmp_path / "team.sqlite3", {})
    yield core
    assert core.close(timeout=WAIT)


@contextmanager
def held_turn(core):
    entered, release = threading.Event(), threading.Event()

    def stuck():
        with core._transaction(write=True):
            entered.set()
            assert release.wait(WAIT)

    thread = threading.Thread(target=stuck, daemon=True)
    thread.start()
    try:
        assert entered.wait(WAIT)
        yield release
    finally:
        release.set()
        thread.join(WAIT)


@contextmanager
def in_thread(call):
    """Run ``call`` beside the test; yields its outcome and the event that it ended."""
    outcome, unexpected, ended = [], [], threading.Event()

    def run():
        try:
            outcome.append(call())
        except CollaborationError as error:
            outcome.append(error)
        except BaseException as error:  # noqa: BLE001 - raised again in the test's own thread.
            unexpected.append(error)
        finally:
            ended.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield outcome, ended
    finally:
        thread.join(WAIT)
        if unexpected:
            raise unexpected[0]
    assert not thread.is_alive()


def usernames(core):
    return [account["username"] for account in core.list_accounts()]


def test_a_write_gives_up_after_its_time_and_never_happens(core, monkeypatch):
    assert core_module._WRITE_WAIT_SECONDS == 4.0
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.3)
    acquire, waits = core._write_lock.acquire, []

    def timed(timeout):
        started = time.monotonic()
        got = acquire(timeout=timeout)
        waits.append((timeout, got, time.monotonic() - started))
        return got

    with held_turn(core):
        monkeypatch.setattr(core._write_lock, "acquire", timed)
        with in_thread(lambda: core.create_account("late", PASSWORD)) as (out, ended):
            assert ended.wait(WAIT)
    # No upper bound for the time itself, which depends on the machine: the limit is exact.
    ((limit, got, waited),) = waits
    assert limit == 0.3 and not got
    # Each reading can be off by one step of the clock, which is 16 ms on Windows.
    assert waited >= 0.3 - 2 * time.get_clock_info("monotonic").resolution
    (error,) = out
    assert isinstance(error, CollaborationError) and error.code == "unavailable"
    assert 2 <= error.retry_after <= 8
    assert usernames(core) == []


@pytest.mark.parametrize(("left", "limit"), [(3.0, 3.0), (100.0, 4.0), (-1.0, -1.0)])
def test_a_write_waits_no_longer_than_its_caller_allows(core, monkeypatch, left, limit):
    waits = []
    monkeypatch.setattr(core_module, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(core._write_lock, "acquire", lambda timeout: waits.append(timeout))
    allowed = core_module.write_turn_by.set(1000.0 + left)
    try:
        with pytest.raises(CollaborationError, match="unavailable"):
            core.create_account("late", PASSWORD)
        core.maintain_rooms()  # Maintenance has no limit.
    finally:
        core_module.write_turn_by.reset(allowed)
    assert waits[0] == limit and set(waits[1:]) == {None}
    monkeypatch.undo()


def test_turns_are_handed_on_first_come_first_served():
    asked, order, threads = [], [], []

    class Queue(deque):
        def append(self, waiting):
            super().append(waiting)
            asked.append(waiting)

    turns = WriteTurns()
    turns._queue = Queue()
    assert turns.acquire()

    def writer(number, timeout):
        if turns.acquire(timeout):
            order.append(number)
            turns.release()

    for number in range(20):
        # Every fourth gives up, from the middle of the queue.
        timeout = 0.05 if number % 4 == 3 else WAIT
        threads.append(threading.Thread(target=writer, args=(number, timeout)))
        threads[-1].start()
        while len(asked) == number:
            time.sleep(0.001)
    for number in range(3, 20, 4):
        threads[number].join(WAIT)
    turns.release()
    for thread in threads:
        thread.join(WAIT)
    assert order == [n for n in range(20) if n % 4 != 3]
    assert not turns.locked() and not turns._queue


def test_a_turn_that_arrives_with_the_time_limit_is_not_lost():
    turns = WriteTurns()
    for _ in range(300):
        assert turns.acquire()
        got = []
        waiting = threading.Thread(target=lambda got=got: got.append(turns.acquire(0.0005)))
        waiting.start()
        time.sleep(0.0005)
        turns.release()
        waiting.join(WAIT)
        assert turns.locked() == got[0]
        if got[0]:
            turns.release()


@pytest.mark.parametrize("handed_over", [False, True])
def test_a_wait_that_breaks_off_leaves_the_queue_and_loses_no_turn(handed_over):
    turns = WriteTurns()

    class Broken:
        def acquire(self, timeout):
            if handed_over:
                turns.release()  # The turn arrives together with the exception.
            raise KeyboardInterrupt

        def release(self):
            pass

    class Queue(deque):
        def append(self, waiting):
            waiting.decided = Broken()
            super().append(waiting)

    turns._queue = Queue()
    assert turns.acquire()
    with pytest.raises(KeyboardInterrupt):
        turns.acquire()
    assert not turns._queue
    assert turns.locked() is not handed_over
    if not handed_over:
        turns.release()
    assert turns.acquire(0)


def test_after_a_stop_a_taken_turn_is_not_waited_for():
    turns = WriteTurns()
    assert turns.acquire()
    turns.stop()
    started = time.monotonic()
    assert not turns.acquire(5)
    assert time.monotonic() - started < 2 and not turns._queue
    turns.release()
    assert turns.acquire()  # A free one can still be taken.


def test_a_healthy_server_under_load_refuses_no_write(core, monkeypatch):
    """The queue is long, but it moves: nobody is passed over until the limit is reached."""
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 1.0)
    end, refused, done = time.monotonic() + 4, [], []

    def write():
        while time.monotonic() < end:
            try:
                with core._transaction(write=True):
                    time.sleep(0.01)
                done.append(1)
            except CollaborationError as error:
                refused.append(error.code)

    threads = [threading.Thread(target=write) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert len(done) > 40
    assert refused == []


def test_a_write_that_gets_its_turn_in_time_goes_on(core):
    with (
        held_turn(core) as release,
        in_thread(lambda: core.create_account("alice", PASSWORD)) as (out, ended),
    ):
        assert not ended.wait(0.1)
        release.set()
        assert ended.wait(WAIT)
    assert out == [None]
    assert usernames(core) == ["alice"]


def test_maintenance_waits_for_its_turn_without_giving_up(core, monkeypatch, caplog):
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.0)

    def maintain():
        # Only maintenance is patient: the exception ends with it, on its own thread.
        return core.maintain_rooms(), core_module._PATIENT.get()

    with held_turn(core) as release, in_thread(maintain) as (out, ended):
        assert not ended.wait(0.6)
        release.set()
        assert ended.wait(WAIT)
    assert out == [(False, False)]
    assert caplog.records == []


@pytest.mark.parametrize("patient", [False, True])
def test_a_stop_ends_every_wait_for_the_turn(core, monkeypatch, caplog, patient):
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 1000.0)
    call = core.maintain_rooms if patient else lambda: core.create_account("late", PASSWORD)
    with held_turn(core), in_thread(call) as (out, ended):
        while core._storage_active < 2:
            time.sleep(0.001)
        core.begin_stop()
        assert ended.wait(WAIT)
    if patient:
        assert out == [False]
        assert caplog.records == []
    else:
        assert out[0].code == "unavailable" and out[0].retry_after is not None
    assert usernames(core) == []


def test_a_stop_lets_the_running_sweep_end_and_starts_no_other(core, monkeypatch):
    ran = []

    def sweep_private_rooms():
        ran.append("private")
        core.begin_stop()
        return True

    monkeypatch.setattr(core, "sweep_private_rooms", sweep_private_rooms)
    monkeypatch.setattr(core, "sweep_child_rooms", lambda: ran.append("child"))
    assert core.maintain_rooms() is False  # Not "more is due", or the loop would go on.
    assert ran == ["private"]


def test_a_stop_interrupts_only_work_that_allows_it(core):
    def endless(allowed):
        with core._transaction(write=True) as connection:
            connection.execute("INSERT INTO account_admin_grants (owner_id) SELECT 'x' WHERE 0")
            if not allowed:
                started.set()
                limit = ENDLESS.replace("FROM n)", "FROM n WHERE i < 3000000)", 1)
                return connection.execute(limit).fetchone()[0]
            with core._interruptible_work(connection):
                started.set()
                connection.execute(ENDLESS).fetchone()

    started = threading.Event()
    with in_thread(lambda: endless(False)) as (out, ended):
        assert started.wait(WAIT)
        core.begin_stop()
        assert ended.wait(WAIT)
    assert out == [3000000]

    core._stopping = False
    started.clear()
    with in_thread(lambda: endless(True)) as (out, ended):
        assert started.wait(WAIT)
        latest = time.monotonic() + WAIT
        while not ended.wait(0.05):
            assert time.monotonic() < latest, "the stop interrupted nothing"
            core.begin_stop()
    assert out[0].code == "storage_closed"
    with pytest.raises(CollaborationError, match="storage_closed"):  # Nor may new work begin.
        endless(True)
    assert core._interruptible is None


@pytest.mark.parametrize("stopping", [False, True])
def test_an_interrupt_that_sqlite_reports_as_a_plain_error_counts_too(core, stopping):
    """SQLite says "vtable constructor failed" if it was just setting up ``json_each``."""
    with (
        pytest.raises(CollaborationError if stopping else sqlite3.OperationalError) as raised,
        core._transaction(write=True) as connection,
        core._interruptible_work(connection),
    ):
        if stopping:
            core.begin_stop()
        connection.execute("SELECT 1 FROM missing")  # The same error code, at will.
    assert not stopping or raised.value.code == "storage_closed"


def test_an_interrupt_after_the_last_statement_does_not_reach_the_commit(core):
    with core._transaction(write=True) as connection, core._interruptible_work(connection):
        connection.execute("CREATE TABLE probe (x)")
        core.begin_stop()
    with core._transaction() as connection:
        assert connection.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0


def test_closing_interrupts_a_statement_that_began_after_the_stop(core):
    running = threading.Event()

    def endless():
        with (
            core._transaction(write=True) as connection,
            core._interruptible_work(connection),
        ):
            core.begin_stop()  # Too early: there is no statement to interrupt yet.
            connection.set_progress_handler(running.set, 1000)
            work.append(connection)
            connection.execute(ENDLESS).fetchone()

    work = []
    with in_thread(endless) as (out, ended):
        assert running.wait(WAIT)
        try:
            assert core.close(timeout=5)
        finally:
            if not ended.is_set():
                work[0].interrupt()
    assert out[0].code == "storage_closed"


@pytest.mark.parametrize("change", [False, True])
def test_a_refused_sign_in_is_not_a_failed_one(core, monkeypatch, change):
    core.create_account("alice", PASSWORD)
    token = core.login("alice", PASSWORD)["access_token"]
    before = len(core._login_checks)

    def attempt():
        if change:
            return core.change_password(token, PASSWORD, "another long password")
        return core.login("alice", PASSWORD)

    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.01)
    with held_turn(core):
        for _ in range(8):  # More than the five failures that are allowed.
            with pytest.raises(CollaborationError, match="unavailable"):
                attempt()
    assert len(core._login_checks) == before  # Nor do they use up the limit for everyone.
    # Wrong passwords count as before, and a right one still gets in until there are five.
    for _ in range(4):
        with pytest.raises(CollaborationError, match="unauthorized"):
            core.login("alice", "a wrong long password")
    attempt()
    with pytest.raises(CollaborationError, match="unauthorized"):
        core.login("alice", "a wrong long password")
    with pytest.raises(CollaborationError, match="rate_limited"):
        core.login("alice", PASSWORD)


def test_a_read_that_fails_during_sign_in_is_not_a_wrong_password(core, monkeypatch):
    core.create_account("alice", PASSWORD)

    def refuse(self):
        raise CollaborationError("storage_closed")

    with monkeypatch.context() as patched:
        patched.setattr(Collaboration, "_connect", refuse)
        for _ in range(6):
            with pytest.raises(CollaborationError, match="storage_closed"):
                core.login("alice", PASSWORD)
    assert core.login("alice", PASSWORD)["access_token"]


class LosesCommit(Collaboration):
    """Fails like a stop at the last moment: after the ledger entry, before the commit."""

    lose = False

    @contextmanager
    def _transaction(self, *, write=False):
        with super()._transaction(write=write) as connection:
            yield connection
            if write and self.lose:
                type(self).lose = False
                raise CollaborationError("storage_closed")


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr("visibility_world.Collaboration", LosesCommit)
    world = World(tmp_path)
    world.lead = world.member(world.account("alice"), "lead")
    world.peer = world.member(world.account("bobby"), "peer")
    world.room = world.hidden_room(world.lead, visible_to=["bobby", "carol"])
    world.join(world.peer, world.room)
    yield world
    LosesCommit.lose = False
    world.core.close()


def _ledger(world, kind):
    path = world.root / "reconciliation.jsonl"
    lines = path.read_text().splitlines() if path.exists() else []
    return [entry for entry in map(json.loads, lines) if entry["kind"] == kind]


def _remove_command(world):
    ((membership_id,),) = world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        world.room, world.peer.member_id,
    )
    operation = str(uuid4())
    lead_membership = world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        world.room, world.lead.member_id,
    )[0][0]
    ((epoch,),) = world.rows(
        "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", world.room
    )
    return lambda: world.command(
        world.lead, operation, "remove_member",
        {"target_member_id": world.peer.member_id, "target_membership_id": membership_id,
         "membership_id": lead_membership, "expected_leadership_epoch": epoch},
        world.room,
    )


def _revoke(world):
    return lambda: world.post(
        world.lead.account, f"/v1/account/rooms/{world.room}/visible-to/revoke",
        {"username": "carol"},
    )


def _state(path):
    core = Collaboration(path, {})
    try:
        with core._transaction() as connection:
            return {
                table: [tuple(r) for r in connection.execute(f"SELECT {columns} FROM {table} ORDER BY 1, 2")]
                for table, columns in (
                    ("room_members", "room_id, member_id"),
                    ("room_visible_to", "room_id, owner_id"),
                    ("room_visible_to_fences", "room_id, owner_id"),
                )
            }
    finally:
        core.close()


@pytest.mark.parametrize(
    ("make", "kind"),
    [(_remove_command, "membership_revoked"), (_revoke, "visible_to_revoked")],
)
def test_a_decision_answered_503_after_its_ledger_entry_can_be_repeated(world, tmp_path, make, kind):
    request = make(world)
    world.start()  # Also puts everything so far into a file that can be copied.
    world.core.close()
    backup = tmp_path / "backup.sqlite3"
    copyfile(world.db_path, backup)
    world.start()

    LosesCommit.lose = True
    lost = request()
    assert lost.status_code == 503 and lost.json()["error"]["code"] == "unavailable"
    assert "retry-after" not in lost.headers
    assert len(_ledger(world, kind)) == 1
    before = _state(backup)
    assert _state(world.db_path) == before

    world.start()  # The next start accepts the ledger that is ahead of the database.
    repeated = request()
    assert repeated.status_code == 200, repeated.text
    assert len(_ledger(world, kind)) == 2

    # A restore replays both entries and ends in the state that the Server has now.
    world.core.close()
    restored = Collaboration(backup, {}, clock=world.clock)
    restored.reconcile_restored_database(ledger_path=world.root / "reconciliation.jsonl")
    assert restored.close()
    assert _state(backup) == _state(world.db_path) != before


def test_a_command_refused_for_its_turn_can_be_repeated_with_its_id(world, monkeypatch):
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.05)
    request = _remove_command(world)
    with held_turn(world.core):
        refused = request()
        assert refused.status_code == 503 and "retry-after" in refused.headers
        assert _ledger(world, "membership_revoked") == []
    first, second = request(), request()
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(_ledger(world, "membership_revoked")) == 1


def test_the_log_of_an_ordinary_failure_is_kept(core, monkeypatch, caplog):
    caplog.set_level(logging.ERROR)

    def sweep_child_rooms():
        raise CollaborationError("conflict")

    monkeypatch.setattr(core, "sweep_child_rooms", sweep_child_rooms)
    core.maintain_rooms()
    assert [r.getMessage() for r in caplog.records] == [
        "The sweep_child_rooms maintenance sweep failed"
    ]
