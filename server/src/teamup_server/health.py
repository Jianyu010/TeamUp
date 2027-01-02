"""``GET /v1/health``: whether the Server can still do its work.

The contract is docs/modules/server-health.md. This module holds the signs, the
shared probe and the log line; the Gateway registers the route and answers
``unavailable`` while it is stopping. It calls only the public functions of
Collaboration, and none of them waits.
"""

import asyncio
import logging
from collections.abc import Callable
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
        # The failed probes in a row: when each was submitted and when it ended. Only
        # the first one that is left and the last one are kept.
        self._failures: list[tuple[float, float]] = []
        self._commit_at: float | None = None
        # The last line somebody asked about, and for each line the time of its last
        # warning and how often it was reached since then.
        self._last_line: tuple[str, str] | None = None
        self._lines: dict[tuple[str, str], tuple[float, int]] = {}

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
        except asyncio.CancelledError:
            # A cancelled probe is no result: it changes nothing, neither the row nor the
            # time of a finished probe, and the cancellation goes on to the outside.
            raise
        except BaseException:  # noqa: BLE001 - a failed probe is a sign, not an error of the route.
            self._outcome = "failed"
        else:
            self._outcome = "ok"
        self._finished_at = monotonic()
        self._probe_seconds = self._finished_at - submitted
        if self._outcome == "failed":
            self._note_failure(submitted, self._finished_at)
        else:
            self._failures.clear()

    def _note_failure(self, submitted: float, finished: float) -> None:
        """Add a failed probe to the row, once a commit has ended what was counted before it.

        The first entry that is left and the last one are enough for every rule of the
        row, so the row stays small however long the failures last.
        """
        now = monotonic()
        since_commit = self._collaboration.seconds_since_commit()  # type: ignore[attr-defined]
        if since_commit is not None:
            commit_at = now - since_commit
            self._failures = [item for item in self._failures if item[1] >= commit_at]
        self._failures.append((submitted, finished))
        if len(self._failures) > 2:
            del self._failures[1:-1]

    async def answer(self) -> JSONResponse:
        """The answer for one caller: at most about a second, and never a worker thread."""
        now = monotonic()
        probe = self._probe
        if probe is not None and probe.done():
            probe = self._probe = None
        # A stopping Server starts no probe and waits for none; the Gateway answers
        # `unavailable` for it.
        stopping = self._stopping()
        if probe is None and not stopping and (
            self._finished_at is None or now - self._finished_at >= REUSE_SECONDS
        ):
            self._start_probe()
            probe = self._probe
        waited_out = False
        if probe is not None and not stopping:
            # The probe goes on for the next caller when this one stops waiting.
            try:
                await asyncio.wait_for(asyncio.shield(probe), CALLER_WAIT_SECONDS)
            except TimeoutError:
                waited_out = True
            except Exception:  # noqa: BLE001, S110 - a failed probe is a sign, not an error of the route
                pass
        status, reason = self._decide(monotonic(), waited_out=waited_out)
        if not self._stopping():
            self._note(status, reason, monotonic())
        response = JSONResponse(
            {"status": status}, status_code=503 if status == "stuck" else 200
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    # The signs, each with its own clock.

    def _decide(self, now: float, *, waited_out: bool = False) -> tuple[str, str | None]:
        collaboration = self._collaboration
        since_commit = collaboration.seconds_since_commit()  # type: ignore[attr-defined]
        # A commit is recognized by its point in time, not by comparing two ages.
        commit_at = None if since_commit is None else now - since_commit
        self._commit_at = commit_at
        # A commit ends what was counted before, except the wait for a worker thread:
        # the failed probes that were over before it are dropped. A probe that ended at
        # the commit's own reading stays, so that a fault is never lost to the order of
        # two readings of the clock.
        if commit_at is not None and self._failures:
            self._failures = [item for item in self._failures if item[1] >= commit_at]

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
            # 30 seconds in which no request has finished: counted from this wait's
            # start, or from the last request that finished after it.
            waited = now - (submitted if finished is None else max(submitted, finished))
            if waited >= STUCK_SECONDS:
                return ("stuck", "no worker thread")
            if waited >= SLOW_SECONDS:
                slow = slow or "no worker thread"

        if in_flight and self._running_at is not None:
            started = self._running_at
            # The contract: `stuck` "after 30 seconds, if no write was committed in that time
            # either". A commit starts the 30 seconds again, it doesn't end them.
            quiet_since = started if commit_at is None else max(started, commit_at)
            if now - quiet_since >= STUCK_SECONDS:
                return ("stuck", "probe without result")
            if now - started >= SLOW_SECONDS:
                slow = slow or "probe without result"

        if in_flight and waited_out:
            # A caller whose full wait ended without a result is never told `ok`, however
            # late the probe's thread started. The 30 seconds until `stuck` stay.
            slow = slow or (
                "probe without result" if self._running_at is not None else "no worker thread"
            )

        if self._failures:
            # The row counts from the first failed probe that is left, so one old failure
            # is not enough. When the commit fell into that probe, it counts from the
            # commit: no write was committed in the time that is counted.
            first = self._failures[0][0]
            if commit_at is not None and commit_at > first:
                first = commit_at
            last = self._failures[-1][1]
            if last - first >= STUCK_SECONDS:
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
        if line == self._last_line:
            return
        self._last_line = line
        # Each line has its own minute and its own count.
        logged_at, suppressed = self._lines.get(line, (None, 0))
        if logged_at is not None and now - logged_at < LOG_INTERVAL_SECONDS:
            self._lines[line] = (logged_at, suppressed + 1)
            return
        self._lines[line] = (now, 0)
        text = f"Health is {status}" + (f": {reason}" if reason else "")
        if suppressed:
            text += f" ({suppressed} times since the last such line)"
        _LOGGER.warning(text)
