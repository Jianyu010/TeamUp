"""Public room transport. Only the fold can return a command outcome."""

import asyncio
from time import monotonic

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

    async def execute(self, key, method, params):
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
