"""Slow maintenance passes are reported while they run (docs/modules/server-health.md).

The tests own the clock. ``Clock`` stands in for ``monotonic`` and for the queue
between the maintenance thread and its watcher, so a wait ends when a test moves
the clock, not when real time passes. ``WAIT`` only bounds a broken run.
"""

import logging
from collections import deque
from datetime import timedelta
from functools import partial
from queue import Empty
from threading import Condition, Event, Thread

import pytest
from teamup_server import maintenance
from teamup_server.maintenance import Maintenance

WAIT = 60
HOUR = timedelta(hours=1)
WORKER, WATCHER = "teamup-maintenance", "teamup-maintenance-watch"


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.changed = Condition()
        self.queues = []

    def monotonic(self):
        with self.changed:
            return self.now

    def queue(self):
        queue = _Queue(self)
        self.queues.append(queue)
        return queue

    def settle(self):
        """Wait until the watcher has nothing left to do at the current time."""
        with self.changed:
            assert self.changed.wait_for(lambda: self.queues[-1].idle(), WAIT)

    def pass_over(self):
        """Wait until the watcher has dealt with the end of the current pass."""
        with self.changed:
            assert self.changed.wait_for(
                lambda: self.queues[-1].idle() and self.queues[-1].deadline is None, WAIT
            )

    def advance(self, seconds):
        self.settle()
        with self.changed:
            self.now += seconds
            self.changed.notify_all()
        self.settle()


class _Queue:
    """A ``SimpleQueue`` whose timeouts follow the test's clock."""

    def __init__(self, clock):
        self.clock = clock
        self.items = deque()
        self.waiting = False
        self.deadline = None

    def idle(self):
        return (
            self.waiting
            and not self.items
            and (self.deadline is None or self.deadline > self.clock.now)
        )

    def put(self, item):
        with self.clock.changed:
            self.items.append(item)
            self.clock.changed.notify_all()

    def get(self, timeout=None):
        with self.clock.changed:
            self.deadline = None if timeout is None else self.clock.now + timeout
            self.waiting = True
            self.clock.changed.notify_all()
            assert self.clock.changed.wait_for(
                lambda: self.items
                or (self.deadline is not None and self.clock.now >= self.deadline),
                WAIT,
            )
            self.waiting = False
            if self.items:
                return self.items.popleft()
            raise Empty


class Blocked:
    """A pass that stays inside ``maintain_rooms`` until the test releases it."""

    def __init__(self, error=None):
        self.error = error
        self.entered = Event()
        self.release = Event()

    def maintain_rooms(self):
        self.entered.set()
        assert self.release.wait(WAIT)
        if self.error is not None:
            raise self.error
        return False


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(maintenance, "monotonic", clock.monotonic)
    monkeypatch.setattr(maintenance, "SimpleQueue", clock.queue)
    return clock


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.DEBUG, logger=maintenance.__name__)
    return lambda: [(r.levelname, r.getMessage()) for r in caplog.records]


def running(seconds):
    return ("WARNING", f"Maintenance pass maintain_rooms is still running after {seconds} s")


def ended(outcome, seconds):
    return ("WARNING", f"Maintenance pass maintain_rooms {outcome} after {seconds} s")


