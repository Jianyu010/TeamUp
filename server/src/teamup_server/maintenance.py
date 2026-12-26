"""Scheduling for Collaboration maintenance."""

import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from queue import Empty, SimpleQueue
from threading import Event, Thread
from time import monotonic
from typing import Literal, Self

_LOGGER = logging.getLogger(__name__)
MAINTENANCE_CADENCE = timedelta(seconds=15)
STORAGE_RETRY_CADENCE = timedelta(seconds=5)  # Fixed by docs/modules/server-health.md.
_STOP_TIMEOUT = timedelta(seconds=5)
_SLOW_PASS_SECONDS = 10.0  # Fixed by docs/modules/server-health.md.

MaintenancePass = Callable[[], bool]
# The name and the seconds so far of the running write turn; must never wait.
WriteTurn = Callable[[], tuple[str, float] | None]
# What the maintenance thread tells the watcher, with its monotonic time.
_Event = tuple[Literal["started", "finished", "failed", "closed"], float]


def _warn(message: str, *args: object) -> None:
    with suppress(Exception):  # A log handler that raises must not end the watcher.
        _LOGGER.warning(message, *args)


def _during(write_turn: WriteTurn | None) -> str:
    if write_turn is None:
        return ""
    try:
        turn = write_turn()
        if turn is None:
            return "; no write turn is running"
        return f"; write turn {turn[0]} has been running for {int(turn[1])} s"
    except Exception:  # noqa: BLE001 - whatever it is, the watcher must go on
        return "; write turn unknown"


def _watch(
    name: str, events: SimpleQueue[_Event], write_turn: WriteTurn | None = None
) -> None:
    """Report passes that run for long, while they run and when they end.

    The maintenance thread only ever puts events in the queue, which never blocks
    it. This thread does all the waiting and logging, and ends on "closed".
    """
    started: float | None = None
    due = _SLOW_PASS_SECONDS  # Above the limit once this pass was reported.
    while True:
        try:
            event, at = events.get(
                timeout=None if started is None else max(0.0, started + due - monotonic())
            )
        except Empty:
            assert started is not None  # Only a running pass sets a timeout.
            elapsed = monotonic() - started
            if elapsed >= due:
                _warn(
                    "Maintenance pass %s is still running after %d s%s",
                    name, elapsed, _during(write_turn),
                )
                while due <= elapsed:
                    due *= 2
            continue
        if event == "closed":
            return
        if event == "started":
            started, due = at, _SLOW_PASS_SECONDS
            continue
        # The end may be stamped just under the limit and still arrive after the report.
        reported = due > _SLOW_PASS_SECONDS
        if started is not None and (reported or at - started >= _SLOW_PASS_SECONDS):
            _warn("Maintenance pass %s %s after %.0f s", name, event, at - started)
        started = None


class Maintenance:
    """Runs one maintenance pass at startup, then repeats it on a fixed cadence.

    Passes run on a daemon thread, so streaming responses never wait on
    maintenance work. A pass that reports more due work is repeated at once;
    the cadence only spaces idle checks, and stopping wakes the thread
    immediately. The component owns no business state and no SQLite: the
    scheduled callable is the owner's published maintenance entry.

    A second daemon thread reports slow passes (docs/modules/server-health.md).
    It ends with the maintenance loop, and stopping does not wait for it. With
    ``write_turn`` its reports also name the write turn that is running.
    """

    def __init__(
        self,
        pass_due: MaintenancePass,
        cadence: timedelta,
        write_turn: WriteTurn | None = None,
    ):
        if cadence <= timedelta(0):
            raise ValueError("The maintenance cadence must be positive")
        self._pass_due = pass_due
        self._cadence = cadence.total_seconds()
        self._write_turn = write_turn
        self._stopping = Event()
        self._worker: Thread | None = None

    def start(self) -> None:
        if self._worker is not None:
            raise RuntimeError("Maintenance already started")
        # A loop that outlived its stop keeps its own signal and still ends.
        stopping = self._stopping = Event()
        events: SimpleQueue[_Event] = SimpleQueue()
        worker = Thread(
            target=self._run, args=(events, stopping), name="teamup-maintenance", daemon=True
        )
        # The function's name, never its owner or arguments, which could hold data.
        name = getattr(self._pass_due, "__name__", type(self._pass_due).__name__)
        watcher = Thread(
            target=_watch,
            args=(name, events, self._write_turn),
            name="teamup-maintenance-watch",
            daemon=True,
        )
        # The watcher first, so that a failed start leaves no maintenance running.
        watcher.start()
        try:
            worker.start()
        except BaseException:
            stopping.set()
            events.put(("closed", monotonic()))
            raise
        self._worker = worker

    def stop(self) -> None:
        self._stopping.set()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.join(_STOP_TIMEOUT.total_seconds())

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def _run(self, events: SimpleQueue[_Event], stopping: Event) -> None:
        try:
            while not stopping.is_set():
                if self._run_pass(events) and not stopping.is_set():
                    continue
                stopping.wait(self._cadence)
        finally:
            events.put(("closed", monotonic()))

    def _run_pass(self, events: SimpleQueue[_Event]) -> bool:
        outcome: Literal["finished", "failed"] = "failed"
        events.put(("started", monotonic()))
        try:
            try:
                more_due = self._pass_due()
                outcome = "finished"
            finally:
                events.put((outcome, monotonic()))
        except Exception:
            with suppress(Exception):  # Nor may it end the maintenance loop.
                _LOGGER.exception("A retention maintenance pass failed")
            return False
        return more_due
