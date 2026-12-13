"""Bounded live view copies for an authenticated desktop Console session."""

import asyncio
import json
import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import asdict, dataclass
from functools import partial
from math import ceil
from time import monotonic
from typing import Any

from .ipc import ClientError

ROOM_READ_DENIALS = frozenset({
    "unauthorized", "not_found", "board_ack_required", "membership_changed",
    "room_archived", "member_identity_changed", "member_retired", "not_registered", "forbidden",
})
PREVIEW_PAGE = 20
PREVIEW_BYTES = 8 * 1024 * 1024
MAX_SCOPES = 256
WORKERS = 3
ACTIVE_INTERVAL = 4
ROOM_INTERVAL = 30
HINT_INTERVAL = 2
PRESENCE_INTERVAL = 8
GENERATION_INTERVAL = 12
GENERATION_DEADLINE = 3
ONLINE_LEASE_MS = 45_000
READ_DEADLINE = 12
OBSERVATION_FAILURES = (ClientError, OSError, KeyError, TypeError, ValueError, sqlite3.Error)

UNKNOWN_PRESENCE = {"state": "unknown", "observed_at": None, "age_ms": None}
Presence = tuple[str | None, dict[str, dict]]


@dataclass(frozen=True)
class PreviewScope:
    room: str
    session: str
    member_id: str
    membership_id: str
    current: int
    acknowledged: int

    @property
    def key(self) -> tuple[str, str]:
        return self.room, self.session


@dataclass(eq=False)
class _Preview:
    scope: PreviewScope
    due: float
    last_started: float = float("-inf")
    version: int = 0
    size: int = 0
    chat: dict | None = None
    members: dict | None = None
    blocked: bool = False


@dataclass
class _PresenceRead:
    started: float = float("-inf")
    value: Presence | None = None
    observed: float = 0
    task: asyncio.Task | None = None


@dataclass
class _GenerationRead:
    started: float = float("-inf")
    version: int = -1
    task: asyncio.Task | None = None


def _age_members(roster: dict, observation: _PresenceRead | None, now: float) -> dict:
    if observation is None or observation.value is None or observation.value[0] is None:
        return {
            **roster,
            "presence_as_of": None,
            "members": [{**member, "presence": None} for member in roster["members"]],
        }
    as_of, presence = observation.value
    elapsed = ceil(max(0, now - observation.observed) * 1000)

    members = []
    for member in roster["members"]:
        value = presence.get(member["id"], UNKNOWN_PRESENCE)
        if isinstance(age := value.get("age_ms"), int):
            age += elapsed
            if value["state"] == "online" and age >= ONLINE_LEASE_MS:
                value = UNKNOWN_PRESENCE
            else:
                value = {**value, "age_ms": age}
        members.append({**member, "presence": value})
    return {**roster, "presence_as_of": as_of, "members": members}