@pytest.fixture(autouse=True)
def threads(monkeypatch):
    """Every thread the component creates, each with the timeouts of its joins.

    All of them end before the next test, which would otherwise see a late line.
    """
    created = []

    class Recorded(Thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.joins = []
            created.append(self)

        def join(self, timeout=None):
            self.joins.append(timeout)
            super().join(timeout)

    monkeypatch.setattr(maintenance, "Thread", Recorded)
    yield created
    assert_all_end(created)


def joins(threads):
    return {thread.name: list(thread.joins) for thread in threads}


def assert_all_end(threads):
    for thread in threads:
        thread.join(WAIT)
    assert not [thread.name for thread in threads if thread.is_alive()]


def test_a_blocked_pass_is_reported_while_it_runs_at_doubling_times(clock, lines):
    blocked = Blocked()
    with Maintenance(blocked.maintain_rooms, HOUR):
        assert blocked.entered.wait(WAIT)
        clock.advance(9.5)
        assert lines() == []
        expected = []
        for step, seconds in ((0.5, 10), (10, 20), (20, 40), (40, 80)):
            clock.advance(step / 2)
            assert lines() == expected
            clock.advance(step / 2)
            expected.append(running(seconds))
            assert lines() == expected
        clock.advance(5)
        blocked.release.set()
        clock.pass_over()
        assert lines() == [*expected, ended("finished", 85)]


def test_doublings_missed_by_a_late_watcher_are_reported_once(clock, lines):
    blocked = Blocked()
    with Maintenance(blocked.maintain_rooms, HOUR):
        assert blocked.entered.wait(WAIT)
        clock.advance(100)
        clock.advance(59)
        assert lines() == [running(100)]
        clock.advance(1)
        assert lines() == [running(100), running(160)]
        blocked.release.set()
        clock.pass_over()


def test_a_slow_pass_gets_its_end_line_even_if_the_watcher_never_woke(clock, lines):
    blocked = Blocked()
    with Maintenance(blocked.maintain_rooms, HOUR):
        assert blocked.entered.wait(WAIT)
        clock.settle()
        with clock.changed:
            clock.now += 10  # Wakes nobody, so the end of the pass comes first.
        blocked.release.set()
        clock.pass_over()
        assert lines() == [ended("finished", 10)]


def test_a_failing_slow_pass_says_so_and_the_next_pass_starts_from_zero(clock, lines):
    first, second = Blocked(RuntimeError("broken")), Blocked()
    passes = iter([first.maintain_rooms, second.maintain_rooms])

    def maintain_rooms():
        return next(passes, lambda: False)()

    with Maintenance(maintain_rooms, timedelta(milliseconds=1)):
        assert first.entered.wait(WAIT)
        clock.advance(12)
        first.release.set()
        assert second.entered.wait(WAIT)
        clock.advance(9)
        # Two threads write these, so their order is not fixed.
        assert sorted(lines()) == sorted(
            [
                running(12),
                ended("failed", 12),
                ("ERROR", "A retention maintenance pass failed"),
            ]
        )
        clock.advance(1)
        assert lines()[3:] == [running(10)]
        second.release.set()


def test_short_passes_log_nothing_however_many_there_are(clock, lines):
    calls = []

    def maintain_rooms():
        calls.append(None)
        clock.advance(9.9)
        return len(calls) < 20

    done = Event()

    def last_pass():
        more = maintain_rooms()
        if not more:
            done.set()
        return more

    with Maintenance(last_pass, HOUR):
        assert done.wait(WAIT)
        clock.pass_over()
        clock.advance(3600)  # Nor does the idle time between passes.
    assert len(calls) == 20
    assert lines() == []


def test_a_stop_during_a_blocked_pass_waits_only_for_the_maintenance_thread(
    clock, lines, threads, monkeypatch
):
    monkeypatch.setattr(maintenance, "_STOP_TIMEOUT", timedelta(milliseconds=10))
    blocked = Blocked()
    component = Maintenance(blocked.maintain_rooms, HOUR)
    component.start()
    assert blocked.entered.wait(WAIT)
    clock.advance(10)
    component.stop()
    assert joins(threads) == {WORKER: [0.01], WATCHER: []}
    assert all(thread.daemon for thread in threads)
    # The pass outlived the stop, so it is still reported until it ends.
    clock.advance(10)
    assert lines() == [running(10), running(20)]
    blocked.release.set()
    assert_all_end(threads)
    assert lines() == [running(10), running(20), ended("finished", 20)]


def test_a_stop_does_not_wait_for_a_log_handler_that_hangs(clock, threads):
    blocked, hung = Blocked(), Blocked()

    class Hanging(logging.Handler):
        def emit(self, record):
            hung.maintain_rooms()

    handler = Hanging()
    maintenance._LOGGER.addHandler(handler)
    try:
        component = Maintenance(blocked.maintain_rooms, HOUR)
        component.start()
        assert blocked.entered.wait(WAIT)
        clock.settle()
        with clock.changed:
            clock.now += 10
            clock.changed.notify_all()
        assert hung.entered.wait(WAIT)
        blocked.release.set()
        component.stop()
        assert joins(threads) == {WORKER: [5.0], WATCHER: []}
        threads[0].join(WAIT)
        assert [thread.name for thread in threads if thread.is_alive()] == [WATCHER]
    finally:
        hung.release.set()
        maintenance._LOGGER.removeHandler(handler)
    assert_all_end(threads)


def test_stop_and_restart_leave_no_thread_behind(clock, lines, threads):
    passes = [Blocked(), Blocked(), Blocked()]
    current = iter(passes)
    component = Maintenance(lambda: next(current).maintain_rooms(), HOUR)
    for index, blocked in enumerate(passes):
        component.start()
        assert blocked.entered.wait(WAIT)
        clock.advance(10)
        blocked.release.set()
        clock.pass_over()
        component.stop()
        assert len(threads) == 2 * (index + 1)
        assert_all_end(threads)
    assert len(lines()) == 2 * len(passes)


def test_a_raising_log_handler_stops_neither_thread(clock, lines, threads):
    first, second = Blocked(RuntimeError("broken")), Blocked()
    passes = iter([first.maintain_rooms, second.maintain_rooms])
    refused = []

    class Raising(logging.Handler):
        def emit(self, record):
            refused.append(record.getMessage())
            raise OSError("log device gone")

    def maintain_rooms():
        return next(passes, lambda: False)()

    handler = Raising()
    maintenance._LOGGER.addHandler(handler)
    try:
        with Maintenance(maintain_rooms, timedelta(milliseconds=1)):
            assert first.entered.wait(WAIT)
            clock.advance(10)
            first.release.set()
            assert second.entered.wait(WAIT)  # The maintenance loop survived.
            clock.settle()
            assert sorted(refused) == sorted(
                [running(10)[1], ended("failed", 10)[1], "A retention maintenance pass failed"]
            )
            assert lines() == []
            maintenance._LOGGER.removeHandler(handler)
            clock.advance(10)  # So did the watcher.
            assert lines() == [running(10)]
            second.release.set()
    finally:
        maintenance._LOGGER.removeHandler(handler)
    assert_all_end(threads)


def test_the_lines_never_show_the_arguments_of_the_pass(clock, lines):
    blocked = Blocked()

    def maintain_rooms(room):
        return blocked.maintain_rooms()

    with Maintenance(partial(maintain_rooms, "secret-room"), HOUR):
        assert blocked.entered.wait(WAIT)
        clock.advance(10)
        blocked.release.set()
        clock.pass_over()
    assert len(lines()) == 2
    assert "secret-room" not in str(lines())
