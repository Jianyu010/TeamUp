"""Public room transport. Only the fold can return a command outcome."""

import asyncio
import sqlite3
from time import monotonic, time

from ._room_commands import KINDS
from .communication import FoldEvidence, ProviderError, TextMessage
from .fold import Fold, Row
from .ipc import ClientError


def unsupported():
    return ClientError("unsupported_capability", "No verified public room transport")


class PublicRoom:
    def __init__(self, provider, directory, evidence: FoldEvidence):
        self.provider = provider
        self.evidence = evidence
        self.fold = Fold(
            directory,
            "slack",
            evidence.tenant,
            evidence.channel,
            evidence.user,
            verified_order=evidence.verified,
            immutable=evidence.verified,
            settle=evidence.settle,
        )
        self.walk: asyncio.Task | None = None
        self.full_walk_at: float | None = None
        self.refreshed_at: float | None = None

    def check(self):
        if self.provider.fold_evidence() != self.evidence:
            raise unsupported()

    async def _walk(self, full=False):
        self.check()
        started = monotonic()
        due = self.full_walk_at is None or started - self.full_walk_at >= 86400
        anchor = None if full or due else self.fold.anchor()
        reached = anchor is None
        reached_start = False
        cursor = None
        seen: set[str] = set()
        rows: list[Row] = []
        while True:
            page = await self.provider.read_changes(cursor)
            if page.order != "contract_newest_first":
                raise ProviderError("history_gap")
            for change in page.changes:
                pos = change.ordered_at
                if (
                    change.conversation != self.evidence.channel
                    or type(pos) is not int
                    or (rows and rows[-1].position <= pos)
                ):
                    raise ProviderError("history_gap")
                sender = change.sender_user
                if (
                    not sender
                    or not sender.strip()
                    or change.system
                    or change.sender_team not in (None, self.evidence.tenant)
                ):
                    sender = None
                rows.append(
                    Row(pos, pos, sender, change.text, change.edited, change.thread)
                )
                if anchor is not None and pos <= anchor:
                    reached = True
            cursor = page.continuation
            if cursor is None:
                reached_start = True
                break
            if anchor is not None and reached:
                break
            if cursor in seen or not page.changes:
                raise ProviderError("history_gap")
            seen.add(cursor)
        if reached_start:
            full = True
        rows.reverse()
        self.check()
        # No ACL cutoff is used for public rooms. Private state is never disclosed.
        status = self.fold.refresh(
            rows,
            readers=(),
            snapshot_us=0,
            history_through_us=0,
            started=started,
            full=full,
        )
        if status == "full_walk":
            return await self._walk(full=True)
        if status == "ready" and not self.fold.unsettled():
            self.refreshed_at = time()
        if full and status == "ready":
            self.full_walk_at = started
        return started, rows

    async def refresh(self, *, since=None):
        """Join only a walk whose first page was requested after the cutoff."""
        if since is not None and self.walk and not self.walk.done():
            # A shared walk may be older than this caller's POST or settle deadline.
            prior = self.walk
            result = await asyncio.gather(asyncio.shield(prior), return_exceptions=True)
            # Equal clock ticks cannot prove that an already running walk
            # began after a POST. A new walk below is ordered by construction.
            if not isinstance(result[0], BaseException) and result[0][0] > since:
                return result[0]
        if self.walk is None or self.walk.done():
            self.walk = asyncio.create_task(self._walk())
            self.walk.add_done_callback(
                lambda t: None if t.cancelled() else t.exception()
            )
        try:
            return await asyncio.shield(self.walk)
        except ProviderError as exc:
            raise ClientError(exc.code, "Cannot refresh public room") from None

    async def sync(self, *, since=None):
        walk = await self.refresh(since=since)
        if self.fold.unsettled():
            deadline = monotonic() + self.evidence.settle
            while (remaining := deadline - monotonic()) > 0:
                await asyncio.sleep(remaining)
            walk = await self.refresh(since=deadline)
        return walk

    @staticmethod
    def result(receipt):
        if "result" in receipt:
            return receipt["result"]
        raise ClientError(
            receipt["error"], "Public room command failed", reason=receipt.get("reason")
        )

    async def execute(self, key, method, params, *, guard=None):
        prior = self.fold.pending_attempt(key)
        started, rows = await self.sync()
        room = self.fold.public_state()
        if params.get("room_id", room) != room:
            raise ClientError("not_found", "Unknown public room")
        if method == "get_board":
            return self.fold.public_state(key, read_board=True)
        if method == "list_rooms":
            return {"rooms": [{"room_id": room}] if room else []}
        self.check()
        if guard is not None:
            guard()
        reservation = self.fold.reserve(
            key, KINDS[method], params, prior=prior, started=started, rows=rows
        )
        if "wire" not in reservation:
            return self.result(reservation)
        op_id = reservation["op_id"]
        try:
            await self.provider.send_message(
                TextMessage(self.evidence.channel, op_id, reservation["wire"])
            )
        except ProviderError as exc:
            if (
                exc.code in {"not_sent", "rate_limited", "access_denied"}
                and reservation["attempt"] == 1
            ):
                self.fold.release_first(key, op_id)
                raise ClientError(exc.code, "Provider refused submission") from None
        finally:
            self.fold.attempt_ended(key, op_id, reservation["attempt"])
        try:
            await self.sync(since=monotonic())
        except ClientError:
            raise ClientError("outcome_unknown", "Cannot confirm delivery") from None
        return self.result(self.fold.outcome(key, op_id, KINDS[method], params))


