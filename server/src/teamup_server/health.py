"""``GET /v1/health``: whether the Server can still do its work.

The contract is docs/modules/server-health.md. This module holds the signs, the
shared probe and the log line; the Gateway registers the route and answers
``unavailable`` while it is stopping. It calls only the public functions of
Collaboration, and none of them waits.
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from time import monotonic

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

_LOGGER = logging.getLogger(__name__)

# Fixed by docs/modules/server-health.md; none of them has a setting.
STUCK_SECONDS = 30.0
SLOW_SECONDS = 1.0
REUSE_SECONDS = 5.0
CALLER_WAIT_SECONDS = 1.0
LOG_INTERVAL_SECONDS = 60.0


class Health:
    """The health check's signs, its one shared probe and its log line."""

    def __init__(
        self,
        collaboration: object,
        *,
        stopping: Callable[[], bool],
        last_finished: Callable[[], float | None],
    ) -> None:
        self._collaboration = collaboration
        self._stopping = stopping
        self._last_finished = last_finished
        self._probe: asyncio.Task[None] | None = None
        self._submitted_at: float | None = None
        self._running_at: float | None = None
        self._finished_at: float | None = None
        self._outcome: str | None = None
        self._probe_seconds: float | None = None
        self._failure_first: float | None = None
        self._failure_last: float | None = None
        self._since_commit: float | None = None
        self._logged: tuple[str, str] | None = None
        self._logged_at: float | None = None
        self._suppressed = 0

    # The probe: at most one at a time, shared by every caller, reused for 5 s.

    def _start_probe(self) -> None:
        self._submitted_at = monotonic()
        self._running_at = None
        self._outcome = None
        self._probe = asyncio.create_task(self._run_probe())

    async def _run_probe(self) -> None:
        submitted = self._submitted_at or monotonic()
        try:
            def run() -> None:
                self._running_at = monotonic()
                self._collaboration.probe_storage()  # type: ignore[attr-defined]

            await run_in_threadpool(run)
            self._outcome = "ok"
        except BaseException as error:  # A failed probe is a sign, not an error of the route.
            self._outcome = "failed"
            if isinstance(error, asyncio.CancelledError):
                raise
        finally:
            self._finished_at = monotonic()
            self._probe_seconds = self._finished_at - submitted
            if self._outcome == "failed":
                if self._failure_first is None:
                    self._failure_first = submitted
                self._failure_last = self._finished_at
            else:
                self._failure_first = self._failure_last = None

    async def answer(self) -> JSONResponse:
        """The answer for one caller: at most about a second, and never a worker thread."""
        now = monotonic()
        probe = self._probe
        if probe is not None and probe.done():
            probe = self._probe = None
        if probe is None and (
            self._finished_at is None or now - self._finished_at >= REUSE_SECONDS
        ):
            self._start_probe()
            probe = self._probe
        if probe is not None:
            # The probe goes on for the next caller when this one stops waiting.
            with suppress(TimeoutError, Exception):
                await asyncio.wait_for(asyncio.shield(probe), CALLER_WAIT_SECONDS)
        status, reason = self._decide(monotonic())
        self._note(status, reason, monotonic())
        response = JSONResponse(
            {"status": status}, status_code=503 if status == "stuck" else 200
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    # The signs, each with its own clock.

    def _decide(self, now: float) -> tuple[str, str | None]:
        collaboration = self._collaboration
        since_commit = collaboration.seconds_since_commit()  # type: ignore[attr-defined]
        committed = since_commit is not None and (
            self._since_commit is None or since_commit < self._since_commit
        )
        self._since_commit = since_commit
        if committed:
            # A commit ends what was counted before, except the wait for a worker thread.
            self._failure_first = self._failure_last = None
        commit_at = None if since_commit is None else now - since_commit

        turn = collaboration.write_turn()  # type: ignore[attr-defined]
        if turn is not None and turn[1] >= STUCK_SECONDS:
            return ("stuck", "write turn")

        storage = collaboration.storage_error()  # type: ignore[attr-defined]
        if storage is not None:
            reason = f"storage error ({storage[0]})"
            if storage[1] >= STUCK_SECONDS:
                return ("stuck", reason)
            slow: str | None = reason
        else:
            slow = None

        in_flight = self._probe is not None and not self._probe.done()
        submitted = self._submitted_at
        if in_flight and self._running_at is None and submitted is not None:
            finished = self._last_finished()
            if finished is None or finished <= submitted:
                waited = now - submitted
                if waited >= STUCK_SECONDS:
                    return ("stuck", "no worker thread")
                if waited >= SLOW_SECONDS:
                    slow = slow or "no worker thread"

        if in_flight and self._running_at is not None:
            started = self._running_at
            if now - started >= STUCK_SECONDS and (commit_at is None or commit_at <= started):
                return ("stuck", "probe without result")
            if now - started >= SLOW_SECONDS:
                slow = slow or "probe without result"

        first, last = self._failure_first, self._failure_last
        if first is not None and last is not None:
            if last - first >= STUCK_SECONDS and (commit_at is None or commit_at <= first):
                return ("stuck", "probe failed")
            slow = slow or "probe failed"

        if (
            not in_flight
            and self._probe_seconds is not None
            and self._probe_seconds >= SLOW_SECONDS
        ):
            slow = slow or "slow probe"

        return ("slow", slow) if slow is not None else ("ok", None)

    # The log: one line when the answer or its reason changes, at most once a minute.

    def _note(self, status: str, reason: str | None, now: float) -> None:
        line = (status, reason or "")
        if line == self._logged:
            return
        if self._logged_at is not None and now - self._logged_at < LOG_INTERVAL_SECONDS:
            self._suppressed += 1
            return
        count, self._suppressed = self._suppressed, 0
        self._logged, self._logged_at = line, now
        text = f"Health is {status}" + (f": {reason}" if reason else "")
        if count:
            text += f" ({count} times since the last such line)"
        _LOGGER.warning(text)
