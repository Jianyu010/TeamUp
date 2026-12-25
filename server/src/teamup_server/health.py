"""Whether the Server still does its work (docs/modules/server-health.md)."""

import asyncio
import logging
from collections.abc import Callable, Iterator
from time import monotonic
from typing import Literal

from starlette.concurrency import run_in_threadpool

_LOGGER = logging.getLogger(__name__)

PATH = "/v1/health"
STUCK_SECONDS = 30.0
SLOW_SECONDS = 1.0  # Also how long a caller waits for a running probe.
REUSE_SECONDS = 5.0
LOG_SECONDS = 60.0  # At most one line for the same answer and reason in this time.

Status = Literal["ok", "slow", "stuck"]


class Health:
    """Runs one shared probe when asked, and judges it. For the event loop only."""

    def __init__(
        self,
        probe: Callable[[], None],
        write_turn: Callable[[], tuple[str, float] | None],
        since_commit: Callable[[], float | None],
        storage_error: Callable[[], tuple[str, float] | None],
        blocked: Callable[[], float],
    ) -> None:
        self._probe = probe
        self._write_turn = write_turn
        self._since_commit = since_commit
        self._storage_error = storage_error
        self._blocked = blocked  # Seconds since signed-in requests have had no room.
        self._last: tuple[Status, str] = ("ok", "")
        # For each answer and reason: when it was last logged, and the changes to it since.
        self._logged: dict[tuple[Status, str], tuple[float, int]] = {}
        self._running: asyncio.Task[None] | None = None
        self._has_thread = False
        self._ended: float | None = None
        self._seconds = 0.0
        # Since when no probe has succeeded; None after a success.
        self._waiting_since: float | None = None
        self._failure: str | None = None

    async def status(self) -> Status:
        now = monotonic()
        if self._running is None and (self._ended is None or now - self._ended >= REUSE_SECONDS):
            if self._waiting_since is None:
                self._waiting_since = now
            self._has_thread = False
            self._running = asyncio.create_task(self._run(now))
        if self._running is not None:
            # Not cancelled with the caller, because others may wait for the same probe.
            await asyncio.wait({self._running}, timeout=SLOW_SECONDS)
        return self._report()

    async def _run(self, started: float) -> None:
        def probe() -> None:
            self._has_thread = True
            self._probe()

        try:
            await run_in_threadpool(probe)
        except Exception as error:  # noqa: BLE001 - whatever it is, the probe failed
            self._failure = getattr(error, "code", None) or type(error).__name__
        else:
            self._waiting_since = self._failure = None
        finally:
            self._ended = monotonic()
            self._seconds = self._ended - started
            self._running = None

    def _report(self) -> Status:
        """Judge, and log changes of the answer or its reason, but not each one."""
        status, reason = judged = self._judge()
        now = monotonic()
        at, changes = self._logged.get(judged, (-LOG_SECONDS, 0))
        changes += judged != self._last
        self._last = judged
        # Also without a new change, so that the log ends with the state that lasts.
        if changes and now - at >= LOG_SECONDS:
            often = f" ({changes} times since the last such line)" if changes > 1 else ""
            # A warning for "ok" too: the Server's log shows nothing below it.
            _LOGGER.warning("Health is %s%s%s", status, reason and f": {reason}", often)
            at, changes = now, 0
        self._logged[judged] = at, changes
        return status

    def _judge(self) -> tuple[Status, str]:
        slow: str | None = None
        for reason, seconds, limit in self._signs():
            if seconds >= STUCK_SECONDS:
                return "stuck", reason
            if slow is None and seconds >= limit:
                slow = reason
        return ("ok", "") if slow is None else ("slow", slow)

    def _signs(self) -> Iterator[tuple[str, float, float]]:
        """What is wrong, for how many seconds, and from how many on it is slow."""
        if turn := self._write_turn():
            yield "a write turn does not end", turn[1], STUCK_SECONDS
        if error := self._storage_error():
            yield f"storage error ({error[0]})", error[1], 0.0
        yield "no slot for signed-in requests", self._blocked(), SLOW_SECONDS
        if self._waiting_since is None:
            yield "the probe took long", 0.0, SLOW_SECONDS - self._seconds
            return
        waited = monotonic() - self._waiting_since
        if not self._has_thread:
            # Commits prove nothing here: maintenance writes on a thread of its own.
            yield "no worker thread", waited, 0.0
            return
        since = self._since_commit()
        waited = waited if since is None else min(waited, since)
        yield f"the probe {f'failed ({self._failure})' if self._failure else 'waits'}", waited, 0.0
