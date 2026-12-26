"""How many requests the Gateway works on at once (docs/modules/server-health.md)."""

import asyncio
import re
from collections import deque
from collections.abc import Awaitable, Callable, Collection
from enum import Enum
from hashlib import sha256
from random import randint
from time import monotonic
from typing import Any, NamedTuple

from anyio import CapacityLimiter
from anyio.to_thread import run_sync
from starlette.responses import JSONResponse
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .collaboration import write_turn_by
from .health import PATH as HEALTH_PATH


class Limits(NamedTuple):
    slots: int
    kind_slots: int  # For writes, and for reads: stuck writes never stop reads.
    queue: int


class Group(Enum):
    SIGNED_IN = "signed in"
    SIGNING_IN = "signing in"  # Sign-in, and enrollment without a session.
    OTHERS = "others"  # A bad or missing credential on any other route.


# Two worker threads remain for event streams that are already open.
LIMITS = {
    Group.SIGNED_IN: Limits(slots=30, kind_slots=22, queue=2_000),
    Group.SIGNING_IN: Limits(slots=4, kind_slots=4, queue=100),
    Group.OTHERS: Limits(slots=4, kind_slots=3, queue=100),
}
QUEUE_SECONDS = 4.0  # How long a request waits while its queue stands still.
# How long at most, while it moves, together with the wait for the write turn. All released
# Clients give a request up after 10 seconds (server-health.md).
LONGEST_SECONDS = 9.0
WAITING_BYTES = 32 * 1024 * 1024  # For the bodies that wait in one group.
REMEMBER_SECONDS = 30.0
LAST_BODY_SECONDS = 1.0  # For the rest of a body whose request a stop has answered.
_REMEMBER_AT_MOST = 10_000

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# GET routes that record something, and so need a write turn.
_WRITING_READS = re.compile(
    r"/v1/(?:rooms/[^/]+/board|console/rooms/[^/]+/transcript|console/maintenance/logs)"
)
_SIGNING_IN = frozenset({"/v1/auth/login", "/v1/members"})
# The health check must answer when nothing else does; one probe at a time serves
# all who ask (health.py). The others use neither the database nor password checks. All
# handlers are coroutines; only opening a file takes a worker thread, briefly.
_NO_SLOT = frozenset({
    HEALTH_PATH, "/v1/version",
    "/console/", "/dashboard/", "/console/console.css", "/console/console.js",
    "/console/accounts.js", "/console/server-updates.js", "/console/maintenance.js",
})


def may_write(method: str, path: str) -> bool:
    return method not in _READ_METHODS or _WRITING_READS.fullmatch(path) is not None


def _path(scope: Scope) -> str:
    path, root = scope["path"], scope.get("root_path", "").rstrip("/")
    return path[len(root):] if root and path.startswith(root + "/") else path


def _credential(scope: Scope) -> str | None:
    """The bearer credential, read as the routes read it."""
    for name, value in scope["headers"]:
        if name == b"authorization":
            parts = value.decode("latin-1").split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1]
            return None
    return None


def _reads_whole_body(scope: Scope) -> bool:
    """Whether a route uses the body; a ``GET`` route asks at most whether there is one."""
    return scope["method"] not in _READ_METHODS and (
        "app" not in scope
        or any(route.matches(scope)[0] is Match.FULL for route in scope["app"].routes)
    )


class _Question:
    """Whether one credential is signed in, for all requests that ask at the same time."""

    def __init__(self) -> None:
        self.answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.waiting = 0


class SignedIn:
    """Knows which credentials are signed in. Only chooses the slot; it authorizes nothing."""

    def __init__(
        self,
        check: Callable[[Collection[str]], set[str]],
        until_stop: Callable[[asyncio.Future[bool], float], Awaitable[bool]],
    ) -> None:
        self._check = check
        self._until_stop = until_stop
        self._known: dict[bytes, float] = {}  # Digest, and until when.
        self._asked: dict[str, _Question] = {}  # Not yet part of a check.
        self._asking: asyncio.Task[None] | None = None

    def remembers(self, credential: str) -> bool:
        until = self._known.get(sha256(credential.encode("latin-1")).digest(), 0.0)
        return until > asyncio.get_running_loop().time()

    def remember(self, credential: str) -> None:
        if len(self._known) >= _REMEMBER_AT_MOST:
            self._known.clear()
        digest = sha256(credential.encode("latin-1")).digest()
        self._known[digest] = asyncio.get_running_loop().time() + REMEMBER_SECONDS

    async def includes(self, credential: str, seconds: float) -> bool:
        question = self._asked.get(credential)
        if question is None:
            question = self._asked[credential] = _Question()
        if self._asking is None:
            self._asking = asyncio.create_task(self._ask())
        question.waiting += 1
        try:
            answered = await self._until_stop(question.answer, seconds)
        finally:
            question.waiting -= 1
            # While a check hangs, the questions that nobody waits for must not pile up.
            if not question.waiting and self._asked.get(credential) is question:
                del self._asked[credential]
        if not (answered and question.answer.result()):
            return False
        self.remember(credential)
        return True

    async def _ask(self) -> None:
        """Ask for all that wait at once, on a thread that no request can take."""
        limiter = CapacityLimiter(1)
        try:
            while self._asked:
                asked, self._asked = self._asked, {}
                found: set[str] = set()
                try:
                    found = await run_sync(self._check, list(asked), limiter=limiter)
                except Exception:  # noqa: BLE001, S110 - the request itself meets and reports it.
                    pass
                finally:
                    for credential, question in asked.items():
                        question.answer.set_result(credential in found)
        finally:
            self._asking = None