_DIRECTORY_SECONDS = 10.0


class PublicDirectory:
    """Configured channels only. No room mapping survives independently of the fold."""

    def __init__(self, provider, directory):
        self.primary = provider.channel
        self.bindings = {p.channel: p for p in (provider, *provider.additional)}
        self.directory = directory
        self.rooms: dict[str, PublicRoom] = {}
        self.reading: tuple[str, asyncio.Task] | None = None
        self.lock = asyncio.Lock()
        # Never attempted first, followed by attempts from oldest to newest.
        self.walk_order = list(self.bindings)

    def bind(self, channel):
        provider = self.bindings[channel]
        proof = provider.fold_evidence()
        primary = self.bindings[self.primary].fold_evidence()
        if not proof.verified or (proof.channel, proof.tenant, proof.user) != (
            channel,
            primary.tenant,
            primary.user,
        ):
            raise unsupported()
        if channel not in self.rooms:
            # Keep the legacy profile root exclusive to the fixed primary.
            location = self.directory
            if channel != self.primary:
                location = location / "additional"
                location.mkdir(mode=0o700, exist_ok=True)
            self.rooms[channel] = PublicRoom(provider, location, proof)
        room = self.rooms[channel]
        room.check()
        return room

    @property
    def evidence(self):
        return self.bindings[self.primary].fold_evidence()

    async def execute(self, key, method, params):
        if method in {"list_rooms", "list_joinable_rooms"}:
            return await self.listing(key, method, params)
        room = self.target(params.get("room_id"))
        return await room.execute(key, method, params)

    def target(self, room_id):
        if room_id is None:
            try:
                return self.bind(self.primary)
            except (sqlite3.Error, OSError, ValueError):
                raise ClientError("unavailable", "Cannot open primary room") from None
        matches = []
        missing_proof = unreadable = False
        for channel in self.bindings:
            try:
                room = self.bind(channel)
                if room.fold.public_state() == room_id:
                    matches.append(room)
            except ClientError as exc:
                if exc.code == "unsupported_capability":
                    missing_proof = True
                else:
                    unreadable = True
            except (sqlite3.Error, OSError, ValueError):
                unreadable = True
        if len(matches) == 1:
            return matches[0]
        if matches or unreadable:
            raise ClientError("unavailable", "Cannot resolve a unique public room")
        if missing_proof:
            raise unsupported()
        raise ClientError("not_found", "No such room in this profile")

    async def _discover(self, errors):
        # A slow read retains its place and its result (including rate limiting)
        # across IPC calls. Never dispatch the next channel after the deadline.
        deadline = monotonic() + _DIRECTORY_SECONDS
        if self.lock.locked():
            return
        async with self.lock:
            channels = self.walk_order.copy()
            if self.reading:
                channels.remove(self.reading[0])
                channels.insert(0, self.reading[0])
            for channel in channels:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                try:
                    if not self.reading:
                        room = self.bind(channel)
                        if room.fold.public_state() is not None:
                            continue
                        # Rotate before dispatch, even when a later page hits 429.
                        self.walk_order.remove(channel)
                        self.walk_order.append(channel)
                        task = asyncio.create_task(room.sync())
                        task.add_done_callback(
                            lambda t: None if t.cancelled() else t.exception()
                        )
                        self.reading = channel, task
                    _, task = self.reading
                    done, _ = await asyncio.wait([task], timeout=remaining)
                    if not done:
                        break
                    self.reading = None
                    task.result()
                except (sqlite3.Error, OSError, ValueError):
                    errors[channel] = "unavailable"
                except ClientError as exc:
                    errors[channel] = exc.code
                    if exc.code == "rate_limited":
                        break

    async def listing(self, key, method, params):
        directory = method == "list_joinable_rooms"
        errors: dict[str, str] = {}
        if directory:
            await self._discover(errors)
        rooms = []
        channels = []
        for channel in self.bindings:
            try:
                room = self.bind(channel)
                identifier, joined = room.fold.public_membership(key)
                if identifier:
                    if joined != directory:
                        rooms.append({"room_id": identifier, "channel": channel})
                    continue
                state = "no_room" if room.full_walk_at is not None else "unread"
                if self.reading and channel == self.reading[0]:
                    state = "reading"
            except (ClientError, sqlite3.Error, OSError, ValueError):
                state = "unavailable"
            if channel in errors:
                state = (
                    "rate_limited"
                    if errors[channel] == "rate_limited"
                    else "unavailable"
                )
            channels.append({"channel": channel, "state": state})
        if not directory:
            return {"rooms": rooms}
        rooms = sorted(
            (row for row in rooms if row["room_id"] > params.get("after", "")),
            key=lambda row: row["room_id"],
        )
        limit = params.get("limit", 100)
        return {
            "rooms": rooms[:limit],
            "next_after": rooms[limit - 1]["room_id"] if len(rooms) > limit else None,
            "channels": channels,
        }
