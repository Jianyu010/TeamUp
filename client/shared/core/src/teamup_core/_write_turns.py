"""The order in which writes get their turn (docs/modules/server-health.md)."""

from collections import deque
from threading import Lock


class _Waiting:
    __slots__ = ("decided", "granted")

    def __init__(self) -> None:
        self.decided = Lock()
        self.decided.acquire()
        self.granted = False


class WriteTurns:
    """A lock that is handed on first come, first served, and whose waits a stop can end."""

    def __init__(self) -> None:
        self._guard = Lock()  # Held for a moment only, never while waiting.
        self._taken = False
        self._stopped = False
        self._queue: deque[_Waiting] = deque()

    def acquire(self, timeout: float | None = None) -> bool:
        """Wait for the turn; return False after ``timeout`` seconds or at a stop."""
        with self._guard:
            if not self._taken:
                self._taken = True
                return True
            if self._stopped:
                return False
            waiting = _Waiting()
            self._queue.append(waiting)
        try:
            waiting.decided.acquire(timeout=-1 if timeout is None else max(timeout, 0))
        except BaseException:
            if self._leave(waiting):
                self.release()
            raise
        return self._leave(waiting)

    def _leave(self, waiting: _Waiting) -> bool:
        """Stop waiting, and say whether the turn was handed over, if only just now."""
        with self._guard:
            if not waiting.granted and waiting in self._queue:
                self._queue.remove(waiting)
            return waiting.granted

    def release(self) -> None:
        with self._guard:
            if self._queue:
                waiting = self._queue.popleft()
                waiting.granted = True
                waiting.decided.release()
            else:
                self._taken = False

    def locked(self) -> bool:
        return self._taken

    def stop(self) -> None:
        """End every wait, now and from now on. A free turn can still be taken."""
        with self._guard:
            self._stopped = True
            while self._queue:
                self._queue.popleft().decided.release()
