"""Slow and stuck write turns are named (docs/modules/server-health.md)."""

import logging
import re
import sqlite3
import sys
import threading
from contextlib import contextmanager
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import uuid4

import pytest
import teamup_core.collaboration as core_module
from fastapi.testclient import TestClient
from teamup_server import maintenance
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app

WAIT = 30
PASSWORD = "correct horse battery"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SlowCore(Collaboration):
    """Lets the clock run on inside each write turn, before its commit."""

    clock: Clock
    takes = 0.0
    error: Exception | None = None

    @contextmanager
    def _transaction(self, *, write=False):
        with super()._transaction(write=write) as connection:
            yield connection
            if write and self.takes:
                self.clock.now += self.takes
                if self.error is not None:
                    raise self.error


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(core_module, "monotonic", clock)
    return clock


@pytest.fixture
def core(tmp_path, clock):
    core = SlowCore(tmp_path / "team.sqlite3", {})
    core.clock = clock
    yield core
    assert core.close(timeout=WAIT)


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.DEBUG, logger=core_module.__name__)
    return lambda: [(r.levelname, r.getMessage()) for r in caplog.records]


@contextmanager
def held_turn(core):
    """Keep a write turn open on another thread, in a method named ``stuck``."""
    entered, release = threading.Event(), threading.Event()

    def stuck():
        with core._transaction(write=True):
            entered.set()
            assert release.wait(WAIT)

    thread = threading.Thread(target=stuck, daemon=True)
    thread.start()
    try:
        assert entered.wait(WAIT)
        yield
    finally:
        release.set()
        thread.join(WAIT)
    assert not thread.is_alive()


def usernames(core):
    with core._transaction() as connection:
        return [row[0] for row in connection.execute("SELECT username FROM accounts")]


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (10 - 1 / 64, []),
        (10, [("WARNING", "Write turn create_account took 10 s")]),
        (27.9, [("WARNING", "Write turn create_account took 27 s")]),
    ],
)
def test_a_turn_of_ten_seconds_or_longer_is_logged(core, lines, seconds, expected):
    core.takes = seconds
    core.create_account("alice", PASSWORD)
    assert lines() == expected


def test_a_write_does_not_fail_because_its_name_cannot_be_found(core, lines, monkeypatch):
    def broken(depth):
        raise ValueError("call stack is not deep enough")

    monkeypatch.setattr(core_module, "sys", SimpleNamespace(**{**vars(sys), "_getframe": broken}))
    core.takes = 10
    core.create_account("alice", PASSWORD)
    assert usernames(core) == ["alice"]
    assert lines() == [("WARNING", "Write turn unknown took 10 s")]


def test_a_slow_turn_that_fails_is_logged_and_keeps_its_error(core, lines):
    core.takes, core.error = 12, CollaborationError("conflict")
    with pytest.raises(CollaborationError, match="conflict"):
        core.create_account("alice", PASSWORD)
    assert lines() == [("WARNING", "Write turn create_account took 12 s")]
    assert core.write_turn() is None
    assert usernames(core) == []


def test_the_record_is_cleared_before_the_next_writer_can_begin(core):
    at_release = []

    class Lock:
        def __init__(self, lock):
            self.lock = lock

        def acquire(self, **options):
            return self.lock.acquire(**options)

        def release(self):
            at_release.append(core.write_turn())
            self.lock.release()

    core._write_lock = Lock(core._write_lock)
    core.create_account("alice", PASSWORD)
    # Cleared any later, it could erase the record of the turn that follows.
    assert at_release == [None]


def test_a_slow_read_is_not_a_write_turn(core, clock, lines):
    with core._transaction():
        clock.now += 60
        assert core.write_turn() is None
    assert lines() == []


def test_the_running_turn_is_named_with_its_own_time_only(core, clock, lines):
    assert core.write_turn() is None
    asked, done = threading.Event(), threading.Event()

    class Asked:
        """The write lock, saying when the second writer asks for it."""

        def __init__(self, lock):
            self.lock = lock

        def acquire(self, **options):
            if threading.current_thread() is thread:
                asked.set()
            return self.lock.acquire(**options)

        def release(self):
            self.lock.release()

    core._write_lock = Asked(core._write_lock)

    def waiting():
        with core._transaction(write=True):
            pass
        done.set()

    thread = threading.Thread(target=waiting, daemon=True)
    with held_turn(core):
        assert core.write_turn() == ("stuck", 0.0)
        thread.start()
        assert asked.wait(WAIT)
        clock.now += 45.5
        assert core.write_turn() == ("stuck", 45.5)
        assert not done.is_set()
    thread.join(WAIT)
    assert done.is_set()
    assert core.write_turn() is None
    # The time spent waiting for the turn is not part of the second one.
    assert lines() == [("WARNING", "Write turn stuck took 45 s")]


