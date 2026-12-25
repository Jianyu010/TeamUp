"""How many requests the Gateway works on at once (docs/modules/server-health.md)."""

import asyncio
import re
from collections import deque
from collections.abc import Callable
from random import randint

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SLOTS = 40
KIND_SLOTS = 30  # Leaves 10 for the other kind, so stuck writes never stop reads.
QUEUE_LENGTH = 200
QUEUE_SECONDS = 4.0

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# GET routes that record something, and so need a write turn.
_WRITING_READS = re.compile(
    r"/v1/(?:rooms/[^/]+/board|console/rooms/[^/]+/transcript|console/maintenance/logs)"
)


def may_write(method: str, path: str) -> bool:
    return method not in _READ_METHODS or _WRITING_READS.fullmatch(path) is not None


def _path(scope: Scope) -> str:
    path, root = scope["path"], scope.get("root_path", "").rstrip("/")
    return path[len(root):] if root and path.startswith(root + "/") else path


class RequestSlots:
    """Hands out request slots, on the event loop only."""

    def __init__(self) -> None:
        self._active = {True: 0, False: 0}  # By whether the request may write.
        self._queues: dict[bool, deque[asyncio.Future[bool]]] = {True: deque(), False: deque()}
        self.stopping = False
        self.refused = 0
        self.cancelled = 0

    def _free(self, writes: bool) -> bool:
        return self._active[writes] < KIND_SLOTS and sum(self._active.values()) < SLOTS

    async def take(self, writes: bool) -> bool:
        """Take a slot, waiting for a limited time; return whether there was one."""
        queue = self._queues[writes]
        if self.stopping:
            return False
        if self._free(writes) and not queue:
            self._active[writes] += 1
            return True
        if len(queue) >= QUEUE_LENGTH:
            return False
        turn = asyncio.get_running_loop().create_future()
        queue.append(turn)
        try:
            await asyncio.wait({turn}, timeout=QUEUE_SECONDS)
        except asyncio.CancelledError:
            if turn.done() and turn.result():
                self.release(writes)  # It was handed over in the same moment.
            raise
        finally:
            if not turn.done():
                queue.remove(turn)
        return turn.done() and turn.result()

    def release(self, writes: bool) -> None:
        self._active[writes] -= 1
        # At most one kind can be waiting for a slot of its own; the other kind may
        # have waited only for the total.
        for kind in (writes, not writes):
            queue = self._queues[kind]
            while queue and self._free(kind):
                self._active[kind] += 1
                queue.popleft().set_result(True)

    def stop(self) -> None:
        """Refuse everything that waits, now and from now on."""
        self.stopping = True
        for queue in self._queues.values():
            while queue:
                queue.popleft().set_result(False)

    def summary(self) -> str | None:
        """Say what the stop did to the requests it met, if there were any."""

        def count(number: int, kind: str) -> str:
            return f"{number} {kind} request{'' if number == 1 else 's'}"

        if not self.refused and not self.cancelled:
            return None
        return (
            f"The stop turned away {count(self.refused, 'waiting')} "
            f"and cancelled {count(self.cancelled, 'running')}"
        )


class SlotGate:
    """Lets a request reach the application only with a slot."""

    def __init__(
        self,
        app: ASGIApp,
        slots: RequestSlots,
        unavailable: Callable[[], JSONResponse],
        error_key: str,
    ) -> None:
        self._app = app
        self._slots = slots
        self._unavailable = unavailable
        self._error_key = error_key

    async def _refuse(self, scope: Scope, receive: Receive, send: Send, *, retry: bool) -> None:
        scope[self._error_key] = "unavailable"
        response = self._unavailable()
        response.headers["Cache-Control"] = "no-store"
        if retry:
            response.headers["Retry-After"] = str(randint(2, 8))
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        # The body first: a slow sender must not hold a slot.
        arrived: deque[Message] = deque()
        while True:
            message = await receive()
            arrived.append(message)
            if message["type"] == "http.disconnect":
                return
            if not message.get("more_body", False):
                break

        slots = self._slots
        writes = may_write(scope["method"], _path(scope))
        if not await slots.take(writes):
            slots.refused += slots.stopping
            await self._refuse(scope, receive, send, retry=True)
            return
        holding, responded = True, False

        def release() -> None:
            nonlocal holding
            if holding:
                holding = False
                slots.release(writes)

        async def replay() -> Message:
            return arrived.popleft() if arrived else await receive()

        async def observe_send(message: Message) -> None:
            nonlocal responded
            if message["type"] == "http.response.start":
                responded = True
                slots.refused += slots.stopping and message["status"] == 503
                release()
            await send(message)

        try:
            await self._app(scope, replay, observe_send)
        except asyncio.CancelledError:
            if responded or not slots.stopping:
                raise
            # The stop gave up on this request. Its thread may still commit the write.
            slots.cancelled += 1
            await self._refuse(scope, receive, send, retry=False)
        finally:
            release()