class _Lane:
    """The slots and queues of one group of requests."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.active = {True: 0, False: 0}  # By whether the request may write.
        self.taken = {True: 0.0, False: 0.0}  # When a slot was last taken.
        self.queues: dict[bool, deque[asyncio.Future[bool]]] = {True: deque(), False: deque()}
        self.bytes = 0  # Of the bodies that wait.

    def free(self, writes: bool) -> bool:
        """Whether there is a slot, not counting the requests that wait for one."""
        return (
            self.active[writes] < self.limits.kind_slots
            and sum(self.active.values()) < self.limits.slots
        )

    def take(self, writes: bool) -> None:
        self.active[writes] += 1
        self.taken[writes] = monotonic()

    def full_since(self, writes: bool) -> float | None:
        """Since when this kind has had no slot free and none of those in its way has finished.

        A request that finishes frees a slot, so a full group was last changed by a take.
        """
        if self.free(writes):
            return None
        if self.active[writes] >= self.limits.kind_slots:
            return self.taken[writes]
        return max(self.taken.values())


class RequestSlots:
    """Hands out request slots, on the event loop only."""

    def __init__(self) -> None:
        self.lanes = {group: _Lane(limits) for group, limits in LIMITS.items()}
        self.stopping = False
        self.refused = 0
        self.cancelled = 0
        self._stops: set[asyncio.Future[None]] = set()  # One for each ``until_stop``.

    def at_once(self, group: Group, writes: bool) -> bool:
        lane = self.lanes[group]
        return lane.free(writes) and not lane.queues[writes]

    async def take(
        self,
        group: Group,
        writes: bool,
        asked: float | None = None,
        size: int = 0,
        gone: asyncio.Future[None] | None = None,
    ) -> bool:
        """Take a slot; return whether there was one.

        ``asked`` is when the request came, and ``gone`` ends its waiting.
        """
        lane = self.lanes[group]
        queue = lane.queues[writes]
        if self.stopping:
            return False
        if self.at_once(group, writes):
            lane.take(writes)
            return True
        if len(queue) >= lane.limits.queue or lane.bytes + size > WAITING_BYTES:
            return False
        turn = asyncio.get_running_loop().create_future()
        ends = {turn} if gone is None else {turn, gone}
        asked = monotonic() if asked is None else asked
        queue.append(turn)
        lane.bytes += size
        try:
            # While others wait, a slot of this kind is only ever taken from their queue.
            while not any(end.done() for end in ends) and 0 < (
                seconds := min(
                    max(asked, lane.taken[writes]) + QUEUE_SECONDS, asked + LONGEST_SECONDS
                ) - monotonic()
            ):
                await asyncio.wait(ends, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if turn.done() and turn.result():
                self.release(group, writes)  # It was handed over in the same moment.
            raise
        finally:
            lane.bytes -= size
            if not turn.done():
                queue.remove(turn)
        return turn.done() and turn.result()

    def release(self, group: Group, writes: bool) -> None:
        lane = self.lanes[group]
        lane.active[writes] -= 1
        # At most one kind can be waiting for a slot of its own; the other kind may
        # have waited only for the total.
        for kind in (writes, not writes):
            queue = lane.queues[kind]
            while queue and lane.free(kind):
                lane.take(kind)
                queue.popleft().set_result(True)

    def signed_in_blocked(self) -> float:
        """The seconds since signed-in requests have found no slot and none has finished."""
        lane, now = self.lanes[Group.SIGNED_IN], monotonic()
        since = [at for writes in (True, False) if (at := lane.full_since(writes)) is not None]
        return now - min(since) if since else 0.0

    async def until_stop[T](self, wanted: asyncio.Future[T], seconds: float | None = None) -> bool:
        """Wait for ``wanted``, but not past a stop; return whether it is done."""
        if not self.stopping:
            stop = asyncio.get_running_loop().create_future()
            self._stops.add(stop)
            try:
                await asyncio.wait(
                    {wanted, stop}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                self._stops.discard(stop)
        return wanted.done()

    def stop(self) -> None:
        """Refuse everything that waits, now and from now on."""
        self.stopping = True
        for stop in self._stops:
            if not stop.done():
                stop.set_result(None)
        for lane in self.lanes.values():
            for queue in lane.queues.values():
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


async def _until_gone(receive: Receive) -> None:
    """Return when the sender, whose whole body is here, has closed the connection."""
    while (await receive())["type"] != "http.disconnect":
        pass


def _ending_after(body: asyncio.Future[Any], send: Send) -> Send:
    """Send the whole answer at once, but end it only after the body, or a moment later.

    The HTTP server closes the connection at the end. If the sender were still writing
    then, it could lose the answer.
    """

    async def last(message: Message) -> None:
        if message["type"] == "http.response.body":
            await send({**message, "more_body": True})
            await asyncio.wait({body}, timeout=LAST_BODY_SECONDS)
            message = {"type": "http.response.body", "body": b""}
        await send(message)

    return last


class SlotGate:
    """Lets a request reach the application only with a slot."""

    def __init__(
        self,
        app: ASGIApp,
        slots: RequestSlots,
        signed_in: Callable[[Collection[str]], set[str]],
        unavailable: Callable[[], JSONResponse],
        error_key: str,
    ) -> None:
        self._app = app
        self._slots = slots
        self._signed_in = SignedIn(signed_in, slots.until_stop)
        self._unavailable = unavailable
        self._error_key = error_key

    async def _refuse(self, scope: Scope, receive: Receive, send: Send, *, retry: bool) -> None:
        scope[self._error_key] = "unavailable"
        response = self._unavailable()
        response.headers["Cache-Control"] = "no-store"
        if retry:
            response.headers["Retry-After"] = str(randint(2, 8))
        await response(scope, receive, send)

    async def _body(self, scope: Scope, receive: Receive) -> deque[Message] | None:
        """Take the body in, or return nothing if the sender left. Keep only what is needed."""
        arrived: deque[Message] = deque()
        whole, more = _reads_whole_body(scope), True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            more = message.get("more_body", False)
            if self._slots.stopping:
                arrived.clear()  # It is refused, or about to be.
            elif whole or not arrived:
                arrived.append(message)
            elif not arrived[0].get("body"):
                arrived[0] = message
        if arrived:
            arrived[-1] = {**arrived[-1], "more_body": False}
        return arrived

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        slots, method, path = self._slots, scope["method"], _path(scope)
        if method == "GET" and path in _NO_SLOT and not slots.stopping:
            await self._app(scope, receive, send)
            return
        # The body first: a slow sender must not hold a slot.
        body = asyncio.create_task(self._body(scope, receive))
        try:
            if not await slots.until_stop(body):
                slots.refused += 1
                await self._refuse(scope, receive, _ending_after(body, send), retry=True)
                return
        finally:
            body.cancel()
        arrived = body.result()
        if arrived is None:
            return

        writes = may_write(method, path)
        asked = monotonic()
        credential = _credential(scope)
        signing_in = method == "POST" and path in _SIGNING_IN
        group = Group.SIGNING_IN if signing_in else Group.OTHERS
        # Asking costs a read, so ask only when the request would have to wait otherwise.
        if credential is not None and (
            self._signed_in.remembers(credential)
            or (
                not slots.stopping
                and not slots.at_once(group, writes)
                and await self._signed_in.includes(credential, QUEUE_SECONDS)
            )
        ):
            group = Group.SIGNED_IN
        size = sum(len(message.get("body", b"")) for message in arrived)
        gone = None
        if not slots.at_once(group, writes):
            gone = asyncio.create_task(_until_gone(receive))
        try:
            taken = await slots.take(group, writes, asked, size, gone)
            left = gone is not None and gone.done()
        finally:
            if gone is not None:
                gone.cancel()
        if left:
            if taken:  # In the same moment. The request has not started, and never will.
                slots.release(group, writes)
            return
        if not taken:
            slots.refused += slots.stopping
            await self._refuse(scope, receive, send, retry=True)
            return
        holding, responded = True, False
        write_turn_by.set(asked + LONGEST_SECONDS)  # Only for this request's own task.

        def release() -> None:
            nonlocal holding
            if holding:
                holding = False
                slots.release(group, writes)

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
