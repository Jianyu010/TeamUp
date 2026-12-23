"""Save heartbeats that arrive together in one transaction.

Every heartbeat is a write, and a write waits for the disk. When many members
report at once, one caller saves its own heartbeat and those waiting behind it, so
only one of them at a time asks for the write lock.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from contextlib import suppress
from copy import copy
from threading import Event, Lock

# The most heartbeats in one transaction, which other writes have to wait for.
HEARTBEAT_GROUP_LIMIT = 16


class HeartbeatRequest:
    """One caller's heartbeat. Only the caller that took it writes its outcome."""

    def __init__(self, token: str, reachability: dict | None):
        self.token = token
        self.reachability = reachability
        self.result: dict | None = None
        self.error: BaseException | None = None
        self.notified: set[str] = set()
        # Set once there is an outcome, or when this caller has to save the next group.
        self.woken = Event()
        self.leads = False


class HeartbeatGroups:
    def __init__(self, save: Callable[[Callable[[], list[HeartbeatRequest]]], None]):
        """``save`` opens a transaction, calls its argument for the group, and commits.

        It sets each request's outcome only after the commit, or raises for all.
        """
        self._save = save
        self._lock = Lock()
        self._waiting: deque[HeartbeatRequest] = deque()
        self._saving = False

    def submit(self, request: HeartbeatRequest) -> None:
        """Return once ``request`` has an outcome."""
        with self._lock:
            request.leads = not self._saving
            self._saving = True
            if not request.leads:
                self._waiting.append(request)
        if not request.leads:
            try:
                request.woken.wait()
            except BaseException:
                self._abandon(request)
                raise
        if request.leads:
            self._lead(request)

    def _lead(self, own: HeartbeatRequest) -> None:
        group = [own]

        def take() -> list[HeartbeatRequest]:
            with self._lock:
                while self._waiting and len(group) < HEARTBEAT_GROUP_LIMIT:
                    group.append(self._waiting.popleft())
            return group

        try:
            self._save(take)
        except BaseException as error:  # noqa: BLE001 - every caller raises it
            own.error = error
            for request in group[1:]:
                request.error = error
                # Raising one exception in several threads would mix their tracebacks.
                with suppress(Exception):
                    request.error = copy(error)
                    request.error.__cause__ = error
        finally:
            self._pass_on()
            for request in group[1:]:
                request.woken.set()

    def _pass_on(self) -> None:
        """Let the oldest waiting caller save the next group."""
        with self._lock:
            if not self._waiting:
                self._saving = False
                return
            following = self._waiting.popleft()
            following.leads = True
        following.woken.set()

    def _abandon(self, request: HeartbeatRequest) -> None:
        """The caller is gone, so nothing may wait for it."""
        with self._lock:
            if request in self._waiting:
                self._waiting.remove(request)
                return
        if request.leads:
            self._pass_on()
