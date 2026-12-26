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

    def wake_early(self):
        """End the watcher's wait before its time, as a real timeout sometimes does."""
        with self.changed:
            self.queues[-1].early = True
            self.changed.notify_all()
        self.settle()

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
        self.early = False
        self.deadline = None

    def idle(self):
        return (
            self.waiting
            and not self.items
            and not self.early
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
                or self.early
                or (self.deadline is not None and self.clock.now >= self.deadline),
                WAIT,
            )
            self.waiting = False
            self.early = False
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
    threads = [thread for thread in threads if thread.ident is not None]  # Started.
    for thread in threads:
        thread.join(WAIT)
    assert not [thread.name for thread in threads if thread.is_alive()]


def test_a_blocked_pass_is_reported_while_it_runs_at_doubling_times(clock, lines):
    blocked = Blocked()
    with Maintenance(blocked.maintain_rooms, HOUR):
        assert blocked.entered.wait(WAIT)
        expected = []
        for step, seconds in ((10, 10), (10, 20), (20, 40), (40, 80)):
            clock.advance(step - 1 / 64)
            clock.wake_early()
            assert lines() == expected
            clock.advance(1 / 64)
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


def test_a_late_report_never_claims_more_time_than_has_passed(clock, lines):
    blocked = Blocked()
    with Maintenance(blocked.maintain_rooms, HOUR):
        assert blocked.entered.wait(WAIT)
        clock.advance(19.6)
        clock.advance(0.4)
        assert lines() == [running(19), running(20)]
        blocked.release.set()
        clock.pass_over()


def test_the_report_names_the_write_turn_that_is_running_now(clock, lines):
    blocked = Blocked()
    turns = iter([("send_message", 25.9), None])
    with Maintenance(blocked.maintain_rooms, HOUR, lambda: next(turns)):
        assert blocked.entered.wait(WAIT)
        clock.advance(10)
        clock.advance(10)
        blocked.release.set()
        clock.pass_over()
    level, ten = running(10)
    assert lines() == [
        (level, f"{ten}; write turn send_message has been running for 25 s"),
        (level, f"{running(20)[1]}; no write turn is running"),
        ended("finished", 20),
    ]


def test_a_write_turn_that_cannot_be_read_does_not_end_the_reports(clock, lines):
    def broken():
        raise RuntimeError("broken")

    blocked = Blocked()
    with Maintenance(blocked.maintain_rooms, HOUR, broken):
        assert blocked.entered.wait(WAIT)
        clock.advance(10)
        clock.advance(10)
        blocked.release.set()
        clock.pass_over()
    assert lines() == [
        ("WARNING", f"{running(10)[1]}; write turn unknown"),
        ("WARNING", f"{running(20)[1]}; write turn unknown"),
        ended("finished", 20),
    ]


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


def test_a_reported_pass_gets_its_end_line_even_if_it_ended_just_under_the_limit(
    clock, lines
):
    events = clock.queue()
    watcher = maintenance.Thread(
        target=maintenance._watch, args=("maintain_rooms", events), daemon=True
    )
    watcher.start()
    events.put(("started", clock.now))
    clock.advance(10)
    # Stamped before the report, but handed over after it.
    events.put(("finished", clock.now - 1 / 64))
    clock.pass_over()
    assert lines() == [running(10), ended("finished", 10)]
    events.put(("started", clock.now))
    events.put(("finished", clock.now + 1))
    events.put(("closed", clock.now + 1))
    watcher.join(WAIT)
    assert lines() == [running(10), ended("finished", 10)]


def test_a_failed_pass_waits_for_the_cadence_before_the_next(clock, monkeypatch):
    calls, decided = [], Event()

    class Stopping(Event):
        def wait(self, timeout=None):
            decided.set()
            return super().wait(timeout)

    def maintain_rooms():
        calls.append(None)
        if len(calls) > 1:
            decided.set()
            return False
        raise RuntimeError("broken")

    monkeypatch.setattr(maintenance, "Event", Stopping)
    with Maintenance(maintain_rooms, HOUR):
        assert decided.wait(WAIT)
        assert len(calls) == 1


@pytest.mark.parametrize("refused", [WORKER, WATCHER])
def test_a_failed_start_leaves_nothing_running(clock, threads, monkeypatch, refused):
    calls = []

    def maintain_rooms():
        calls.append(None)
        return False

    def start(thread):
        if thread.name == refused:
            raise RuntimeError("can't start new thread")
        Thread.start(thread)

    component = Maintenance(maintain_rooms, HOUR)
    with monkeypatch.context() as patch:
        patch.setattr(maintenance.Thread, "start", start)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            component.start()
    assert_all_end(threads)
    assert calls == []
    component.stop()
    with component:  # A later start is not refused as a second one.
        clock.pass_over()


def test_an_interrupted_start_stops_the_loop_that_already_runs(clock, threads, monkeypatch):
    component = Maintenance(lambda: False, timedelta(milliseconds=1))

    def start(thread):
        Thread.start(thread)
        if thread.name == WORKER:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(maintenance.Thread, "start", start)
        with pytest.raises(KeyboardInterrupt):
            component.start()
    worker = next(thread for thread in threads if thread.name == WORKER)
    worker.join(5)
    try:
        assert not worker.is_alive()
    finally:
        component._stopping.set()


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


def test_a_start_does_not_revive_a_loop_that_outlived_its_stop(clock, threads, monkeypatch):
    monkeypatch.setattr(maintenance, "_STOP_TIMEOUT", timedelta(milliseconds=10))
    first, second = Blocked(), Blocked()
    passes, calls = iter([first.maintain_rooms, second.maintain_rooms]), []

    def maintain_rooms():
        calls.append(None)
        return next(passes, lambda: False)()

    component = Maintenance(maintain_rooms, HOUR)
    component.start()
    assert first.entered.wait(WAIT)
    component.stop()  # Gives up on the blocked pass.
    component.start()
    try:
        assert second.entered.wait(WAIT)
        first.release.set()
        old = threads[:2]
        for thread in old:
            thread.join(5)
        assert [thread.name for thread in old if thread.is_alive()] == []
        assert len(calls) == 2
    finally:
        second.release.set()
        component.stop()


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