class RoomPreviews:
    def __init__(
        self,
        chat: Callable[[PreviewScope], Awaitable[dict]],
        members: Callable[[PreviewScope], Awaitable[dict]],
        presence: Callable[[PreviewScope], Awaitable[Presence]],
        generation: Callable[[PreviewScope], Awaitable[str | None]],
        authorized: Callable[[PreviewScope], bool],
        *,
        denied: Callable[[PreviewScope], None] | None = None,
        clock: Callable[[], float] = monotonic,
        budget: int = PREVIEW_BYTES,
    ):
        self._chat = chat
        self._members = members
        self._presence = presence
        self._read_generation = generation
        self._authorized = authorized
        self._denied = denied
        self._clock = clock
        self._budget = budget
        self._entries: dict[tuple[str, str], _Preview] = {}
        self._approved: dict[tuple[str, str], PreviewScope] = {}
        self._invalidated: set[PreviewScope] = set()
        self._blocked: set[PreviewScope] = set()
        self._active: tuple[str, str] | None = None
        self._presence_reads: dict[str, _PresenceRead] = {}
        self._generation_reads: dict[str, _GenerationRead] = {}
        self._server_generation: str | None = None
        self._generation_version = 0
        self._generation_started = float("-inf")
        self._pause_version = 0
        self._enabled = False
        self._epoch = self._new_epoch()
        self._revision = 0
        self._priority_next = True
        self._notify = asyncio.Event()
        self._supervisor: asyncio.Task | None = None
        self._refreshes: dict[tuple[str, str], asyncio.Task] = {}
        self._observations: set[asyncio.Task] = set()

    @staticmethod
    def _new_epoch() -> str:
        return secrets.token_hex(12)

    def _select(self, scopes: Iterable[PreviewScope]) -> dict[tuple[str, str], PreviewScope]:
        approved = {scope.key: scope for scope in scopes}
        primary: dict[str, PreviewScope] = {}
        for scope in approved.values():
            other = primary.get(scope.room)
            if other is None or (
                scope.current == scope.acknowledged and other.current != other.acknowledged
            ):
                primary[scope.room] = scope
        selected = {}
        if self._active in approved:
            active = approved[self._active]
            selected[active.key] = active
        for scope in primary.values():
            if len(selected) >= MAX_SCOPES:
                break
            selected[scope.key] = scope
        return selected

    def reconcile(self, scopes: Iterable[PreviewScope]) -> None:
        self._approved = {scope.key: scope for scope in scopes}
        self._blocked.clear()
        self._reselect(revalidate=True)
        self._enabled = True
        if self._supervisor is None:
            self._supervisor = asyncio.create_task(self._run())
        self._notify.set()

    def _reselect(self, *, revalidate: bool = False) -> None:
        selected = self._select(self._approved.values())
        now = self._clock()
        old, self._entries = self._entries, {}
        changed_sessions = set()
        for key, item in old.items():
            if selected.get(key) != item.scope:
                if item.size:
                    self._revision += 1
                if self._approved.get(key) != item.scope:
                    changed_sessions.add(item.scope.session)
        for key, scope in selected.items():
            prior = old.get(key)
            if prior is None or scope != prior.scope or (revalidate and prior.blocked):
                self._entries[key] = _Preview(scope, now, blocked=scope in self._blocked)
            else:
                self._entries[key] = prior
        self._invalidated.intersection_update(self._approved.values())
        readers = {scope.session for scope in selected.values()} - changed_sessions
        for cache in (self._generation_reads, self._presence_reads):
            for session in cache.keys() - readers:
                del cache[session]

    def prioritize(self, key: tuple[str, str] | None) -> None:
        if key not in self._approved:
            key = None
        if self._active == key:
            return
        self._active = key
        self._reselect()
        if key is not None:
            item = self._entries[key]
            item.due = min(item.due, max(self._clock(), item.last_started + HINT_INTERVAL))
        self._notify.set()

    def reload(self, scope: PreviewScope) -> None:
        """Reconciliation starts a fresh read for the same reconfirmed scope."""
        prior = self._entries.pop(scope.key, None)
        if prior is not None and prior.size:
            self._revision += 1

    def invalidate(self, room: str | None = None, session: str | None = None) -> None:
        for key, scope in self._approved.items():
            if (room is not None and scope.room != room) or (
                session is not None and scope.session != session
            ):
                continue
            if (item := self._entries.get(key)) is not None:
                self._remove(item, blocked=True)
            else:
                if scope not in self._invalidated:
                    self._revision += 1
                self._invalidated.add(scope)
                self._blocked.add(scope)

    def _remove(self, item: _Preview, *, blocked: bool) -> None:
        if item.size or (blocked and item.scope not in self._invalidated):
            self._revision += 1
        if blocked:
            self._invalidated.add(item.scope)
            self._blocked.add(item.scope)
        item.chat = item.members = None
        item.size = 0
        item.blocked = blocked

    def rotate_revision(self) -> None:
        self._epoch = self._new_epoch()
        self._revision = 0
        for item in self._entries.values():
            item.version = 0

    def invalidate_generation(self) -> None:
        self.rotate_revision()
        self.invalidate()
        self._generation_version += 1
        self._server_generation = None
        self._generation_started = float("-inf")
        self._generation_reads.clear()
        self._presence_reads.clear()

    def suspend(self) -> None:
        if self._enabled:
            self._enabled = False
            self._pause_version += 1
            self._generation_reads.clear()
            self._notify.set()

    def reset(self) -> None:
        self.suspend()
        self._entries.clear()
        self._approved.clear()
        self._invalidated.clear()
        self._blocked.clear()
        self._presence_reads.clear()
        self._server_generation = None
        self._generation_started = float("-inf")
        self._generation_version += 1
        self._active = None
        self._epoch = self._new_epoch()
        self._revision = 0

    def hint(self, session: str | None = None, *, room: str | None = None) -> None:
        now = self._clock()
        for item in self._entries.values():
            if (session is None or item.scope.session == session) and (
                room is None or item.scope.room == room
            ):
                item.due = min(item.due, max(now, item.last_started + HINT_INTERVAL))
        self._notify.set()

    def snapshot(self, after: str | None = None, *, inventory_current: bool = True) -> dict:
        if not inventory_current and not self._invalidated:
            return {"state": "unavailable"}
        retained = []
        if inventory_current:
            for item in self._entries.values():
                if not self._authorized(item.scope):
                    self._remove(item, blocked=True)
                elif item.size:
                    retained.append(item)
        # Withhold bodies while inventory is pending. Cursor zero lets the next
        # authorized snapshot resend unaffected entries without fetching them again.
        revision = f"{self._epoch}:{self._revision if inventory_current else 0}"
        parts = (after or "").partition(":")
        previous = int(parts[2]) if parts[0] == self._epoch and parts[2].isascii() and parts[2].isdigit() else -1
        reset = previous < 0 or previous > self._revision
        now = self._clock()
        return {
            "state": "ready",
            "reset": reset,
            "revision": revision,
            "scopes": [asdict(item.scope) for item in retained],
            "invalidated": [
                asdict(scope) for scope in self._approved.values() if scope in self._invalidated
            ],
            "previews": [
                self._document(item, now) for item in retained if reset or item.version > previous
            ],
        }

    def _document(self, item: _Preview, now: float) -> dict:
        value: dict[str, Any] = asdict(item.scope)
        if item.chat is not None:
            value["chat"] = item.chat
        if item.members is not None:
            value["members"] = _age_members(
                item.members, self._presence_reads.get(item.scope.session), now,
            )
        return value

    def _measure(self, item: _Preview) -> int:
        if item.chat is None and item.members is None:
            return 0
        document = self._document(item, self._clock())
        return len(json.dumps(document)) + len(json.dumps(asdict(item.scope))) + 12

    def _publish(self, item: _Preview) -> None:
        item.size = self._measure(item)
        self._revision += 1
        item.version = self._revision
        if item.size:
            self._invalidated.discard(item.scope)
        self._fit_budget()

    def _fit_budget(self) -> None:
        items = sorted(
            (item for item in self._entries.values() if item.size),
            key=lambda item: (item.scope.key == self._active, item.last_started),
        )
        remaining = sum(item.size for item in items)
        for item in items:
            if remaining <= self._budget:
                return
            chat = item.chat
            if chat is None or len(chat["messages"]) <= 1:
                continue
            if item.scope.key == self._active and len(items) > 1:
                continue
            messages = chat["messages"][-max(1, len(chat["messages"]) // 2):]
            item.chat = {**chat, "messages": messages, "older": str(messages[0]["id"])}
            remaining -= item.size
            item.size = self._measure(item)
            remaining += item.size
            self._revision += 1
            item.version = self._revision
        for item in items:
            if remaining <= self._budget:
                return
            remaining -= item.size
            if item.scope.key == self._active and item.chat is not None and item.members is not None:
                # Keep an independently usable active pane when the full roster is oversized.
                item.members = None
                item.size = self._measure(item)
                if item.size <= self._budget:
                    self._revision += 1
                    item.version = self._revision
                    return
            self._remove(item, blocked=False)

    async def _run(self) -> None:
        while True:
            self._notify.clear()
            pending = [
                item for item in self._entries.values()
                if self._enabled and not item.blocked and item.scope.key not in self._refreshes
            ]
            now = self._clock()
            due = sorted(
                (item for item in pending if item.due <= now and self._authorized(item.scope)),
                key=lambda item: item.due,
            )
            active = self._entries.get(self._active) if self._active is not None else None
            while due and len(self._refreshes) < WORKERS:
                if self._priority_next and active is not None and active in due:
                    item = active
                    due.remove(item)
                else:
                    item = due.pop(0)
                self._priority_next = not self._priority_next
                item.last_started = now
                interval = ACTIVE_INTERVAL if item.scope.key == self._active else ROOM_INTERVAL
                item.due = now + interval
                key = item.scope.key
                task = asyncio.create_task(self._refresh(item, self._pause_version))
                self._refreshes[key] = task
                task.add_done_callback(partial(self._complete, key))
            future = [
                item.due - now for item in pending if item.due > now
                and item.scope.key not in self._refreshes
            ]
            try:
                async with asyncio.timeout(min(future) if future else None):
                    await self._notify.wait()
            except TimeoutError:
                pass

    def _complete(self, key: tuple[str, str], done: asyncio.Task) -> None:
        del self._refreshes[key]
        self._notify.set()
        if not done.cancelled():
            done.result()

    def _track(self, operation: Coroutine[Any, Any, None]) -> asyncio.Task:
        task = asyncio.create_task(operation)
        self._observations.add(task)
        task.add_done_callback(self._observations.discard)
        return task

    def _current(self, item: _Preview, pause: int) -> bool:
        return (
            self._enabled and pause == self._pause_version and not item.blocked
            and self._entries.get(item.scope.key) is item and self._authorized(item.scope)
        )

    async def _refresh(self, item: _Preview, pause: int) -> None:
        try:
            async with asyncio.timeout(READ_DEADLINE):
                version = await self._generation(item, pause)
                if version is None or not self._current(item, pause):
                    return
                presence = self._start_presence(item, pause, version)
                async with asyncio.TaskGroup() as group:
                    if item.scope.current == item.scope.acknowledged:
                        group.create_task(self._read_pane(item, pause, version, "chat", self._chat))
                    group.create_task(self._read_pane(item, pause, version, "members", self._members))
                    if presence is not None:
                        await asyncio.shield(presence)
        except TimeoutError:
            pass

    async def _generation(self, item: _Preview, pause: int) -> int | None:
        scope = item.scope
        read = self._generation_reads.setdefault(scope.session, _GenerationRead())
        now = self._clock()
        if read.task is None and now - read.started >= GENERATION_INTERVAL:
            read.started = now
            read.task = self._track(self._observe_generation(item, pause, read))
        if read.task is not None:
            await asyncio.shield(read.task)
        return read.version if read.version == self._generation_version else None

    async def _observe_generation(self, item: _Preview, pause: int, read: _GenerationRead) -> None:
        read.version = -1
        try:
            async with asyncio.timeout(GENERATION_DEADLINE):
                generation = await self._read_generation(item.scope)
        except OBSERVATION_FAILURES:
            return
        finally:
            read.task = None
        if not self._current(item, pause) or generation is None:
            return
        if self._adopt_generation(generation, read.started):
            read.version = self._generation_version

    def _adopt_generation(self, generation: str, started: float) -> bool:
        if generation != self._server_generation:
            if started < self._generation_started:
                return False
            if self._server_generation is not None:
                self.rotate_revision()
                now = self._clock()
                for entry in self._entries.values():
                    self._remove(entry, blocked=entry.blocked)
                    entry.due = now
                self._presence_reads.clear()
                self._notify.set()
            self._server_generation = generation
            self._generation_version += 1
        self._generation_started = max(self._generation_started, started)
        return True

    def _start_presence(self, item: _Preview, pause: int, version: int) -> asyncio.Task | None:
        read = self._presence_reads.setdefault(item.scope.session, _PresenceRead())
        now = self._clock()
        if read.task is None and now - read.started >= PRESENCE_INTERVAL:
            read.started = now
            read.task = self._track(self._observe_presence(item, pause, version, read))
        return read.task

    async def _observe_presence(
        self, item: _Preview, pause: int, version: int, read: _PresenceRead,
    ) -> None:
        try:
            async with asyncio.timeout(PRESENCE_INTERVAL):
                value = await self._presence(item.scope)
        except OBSERVATION_FAILURES:
            return
        finally:
            read.task = None
        if (
            version == self._generation_version and self._current(item, pause)
            and self._presence_reads.get(item.scope.session) is read and read.value != value
        ):
            read.value = value
            read.observed = read.started
            for entry in self._entries.values():
                if entry.scope.session == item.scope.session and entry.members is not None:
                    self._publish(entry)

    async def _read_pane(
        self, item: _Preview, pause: int, version: int, pane: str,
        fetch: Callable[[PreviewScope], Awaitable[dict]],
    ) -> None:
        try:
            result = await fetch(item.scope)
        except ClientError as error:
            result = {"state": error.code}
        except OBSERVATION_FAILURES:
            return
        if version != self._generation_version or not self._current(item, pause):
            return
        if (generation := result.get("_generation")) is not None:
            if generation != self._server_generation:
                self._adopt_generation(generation, item.last_started)
                return
            result = {key: value for key, value in result.items() if key != "_generation"}
        state = result.get("state")
        if state in ROOM_READ_DENIALS:
            self._remove(item, blocked=True)
            if self._denied is not None:
                self._denied(item.scope)
        elif state == "ready" and result != getattr(item, pane):
            setattr(item, pane, result)
            self._publish(item)

    async def close(self) -> None:
        self.reset()
        tasks = [*self._refreshes.values(), *self._observations]
        if self._supervisor is not None:
            tasks.append(self._supervisor)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