def test_asking_for_the_turn_never_waits_for_any_lock(core):
    answers = []
    with (
        held_turn(core),
        core._storage_condition,
        core._metrics_lock,
        core._listeners_lock,
    ):
        assert core._write_lock.locked()
        thread = threading.Thread(
            target=lambda: answers.append(core.write_turn()), daemon=True
        )
        thread.start()
        thread.join(WAIT)
        assert answers == [("stuck", 0.0)]


def test_the_line_is_written_after_the_turn_was_handed_on(core):
    seen = []

    class Raising(logging.Handler):
        def emit(self, record):
            seen.append((core._write_lock.locked(), core.write_turn()))
            raise OSError("log device gone")

    handler = Raising()
    core_module._LOGGER.addHandler(handler)
    try:
        core.takes = 10
        core.create_account("alice", PASSWORD)
    finally:
        core_module._LOGGER.removeHandler(handler)
    assert seen == [(False, None)]
    assert usernames(core) == ["alice"]


def test_a_turn_that_cannot_begin_leaves_none_behind(core, monkeypatch):
    def refuse():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(core, "_verify_storage", refuse)
    connection = sqlite3.connect(":memory:", isolation_level=None)
    monkeypatch.setattr(core, "_connect", lambda: connection)
    with pytest.raises(sqlite3.OperationalError), core._transaction(write=True):
        pass
    assert core.write_turn() is None
    assert not core._write_lock.locked()


def test_the_lines_contain_method_names_and_no_data(tmp_path, clock, monkeypatch, caplog):
    monkeypatch.setattr(core_module, "_SLOW_WRITE_TURN_SECONDS", 0.0)
    caplog.set_level(logging.DEBUG, logger=core_module.__name__)
    key, token = token_urlsafe(32), token_urlsafe(32)
    core = Collaboration(tmp_path / "team.sqlite3", {"zora": key})
    member = core.enroll(
        key, harness_instance_id="zora-harness", session_key="zora-session",
        member_token=token, name="Zora Lead", description="Keeps the zebra plans.",
    )
    room = core.create_room(token, "zebra-room", "zebra rules", "zebra protocol")
    core.read_board(token, room["room_id"])
    core.confirm_board(token, room["room_id"], 1)
    core.send_message(token, room["room_id"], str(uuid4()), "zebra message")
    with pytest.raises(CollaborationError):
        core.join_room(token, "zebra-missing-room")
    core.maintain_rooms()
    assert core.close(timeout=WAIT)

    turns = [line for line in caplog.messages if line.startswith("Write turn ")]
    names = {line.split()[2] for line in turns}
    assert names >= {
        "_initialize", "enroll", "create_room", "send_message", "join_room",
        "sweep_private_rooms",
    }
    assert all(callable(getattr(Collaboration, name)) for name in names)
    assert set(turns) == {f"Write turn {name} took 0 s" for name in names}
    log = "\n".join(caplog.messages).lower()
    for private in (
        "zora", "zebra", key, token, room["room_id"], member["member_id"], str(tmp_path),
    ):
        assert str(private).lower() not in log


def test_the_server_names_the_stuck_turn_in_its_maintenance_report(
    tmp_path, monkeypatch, caplog
):
    release, reported = threading.Event(), threading.Event()

    def sweep_room_leadership(self):
        with self._transaction(write=True):
            assert release.wait(WAIT)
        return False

    class Reported(logging.Handler):
        def emit(self, record):
            if "is still running" in record.getMessage():
                reported.set()

    monkeypatch.setattr(Collaboration, "sweep_room_leadership", sweep_room_leadership)
    monkeypatch.setattr(maintenance, "_SLOW_PASS_SECONDS", 0.05)
    handler = Reported()
    maintenance._LOGGER.addHandler(handler)
    try:
        with TestClient(create_app(tmp_path / "team.sqlite3")):
            try:
                assert reported.wait(WAIT)
            finally:
                release.set()
    finally:
        maintenance._LOGGER.removeHandler(handler)
    line = next(m for m in caplog.messages if "is still running" in m)
    assert re.fullmatch(
        r"Maintenance pass maintain_rooms is still running after \d+ s; "
        r"write turn sweep_room_leadership has been running for \d+ s",
        line,
    )
