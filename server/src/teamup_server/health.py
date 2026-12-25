"""Whether the Server still does its work (docs/modules/server-health.md)."""

import asyncio
import logging
from collections.abc import Callable
from time import monotonic
from typing import Literal

from starlette.concurrency import run_in_threadpool

_LOGGER = logging.getLogger(__name__)

PATH = "/v1/health"
STUCK_SECONDS = 30.0
SLOW_SECONDS = 1.0  # Also how long a caller waits for a running probe.
REUSE_SECONDS = 5.0

Status = Literal["ok", "slow", "stuck"]


class Health:
    """Runs one shared probe when asked, and judges it. For the event loop only."""

    def __init__(
        self,
        probe: Callable[[], None],
        write_turn: Callable[[], tuple[str, float] | None],
        since_write_turn: Callable[[], float | None],
    ) -> None:
        self._probe = probe
        self._write_turn = write_turn
        self._since_write_turn = since_write_turn
        self._running: asyncio.Task[None] | None = None
        self._has_thread = False
        self._ended: float | None = None
        self._seconds = 0.0
        # Since when no probe has succeeded; None after a success.
        self._waiting_since: float | None = None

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
        return self._judge()

    async def _run(self, started: float) -> None:
        def probe() -> None:
            self._has_thread = True
            self._probe()

        try:
            await run_in_threadpool(probe)
        except Exception as error:  # noqa: BLE001 - whatever it is, the probe failed
            reason = getattr(error, "code", None) or type(error).__name__
            _LOGGER.warning("The health probe failed (%s)", reason)
        else:
            self._waiting_since = None
        finally:
            self._ended = monotonic()
            self._seconds = self._ended - started
            self._running = None

    def _judge(self) -> Status:
        turn = self._write_turn()
        if turn is not None and turn[1] >= STUCK_SECONDS:
            return "stuck"
        if self._waiting_since is None:
            return "slow" if self._seconds >= SLOW_SECONDS else "ok"
        waited = monotonic() - self._waiting_since
        if self._has_thread:
            # Writes that finish are progress. Without a thread they prove nothing,
            # because maintenance writes on a thread of its own.
            since = self._since_write_turn()
            waited = waited if since is None else min(waited, since)
        return "stuck" if waited >= STUCK_SECONDS else "slow"
