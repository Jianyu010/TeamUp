"""Member-scoped message delivery queue, rebinding hold barrier, and wake dispatch.

This module owns unprocessed mention/room-notice queueing, the rebinding
hold-and-verification gate, per-session `max_in_flight = 1` tracking for
queue-mode harnesses, eligibility rechecks, desktop announcements, and
one-shot displaced-binding notifications. It never imports `_bindings` or
`_coordinator`; it interacts with binding state solely through `BindingView`
and `BindingTransition` in `_binding_types`.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakValueDictionary

from ._binding_types import (
    BindingTransition,
    BindingView,
    DispatchKey,
    DisplacedNotice,
    Lease,
    WakeTarget,
)
from ._catch_up import Contact, select_rooms
from ._desktop import PREVIEW_LIMIT, TITLE_LIMIT, clean
from ._hidden_rooms import hidden_ids
from ._notices import DispatchSlot
from ._protocol import is_integer, is_string, is_uuid, wake_event_from_key
from ._room_control_notices import (
    GRANT_ONLY_KINDS,
    LEADER_KINDS,
    OBSOLETE_CODES,
    ROLE_GRANT_KINDS,
    leadership_notice_is_current,
    wake_text,
    wakes_harness,
)
from ._upstream import unavailable
from ._wake_batch import MAX_MENTIONS, BatchBuilder, WakeBatch, WakeMention
from ._wake_prompt import (
    displaced_prompt,
    dm_prompt,
    reconciliation_prompt,
    wake_prompt,
)
from .ipc import ClientError
from .wake_driver import (
    BatchWakeDriver,
    EditableBatchWakeDriver,
    OneShotBatchWakeDriver,
    QueueInspector,
    TrackedWakeDriver,
    TurnInspector,
    WakeDriver,
    WakeObservation,
    wake_input_digest,
)

if TYPE_CHECKING:
    from ._binding_types import DeliverySession

ONE_SHOT_COALESCE_SECONDS = 1.25
LOOKUP_TIMEOUT = 2
CAPABILITY_TIMEOUT = 2
DEFAULT_PRESENCE_INTERVAL = 15
ROOM_NAME_RETRY_DELAY = 5
IN_FLIGHT_POLL_SECONDS = 0.5
WAKE_UNCONFIRMED_SECONDS = 60
# A turn can leave the queue shortly before it becomes visible in thread history.
EARLIER_REVISION_CONFIRM_SECONDS = 5
# Polls back off to 8 seconds. A longer silence means the computer or Client paused, and
# some platforms count that time on the monotonic clock.
EARLIER_REVISION_MAX_GAP_SECONDS = 30
DELIVERY_POLL_WINDOW = 600
DELIVERY_POLL_INSTRUCTION = (
    "Until the deadline, check teamup_binding_status before each poll. Stop if the check "
    "fails, the binding or permissions change, or wake_delivery.poll disappears. "
    "Page teamup_notifications normally, deduplicate by event ID and respect DM consent. "
    "Arrivals are inbox-only. Never reconnect, resend or reset a dispatch to confirm it."
)
_WAKE_ACTIONS = {
    "earlier_binding": "This chat is blocked by an earlier binding. Use the current chat and contact support.",
    "queue_pending": "Codex still has queued work. Ask the owner to inspect the queue in the original chat and wait for intended work to finish.",
    "queue_unknown": "The queue could not be verified. Ask the owner to check the Codex connection and refresh status.",
    "revision_uncertain": "TeamUp cannot bound the affected mentions. Keep the chat blocked and contact support.",
    "handling_pending": "Mention completion is unconfirmed. Ask the owner to check room access and review outstanding work.",
    "turn_uncertain": "TeamUp cannot tell whether the turn ended. Ask the owner to check all copies of the chat.",
}
_RELEASE_OFF = " Owner release is disabled, so contact support if the chat remains blocked."
DEFAULT_REBIND_HOLD_SECONDS = 0.05
BOARD_TEXT = partial(is_string, limit=8_000)
ROLE = partial(is_string, limit=200)


@dataclass
class _ReleaseReview:
    owner: str
    target: WakeTarget
    slot: DispatchSlot
    expires: float
    generation: int
    handled: tuple[bool, ...] = ()


@dataclass
class _ConcurrentHandling:
    """Handling receipts observed while the Server's unprocessed page was in transit."""

    completed: set[int] = field(default_factory=set)
    replies: dict[tuple[int, str], int] = field(default_factory=dict)

    def covers(self, event_id: int, room_id: str, source_message: int) -> bool:
        return (
            event_id in self.completed
            or self.replies.get((event_id, room_id), 0) > source_message
        )


def _observed_revision(slot: DispatchSlot, observation: WakeObservation) -> str | None:
    digests = (observation.digest, observation.digest_without_final_lf)
    confirmed = slot.confirmed is not None and slot.confirmed[1] in digests
    candidate = slot.candidate is not None and slot.candidate[1] in digests
    earlier = sum(manifest[1] in digests for manifest in slot.earlier)
    if confirmed + candidate + earlier != 1:
        return None
    if earlier:
        return "earlier"
    if confirmed:
        return "confirmed"
    # A reservation can persist before the process ever calls the harness.
    initial_write = slot.confirmed is None and slot.phase in ("submitting", "in_flight")
    return "candidate" if initial_write or slot.candidate_writing else None


def _valid_capabilities(caps: object) -> bool:
    if not isinstance(caps, dict):
        return False
    flags = ("reachability_held", "wake_settlement", "message_chat_marks")
    if any(key in caps and not isinstance(caps[key], bool) for key in flags):
        return False
    # A complete legacy envelope can omit the optional flags. A response
    # containing only the explicit flags also answers the question.
    if "version" in caps or "server_generation" in caps:
        return is_integer(caps.get("version"), 1, 1) and is_string(caps.get("server_generation"), 1024)
    return any(key in caps for key in flags)


@dataclass
class _WakeSupport:
    """One answer for wake extensions and chat marks, scoped to a binding on one connection."""

    target: WakeTarget
    known: bool = False
    held: bool = False
    chat_marks: bool = False
    settlement: bool = False
    verified: bool = False
    reading: bool = False
    retry_at: float = 0.0

    def matches(self, current: WakeTarget | None) -> bool:
        old = self.target
        return (current is not None and old.scope == current.scope
                and old.revision == current.revision and old.binding_epoch == current.binding_epoch
                and old.member_id == current.member_id and old.member_token == current.member_token)


class DeliveryManager:
    """Authoritative Client owner of notice queues, in-flight wake tracking, and dispatch."""

    def __init__(
        self,
        binding_view: BindingView,
        upstream: Any,
        notices: Any,
        notice_output: Any,
        notifier: Any,
        drivers: dict[str, WakeDriver],
        *,
        transport_ready: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        rebind_hold_seconds: float = DEFAULT_REBIND_HOLD_SECONDS,
    ):
        self._bindings = binding_view
        self._upstream = upstream
        self._notices = notices
        self._notice_output = notice_output
        self._notifier = notifier
        self._drivers = drivers
        self._transport_ready = transport_ready
        self._clock = clock
        self._monotonic = monotonic
        self._rebind_hold_seconds = rebind_hold_seconds
        self._scope_owners: dict[str, tuple[tuple[str, str], int]] = {}
        self._held_scopes: dict[str, int] = {}
        self._hold_until: dict[str, float] = {}
        self._synced_epochs: dict[str, int] = {}
        self.capability_retry_interval: float = DEFAULT_PRESENCE_INTERVAL
        self._support: dict[tuple[str, str], _WakeSupport] = {}
        self._sending_notices: set[tuple[str, int]] = set()
        self._connecting: dict[tuple[str, str], asyncio.Event] = {}
        self._requeue_keys: dict[str, tuple] = {}
        self._sync_generation: dict[str, object] = {}
        self._page_handling: dict[str, _ConcurrentHandling] = {}
        self._contacts: dict[str, Contact] = {}
        self._name_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._room_retries: dict[str, dict[str, float]] = {}
        self._dispatch_locks: WeakValueDictionary[DispatchKey, asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._release_reviews: dict[DispatchKey, tuple[str, _ReleaseReview]] = {}
        self._release_generation = 0
        self._queue_evidence: dict[DispatchKey, tuple[DispatchSlot, str]] = {}
        self._handling_failures: dict[DispatchKey, DispatchSlot] = {}
        self._batch_checks: dict[DispatchKey, tuple[tuple[str, int, tuple[int, ...]], float]] = {}
        # The match, first and latest observation of a failed turn or earlier revision.
        self._terminal_matches: dict[
            DispatchKey, tuple[tuple[str, int, str, str | None, str | None], float, float]
        ] = {}
        self._sync_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._background_tasks: set[asyncio.Task] = set()

    async def close(self) -> None:
        tasks = tuple(self._background_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for scope, (identity, epoch) in tuple(self._scope_owners.items()):
            self.forget_session(identity, scope, epoch)

    def _remember_owner(
        self, scope: str, identity: tuple[str, str], epoch: int
    ) -> None:
        previous = self._scope_owners.get(scope)
        if previous is None or previous[1] <= epoch:
            self._scope_owners[scope] = identity, epoch

    def forget_session(self, identity: tuple[str, str], scope: str, epoch: int) -> None:
        """Drop detached session caches while preserving an already active successor."""
        owner = self._scope_owners.get(scope)
        if owner is not None and (owner[0] != identity or owner[1] > epoch):
            return
        for key, (slot, _) in tuple(self._queue_evidence.items()):
            if slot.scope == scope:
                self._queue_evidence.pop(key)
                self._handling_failures.pop(key, None)
        for key, (_, review) in tuple(self._release_reviews.items()):
            if review.target.scope == scope:
                self._release_reviews.pop(key)
        support = self._support.get(identity)
        if support and (support.target.scope, support.target.binding_epoch) == (scope, epoch):
            self._support.pop(identity)
        self._scope_owners.pop(scope, None)
        self._held_scopes.pop(scope, None)
        self._hold_until.pop(scope, None)
        self._synced_epochs.pop(scope, None)
        self._sync_generation.pop(scope, None)
        self._contacts.pop(scope, None)
        self._room_retries.pop(scope, None)
        # Weak lock registries keep an active lock shared with all of its waiters.
        # The lock disappears after its last user exits, even across a transfer.

    def on_binding_transition(self, transition: BindingTransition) -> None:
        scope, epoch = transition.scope, transition.binding_epoch
        if transition.identity is not None:
            previous = self._scope_owners.get(scope)
            if (
                previous is not None
                and epoch < previous[1]
                and transition.kind in ("hold", "verified", "wake_changed")
            ):
                return
            if transition.kind in ("released", "displaced"):
                self.forget_session(transition.identity, scope, epoch)
            elif transition.kind in ("hold", "verified"):
                self._remember_owner(scope, transition.identity, epoch)
        if transition.kind in ("hold", "released", "displaced") and transition.previous_lease:
            self._terminal_matches.pop(transition.previous_lease.dispatch_key, None)
        if transition.kind == "hold":
            if transition.previous_lease is not None:
                self._release_reviews.pop(transition.previous_lease.dispatch_key, None)
            self._held_scopes[scope] = max(epoch, self._held_scopes.get(scope, 0))
        elif transition.kind == "wake_changed":
            self._invalidate_sync(scope)
        elif transition.kind == "verified" and epoch >= self._held_scopes.get(scope, 0):
            self._held_scopes.pop(scope, None)
            self._invalidate_sync(scope)
            if self._rebind_hold_seconds > 0:
                self._hold_until[scope] = time.monotonic() + self._rebind_hold_seconds
        elif transition.kind == "displaced" and transition.displaced is not None:
            task = asyncio.create_task(
                self._deliver_displaced(transition.displaced, epoch)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    def _target(self, session: DeliverySession) -> WakeTarget:
        target = self._bindings.wake_target(session.identity)
        if target is None:
            self._bindings.require_session_binding(session.identity)
            raise unavailable()
        self._remember_owner(target.scope, target.identity, target.binding_epoch)
        return target

    def _requeue_denied(self, session: DeliverySession, scope: str, epoch: int) -> None:
        """Replay denied mentions only when the wake policy may have changed.

        A mention recorded `not_allowed` was checked against the current policy, so
        the backlog needs another scan only after the policy key changes.
        """
        key = (epoch, self._bindings.wake_policy_key(session.identity))
        if self._requeue_keys.get(scope) == key:
            return
        self._notices.requeue_not_allowed(
            scope, epoch, partial(self._bindings.wake_allowed, session.identity)
        )
        self._requeue_keys[scope] = key

    def _invalidate_sync(self, scope: str) -> None:
        self._synced_epochs.pop(scope, None)
        self._sync_generation[scope] = object()

    def wake_policy_changed(self, session: DeliverySession) -> None:
        target = self._bindings.wake_target(session.identity)
        if target is not None:
            if target.lease is not None:
                self._batch_checks.pop(target.lease.dispatch_key, None)
            self._invalidate_sync(target.scope)
            session.harness_changed.set()

    def contact_for(self, scope: str) -> Contact:
        contact = self._contacts.get(scope)
        if contact is None:
            contact = self._contacts[scope] = Contact(
                last_contact=self._notices.last_contact(scope)
            )
        return contact

    async def prepare_unbind(self, target: WakeTarget) -> None:
        """Drain an ongoing submission and retract only this binding's exact queued input."""
        self._held_scopes[target.scope] = target.binding_epoch
        lease = target.lease
        if lease is None:
            return
        async with self._dispatch_locks.setdefault(lease.dispatch_key, asyncio.Lock()):
            slot = self._notices.dispatch_slot(lease.dispatch_key)
            if slot is not None and (slot.scope, slot.epoch) == (
                target.scope,
                target.binding_epoch,
            ):
                # The Server still records this attempt as ambiguous if the old
                # harness is unavailable. A dead incumbent cannot veto takeover.
                with suppress(ClientError, OSError, TimeoutError):
                    await self._reconcile_slot(target, slot, retract=True)

    async def _deliver_displaced(
        self, displaced: DisplacedNotice, new_epoch: int
    ) -> None:
        self._notice_output.emit(
            {
                "kind": "binding_displaced",
                "member_id": displaced.member_id,
                "displaced_by_harness": displaced.displaced_by_harness,
                "displaced_by_session_key": displaced.displaced_by_session_key,
            }
        )
        lease = displaced.lease
        if lease is None:
            return
        driver = self._drivers.get(lease.kind)
        if driver is None:
            return
        if getattr(driver, "delivery_mode", "steer") == "queue":
            async with self._dispatch_locks.setdefault(lease.dispatch_key, asyncio.Lock()):
                slot = self._notices.dispatch_slot(lease.dispatch_key)
                if slot and slot.scope == displaced.scope and slot.epoch < new_epoch:
                    # The successor already revoked the old credential. Retract at
                    # the harness only, without touching the successor's Server slot.
                    with suppress(OSError, ClientError, TimeoutError):
                        if slot.kind == "mention-batch":
                            await self._retract_displaced_batch(driver, lease, slot)
                        else:
                            outcome = await self._inspect_single_slot(
                                driver, lease.address, slot, retract=True
                            )
                            if outcome in ("retracted", "completed"):
                                state = (
                                    "waiting" if outcome == "retracted" else "submitted"
                                )
                                self._notices.clear_dispatch_slot(
                                    lease.dispatch_key, slot, state
                                )
            driver = getattr(driver, "submit_notice", None)
            if driver is None:
                return
        prompt = displaced_prompt(
            displaced.member_name,
            displaced.member_id,
            displaced.displaced_by_harness,
            displaced.displaced_by_session_key,
            cooldown_remaining_seconds=displaced.cooldown_remaining_seconds,
        )
        with suppress(Exception):
            await driver(lease.address, lease.token, prompt)

    async def _retract_displaced_batch(
        self, driver: WakeDriver, lease: Lease, slot: DispatchSlot
    ) -> None:
        inspector = getattr(driver, "inspect_batch", None)
        if inspector is None:
            return
        observation = await inspector(
            lease.address, slot.marker, slot.submission_id, retract=True
        )
        dispatch_key = lease.dispatch_key
        self._batch_checks.pop(dispatch_key, None)
        self._terminal_matches.pop(dispatch_key, None)
        if observation.status == "retracted":
            self._notices.clear_dispatch_slot(dispatch_key, slot, "waiting")
        elif observation.status == "completed":
            revision = _observed_revision(slot, observation)
            if revision == "candidate":
                slot = self._notices.confirm_batch(dispatch_key, slot, "submitted")
            # One observation cannot settle an earlier revision. The thread's next
            # binding reconciles the slot that stays behind.
            if revision in ("confirmed", "candidate") and slot is not None:
                self._notices.clear_dispatch_slot(dispatch_key, slot, "submitted")

    async def deliver_departure(
        self, session: DeliverySession, room_id: str, event_id: int
    ) -> None:
        target = self._bindings.wake_target(session.identity)
        if (
            target is None
            or not session.identity_ready.is_set()
            or target.lease is None
        ):
            return
        driver = self._drivers.get(target.lease.kind)
        if driver is None:
            return
        # The owner authorized a single, best-effort status message. An
        # occupied thread keeps the typed notice in its local notifications.
        text = f"TeamUp: Your owner removed this session from room {room_id}."
        await self._submit(
            target, driver, "departure", event_id, text, permitted=lambda: True
        )

    def note_session_activity(
        self,
        session: DeliverySession,
        method: str,
        params: dict,
        result: dict | None = None,
    ) -> None:
        """Only a committed reply in the original room proves handling."""
        if method == "send_message" and isinstance(result, dict):
            key = result.get("client_message_id")
            room = result.get("room_id")
            reply_id = result.get("message_id")
            event_id = wake_event_from_key(key)
            if (
                event_id is not None
                and type(reply_id) is int
                and 1 <= reply_id <= 2**63 - 1
                and key == params.get("client_message_id")
                and isinstance(room, str)
                and is_uuid(room)
                and room == params.get("room_id")
            ):
                scope = self._target(session).scope
                self._notices.mark_wake_reply(
                    scope, event_id, room_id=room, reply_id=reply_id
                )
                handling = self._page_handling.get(scope)
                if handling is not None:
                    reply_key = (event_id, room)
                    handling.replies[reply_key] = max(
                        reply_id, handling.replies.get(reply_key, 0)
                    )
                session.harness_changed.set()
        elif method == "send_dm" and isinstance(result, dict):
            event_id = wake_event_from_key(result.get("client_message_id"))
            dm_id, reply_id = result.get("dm_id"), result.get("message_id")
            if (
                event_id is not None
                and params.get("client_message_id") == result.get("client_message_id")
                and dm_id == params.get("dm_id")
                and is_uuid(dm_id)
                and is_integer(reply_id, 1, 2**63 - 1)
            ):
                target = self._target(session)
                self._notices.note_dm_reply(
                    target.scope, target.binding_epoch, event_id, dm_id, reply_id
                )
                session.harness_changed.set()
        elif method == "turn_settled":
            session.harness_changed.set()
        elif method in ("ack_board", "join_room"):
            # A previous recovery scan could only include rooms readable at the time.
            self._invalidate_sync(self._target(session).scope)
            session.harness_changed.set()

    async def readable_arrivals(self, session: DeliverySession, *, unread_only=False) -> set[tuple[str, str]]:
        """Authorize generation-bound notices from one fresh, complete membership list."""
        target = self._target(session)
        generations = self._notices.arrival_generations(target.scope, unread_only=unread_only)
        if not generations:
            return set()
        try:
            async with asyncio.timeout(LOOKUP_TIMEOUT):
                result = await self._upstream.request(
                    "GET", "/rooms", target.member_token, query={"include_membership": "true"}
                )
        except (ClientError, OSError, TimeoutError):
            self._bindings.require_session_binding(session.identity, target.revision)
            return set()
        self._bindings.require_session_binding(session.identity, target.revision)
        if not isinstance(result, dict) or not isinstance(result.get("rooms"), list):
            return set()
        rooms = result["rooms"]
        current = set()
        seen_rooms = set()
        allowed = set()
        for room in rooms:
            if not isinstance(room, dict) or not is_uuid(room.get("room_id")):
                return set()
            generation = room.get("membership_id")
            if (
                not isinstance(generation, str) or not re.fullmatch("[a-f0-9]{32}", generation)
                or room["room_id"] in seen_rooms
            ):
                return set()
            seen_rooms.add(room["room_id"])
            membership = (room["room_id"], generation)
            current.add(membership)
            version = room.get("current_board_version")
            ack = room.get("acked_board_version")
            if (
                membership in generations and room.get("arrival_readable") is True
                and is_integer(version, 1) and type(ack) is int and ack == version
            ):
                allowed.add(membership)
        self._notices.discard_arrivals(target.scope, generations - current)
        return allowed

    def read_notifications(
        self,
        session: DeliverySession,
        after: int,
        limit: int,
        *,
        codex_thread: str | None = None,
        rooms: frozenset[str] | None = None,
        arrivals=(),
    ) -> dict:
        """One page of the session's notices.

        ``rooms`` is the owner's room allowlist while the session polls instead of
        being woken (mcp-client-v1.md#polling-when-wake-cannot-reach-the-harness): room
        notices outside it are withheld, not returned and not marked read.
        """
        target = self._target(session)
        opts = {} if self._bindings.secure_private else {"include_dms": False}
        if rooms is None:
            notices = self._notices.page(target.scope, after, limit, arrivals=arrivals, **opts)
        else:
            # Filtered in the store query, so excluded notices never crowd out allowed ones.
            notices = self._notices.page(target.scope, after, limit, rooms=rooms, arrivals=arrivals, **opts)
            if notices:
                # Withheld notices the reader's cursor now passes stay readable later.
                self._notices.withhold_outside(
                    target.scope, after, notices[-1]["event_id"], rooms
                )
        self._notices.mark_delivered(
            target.scope, [n["event_id"] for n in notices], after
        )
        controls = [
            n["event_id"]
            for n in notices
            if n.get("kind") in ("room_left", "dm") or wakes_harness(n.get("kind"))
        ]
        if controls and codex_thread is not None:
            self._notices.note_control_read(
                target.scope, target.binding_epoch, codex_thread, controls
            )
            session.harness_changed.set()
        return {"notifications": notices}

    def _record_completion(self, scope: str, event_id: int) -> None:
        self._notices.mark_handled(scope, event_id)
        handling = self._page_handling.get(scope)
        if handling is not None:
            handling.completed.add(event_id)

    async def complete_mentions(
        self, session: DeliverySession, event_ids: list[int]
    ) -> None:
        """Preserve the Server's idempotent result even if an earlier response was lost."""
        self._bindings.require_session_binding(session.identity)
        target = self._target(session)
        token, scope, revision = target.member_token, target.scope, target.revision
        for event_id in dict.fromkeys(event_ids):
            self._bindings.require_session_binding(session.identity, revision)
            receipt = await self._upstream.request(
                "POST", f"/inbox/{event_id}/complete", token
            )
            if not isinstance(receipt, dict) or type(receipt.get("event_id")) is not int or receipt["event_id"] != event_id:
                raise unavailable()
            self._record_completion(scope, event_id)
            session.harness_changed.set()

    def unread_status(self, scope: str, arrivals=()) -> dict:
        counts = {"unread_mentions": self._notices.unread(scope)}
        if self._bindings.secure_private and (dms := self._notices.unread_dms(scope)):
            counts["unread_dms"] = dms
        if departures := self._notices.unread_departures(scope):
            counts["unread_room_departures"] = departures
        room_notices = self._notices.unread_room_notices(scope)
        if arrivals:
            room_notices += self._notices.unread_arrivals(scope, arrivals)
        if room_notices:
            counts["unread_room_notices"] = room_notices
        return counts

    def enqueue_mention(
        self, session: DeliverySession, notice: dict, preview: str
    ) -> bool:
        target = self._target(session)
        if not self._notices.record(
            target.scope, notice, preview, epoch=target.binding_epoch
        ):
            return False
        self._notice_output.emit(notice)
        session.notices_changed.set()
        session.harness_changed.set()
        return True

    def enqueue_dm(self, session: DeliverySession, notice: dict) -> None:
        target = self._target(session)
        allowed = self._bindings.dm_allowed(target.identity, notice)
        if self._notices.record(
            target.scope, notice, epoch=target.binding_epoch, deliver_dm=allowed
        ):
            self._notice_output.emit(notice)
            if allowed:
                session.notices_changed.set()
                session.harness_changed.set()

    def enqueue_room_notice(self, session: DeliverySession, notice: dict) -> bool:
        if notice["kind"] in ROLE_GRANT_KINDS:
            # Granted at most once per notice, even if a failed ack delivers it again.
            self._bindings.grant_room_wake(session.identity, notice["room_id"], notice["event_id"])
            if notice["kind"] in GRANT_ONLY_KINDS:
                return False
        if not self._notices.record_room_notice(self._target(session).scope, notice):
            return False
        self._notice_output.emit(
            {key: value for key, value in notice.items() if key != "text"}
        )
        session.harness_changed.set()
        return True

    def has_queue_driver(self) -> bool:
        # A harness can identify itself after the inbox stream has opened.
        return any(getattr(driver, "delivery_mode", None) == "queue" for driver in self._drivers.values())

    def connecting(self, session: DeliverySession) -> asyncio.Event:
        self._support.pop(session.identity, None)
        previous = self._connecting.get(session.identity)
        ready = self._connecting[session.identity] = asyncio.Event()
        if previous is not None:
            previous.set()  # Wake old waiters so they can follow the replacement.
        return ready

    def disconnected(self, session: DeliverySession, connection: asyncio.Event | None = None) -> None:
        # A cancelled watcher may finish after its replacement has started.
        if connection is not None and self._connecting.get(session.identity) is not connection:
            return
        self._support.pop(session.identity, None)
        if waiting := self._connecting.pop(session.identity, None):
            waiting.set()

    def _support_for(self, target: WakeTarget) -> _WakeSupport:
        support = self._support.get(target.identity)
        if support is None or not support.matches(target):
            support = self._support[target.identity] = _WakeSupport(target)
        return support

    def _current_support(self, support: _WakeSupport) -> bool:
        identity = support.target.identity
        return self._support.get(identity) is support and support.matches(self._bindings.wake_target(identity))

    async def _read_support(self, support: _WakeSupport) -> None:
        if support.known or support.reading or self._monotonic() < support.retry_at:
            return
        target = support.target
        support.reading = True
        try:
            self._bindings.require_session_binding(target.identity, target.revision)
            try:
                async with asyncio.timeout(CAPABILITY_TIMEOUT):
                    caps = await self._upstream.request("GET", "/sync/capabilities", target.member_token)
            except ClientError as exc:
                if exc.code != "not_found":
                    return
                caps = {}
            else:
                if not _valid_capabilities(caps):
                    return
            self._bindings.require_session_binding(target.identity, target.revision)
            if not self._current_support(support):
                return
            support.chat_marks = caps.get("message_chat_marks") is True
            if self.has_queue_driver():
                support.held = caps.get("reachability_held") is True
                support.settlement = caps.get("wake_settlement") is True
            support.known = True
        except (ClientError, OSError):
            return
        finally:
            support.reading = False
            if not support.known:
                support.retry_at = self._monotonic() + self.capability_retry_interval

    async def negotiate(
        self, session: DeliverySession, ready: asyncio.Event, epoch: int | None,
        report_marks: Callable[[bool], None] | None = None,
    ) -> None:
        """Only the first attempt gates the initial inbox handout."""
        try:
            if not self.has_queue_driver():
                ready.set()  # A mark-only probe never gates an inbox read.
                if report_marks is None:
                    return
            target = self._bindings.wake_target(session.identity)
            if target is None or self._connecting.get(session.identity) is not ready:
                return
            support = self._support_for(target)
            support.verified = is_integer(epoch, 1) and epoch == target.binding_epoch
            while self._current_support(support):
                await self._read_support(support)
                ready.set()
                if not self._current_support(support):
                    return
                if support.known:
                    if report_marks is not None:
                        report_marks(support.chat_marks)
                    return
                await asyncio.sleep(max(0, support.retry_at - self._monotonic()))
        finally:
            ready.set()

    def supports_held(self, session: DeliverySession) -> bool:
        support = self._support.get(session.identity)
        return bool(support and support.held and support.matches(self._bindings.wake_target(session.identity)))

    async def ensure_held(self, session: DeliverySession) -> None:
        # A standalone presence publisher may have no stream to negotiate for it.
        if session.identity not in self._connecting and self.has_queue_driver():
            target = self._bindings.wake_target(session.identity)
            if target is not None:
                await self._read_support(self._support_for(target))

    async def _ensure_settlement(self, session: DeliverySession, target: WakeTarget, profile=None) -> None:
        if session.identity in self._connecting or not self.has_queue_driver():
            return
        support = self._support_for(target)
        if support.reading or self._monotonic() < support.retry_at:
            return
        if support.known and (support.verified or not support.settlement):
            return
        if profile is None:
            profile = await self._bindings.verify_session_member(session.identity)
        if (profile.get("wake_settlement") is not True or profile.get("binding_epoch") != target.binding_epoch
                or not self._current_support(support)):
            return
        support.verified = True
        await self._read_support(support)

    def _supports_settlement(self, target: WakeTarget) -> bool:
        support = self._support.get(target.identity)
        return bool(support and support.matches(target) and support.verified and support.settlement)

    def inbox_options(self, session: DeliverySession) -> dict[str, str]:
        target = self._target(session)
        if target.member_id and self._supports_settlement(target):
            kind = target.lease.kind if target.lease else target.session_kind
            driver = self._drivers.get(kind) if kind else None
            if getattr(driver, "delivery_mode", None) == "queue":
                return {"wake_settlement": "true"}
        return {}

    async def sync_notifications(self, session: DeliverySession) -> None:
        # The first handout must not race the negotiation of reservation support.
        while (connecting := self._connecting.get(session.identity)) is not None and not connecting.is_set():
            await connecting.wait()
        # An initial binding uses the ordinary inbox. At every later epoch the
        # Server is the only source for which old, acknowledged pings still need work.
        target = self._target(session)
        scope, epoch = target.scope, target.binding_epoch
        if epoch <= 1 or self._synced_epochs.get(scope) == epoch:
            return
        async with self._sync_locks.setdefault(scope, asyncio.Lock()):
            if self._synced_epochs.get(scope) == epoch:
                return
            await self._ensure_settlement(session, target)
            first = self._notices.first_recovery(scope, epoch)
            # Only this scan's decisions can be committed with its final page.
            provisional: dict[int, str | None] = {}
            token, revision = target.member_token, target.revision
            generation = self._sync_generation.setdefault(scope, object())
            after, limit = 0, 100
            while True:
                self._bindings.require_session_binding(session.identity, revision)
                handling = _ConcurrentHandling()
                self._page_handling[scope] = handling
                try:
                    page = await self._upstream.request(
                        "GET",
                        "/inbox",
                        token,
                        query={
                            "after": after,
                            "limit": limit,
                            "kinds": "mention",
                            "unprocessed": "true",
                            **self.inbox_options(session),
                        },
                    )
                finally:
                    del self._page_handling[scope]
                self._bindings.require_session_binding(session.identity, revision)
                events = page.get("events")
                if not isinstance(events, list) or len(events) > limit:
                    raise unavailable()
                for event in events:
                    if not (
                        isinstance(event, dict)
                        and event.get("kind") == "mention"
                        and is_integer(event.get("event_id"), after + 1, 2**63 - 1)
                    ):
                        raise unavailable()
                    after = event["event_id"]
                    message = event.get("message")
                    if not (
                        isinstance(message, dict)
                        and is_uuid(message.get("room_id"))
                        and is_uuid(message.get("sender_member_id"))
                        and is_integer(message.get("message_id"), 1, 2**63 - 1)
                    ):
                        raise unavailable()
                    if handling.covers(
                        after, message["room_id"], message["message_id"]
                    ):
                        continue
                    notice = {
                        "event_id": after,
                        "room_id": message["room_id"],
                        "message_id": message["message_id"],
                        "sender_member_id": message["sender_member_id"],
                    }
                    text = message.get("text")
                    preview = clean(text, PREVIEW_LIMIT) if BOARD_TEXT(text) else ""
                    mark = event.get("wake_taken")
                    decision = "taken" if mark is True else None if mark is False else "unknown"
                    if first:
                        provisional[after] = decision
                    arrived, dispatch_changed = self._notices.recover_mention(
                        scope,
                        notice,
                        preview,
                        epoch,
                        event.get("wake_ambiguous") is True,
                        recovery=decision,
                        provisional=first,
                        wake_allowed=self._bindings.wake_allowed(
                            session.identity, notice
                        ),
                    )
                    if arrived:
                        self._notice_output.emit(notice)
                        session.notices_changed.set()
                    if dispatch_changed:
                        session.harness_changed.set()
                if len(events) < limit:
                    if self._sync_generation.get(scope) is not generation:
                        raise unavailable()
                    if first:
                        self._notices.finish_recovery(scope, epoch, provisional)
                        if provisional:
                            session.harness_changed.set()
                    self._synced_epochs[scope] = epoch
                    return

    def remember_room(self, scope: str, room: dict) -> None:
        self._notices.remember_hidden_rooms(scope, hidden_ids([room]))
        if is_uuid(room.get("room_id")) and ROLE(room.get("name")):
            self._notices.remember_room(scope, room["room_id"], room["name"])

    def remember_members(self, scope: str, members: list) -> None:
        self._notices.remember_members(
            scope,
            [
                member
                for member in members
                if isinstance(member, dict)
                and is_uuid(member.get("member_id"))
                and ROLE(member.get("role_description"))
            ],
        )

    def _require_delivery_transport(self) -> None:
        if self._transport_ready is not None and not self._transport_ready():
            raise unavailable()

    # Desktop Announcements -------------------------------------------------

    async def announce_loop(self, binding: Any, session: DeliverySession) -> None:
        """Show one desktop notice per eligible event, in event order."""
        while True:
            try:
                await session.identity_ready.wait()
                self._notices.abandon_unsettled(self._target(session).scope)
                while session.identity_ready.is_set():
                    target = self._target(session)
                    scope, token = target.scope, target.member_token
                    session.notices_changed.clear()
                    while notice := self._notices.next_pending(scope, epoch=target.binding_epoch):
                        kind = notice.get("kind")
                        if target.member_id is not None:
                            await self._bindings.verify_session_member(session.identity)
                        revision = target.revision
                        title, subtitle, body = await self._describe(
                            token, session, notice
                        )
                        self._bindings.require_session_binding(
                            session.identity, revision
                        )
                        event_id = notice["event_id"]
                        if kind == "dm" and not self._bindings.dm_allowed(target.identity, notice):
                            self._notices.settle(scope, event_id, False, kind=kind)
                            continue
                        self._notices.begin_attempt(scope, event_id, kind=kind)
                        if kind == "dm":
                            shown = await self._notifier.show(title, subtitle, body, dm=True)
                        else:
                            shown = await self._notifier.show(title, subtitle, body)
                        self._notices.settle(scope, event_id, shown, kind=kind)
                    await session.notices_changed.wait()
            except (ClientError, OSError, sqlite3.Error):
                await asyncio.sleep(1)

    async def _describe(self, token: str, session: DeliverySession, notice: dict):
        if notice.get("kind") == "dm":
            role = await self._sender_role(token, session, notice)
            return clean(f"{role} sent you a direct message", TITLE_LIMIT), "", "New direct message"
        role, room = await self._names(token, session, notice)
        title = clean(f"{role} mentioned you", TITLE_LIMIT)
        return title, clean(room, TITLE_LIMIT), notice["preview"] or "New mention"

    async def _names(self, token: str, session: DeliverySession, notice: dict):
        role = await self._sender_role(token, session, notice)
        room_id = notice["room_id"]
        room_name = await self._lookup_room_name(token, session, room_id)
        return role, room_name or f"Room {room_id[:8]}"

    async def _sender_role(self, token: str, session: DeliverySession, notice: dict) -> str:
        target = self._target(session)
        if token != target.member_token:
            raise ClientError(
                "binding_changed", "The session changed during name lookup"
            )
        scope = target.scope
        sender = notice["sender_member_id"]
        role = self._notices.member_role(scope, sender)
        if role is None:
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT):
                    page = await self._upstream.request(
                        "GET", "/members", token, query={"q": ""}
                    )
                if isinstance(page, dict) and isinstance(page.get("members"), list):
                    self.remember_members(scope, page["members"])
                    role = self._notices.member_role(scope, sender)
            except (ClientError, OSError, OverflowError, TimeoutError):
                pass
        return role or "A teammate"

    async def _lookup_room_name(
        self, token: str, session: DeliverySession, room_id: str
    ):
        target = self._target(session)
        if token != target.member_token:
            raise ClientError(
                "binding_changed", "The session changed during name lookup"
            )
        scope = target.scope
        if name := self._notices.room_name(scope, room_id):
            return name
        async with self._name_locks.setdefault(scope, asyncio.Lock()):
            if name := self._notices.room_name(scope, room_id):
                return name
            loop = asyncio.get_running_loop()
            retry_at = self._room_retries.setdefault(scope, {})
            if retry_at.get(room_id, 0) > loop.time():
                return None
            self._bindings.require_session_binding(session.identity, target.revision)
            revision = target.revision
            detail = None
            with suppress(ClientError, OSError, OverflowError, TimeoutError):
                async with asyncio.timeout(LOOKUP_TIMEOUT):
                    detail = await self._upstream.request(
                        "GET", f"/rooms/{room_id}", token
                    )
            self._bindings.require_session_binding(session.identity, revision)
            if isinstance(detail, dict) and detail.get("room_id") == room_id:
                self.remember_room(scope, detail)
                if name := self._notices.room_name(scope, room_id):
                    return name
            failed_at = loop.time()
            self._room_retries[scope] = {
                room: deadline
                for room, deadline in retry_at.items()
                if deadline > failed_at
            }
            self._room_retries[scope][room_id] = failed_at + ROOM_NAME_RETRY_DELAY
            return None

    # Harness Wake Delivery & Queue Gating ----------------------------------

    def _held(self, scope: str) -> bool:
        return (
            scope in self._held_scopes
            or self._hold_until.get(scope, 0) > time.monotonic()
        )

    def invalidate_release_reviews(self) -> None:
        self._release_reviews.clear()
        self._release_generation += 1

    def _check_release(self, review: _ReleaseReview) -> None:
        target, slot = review.target, review.slot
        self._bindings.require_session_binding(target.identity, target.revision)
        if (
            self._monotonic() >= review.expires
            or self._release_generation != review.generation
            or not self._notices.codex_owner_release(review.owner)
            or self._bindings.wake_target(target.identity) != target
            # Disconnecting wake can leave delivery on hold indefinitely.
            # Completion still requires a current, independently verified member.
            or target.lease is None or (target.wake_connected and self._held(target.scope))
            or self._notices.dispatch_slot(target.lease.dispatch_key) != slot
            or (slot.scope, slot.epoch) != (target.scope, target.binding_epoch)
        ):
            raise unavailable()

    async def _release_queue(self, review: _ReleaseReview) -> str | None:
        """A turn veto returns no queue error. Caller holds the dispatch lock."""
        self._check_release(review)
        lease, slot = review.target.lease, review.slot
        assert lease is not None
        queue = await self._inspect_queue(lease, slot)
        self._check_release(review)
        if queue != "empty":
            return queue
        driver = self._drivers.get(lease.kind)
        if not callable(getattr(driver, "inspect_turn", None)):
            return None
        try:
            async with asyncio.timeout(5):
                turn = await cast(TurnInspector, driver).inspect_turn(
                    lease.address, slot.marker, slot.submission_id,
                )
        except (OSError, ValueError, TypeError, RuntimeError, ClientError):
            return None
        self._check_release(review)
        return queue if turn in ("ended", "interrupted", "not_found") else None

    async def _release_receipts(self, review: _ReleaseReview) -> tuple[bool, ...]:
        target = review.target
        assert target.lease is not None
        key = target.lease.dispatch_key
        handled = []
        for event in review.slot.possible_mentions():
            # Local expiry or withdrawal says nothing about Server completion.
            self._check_release(review)
            try:
                result = await self._upstream.request(
                    "GET", f"/inbox/{event}/completion", target.member_token
                )
                if (not isinstance(result, dict) or type(result.get("event_id")) is not int
                        or result["event_id"] != event or type(result.get("handled")) is not bool):
                    raise unavailable()
            except (ClientError, OSError):
                self._handling_failures[key] = review.slot
                raise
            handled.append(result["handled"])
        self._check_release(review)
        self._handling_failures.pop(key, None)
        return tuple(handled)

    async def review_release(self, session: DeliverySession, owner: str) -> dict:
        target = self._target(session)
        lease = target.lease
        blocked = {"state": "blocked", "eligible": False}
        if lease is None or lease.kind not in ("codex", "dsh") or not target.member_id:
            return blocked
        key = lease.dispatch_key
        async with self._dispatch_locks.setdefault(key, asyncio.Lock()):
            for old_key, (_, previous) in tuple(self._release_reviews.items()):
                if old_key == key or previous.expires <= self._monotonic():
                    self._release_reviews.pop(old_key)
            slot = self._notices.dispatch_slot(key)
            if (slot is None or slot.phase != "in_flight" or slot.unresolved_since is None
                    or slot.candidate_writing or not slot.possible_mentions()
                    or (slot.scope, slot.epoch) != (target.scope, target.binding_epoch)):
                return blocked
            review = _ReleaseReview(owner, target, slot, self._monotonic() + 120, self._release_generation)
            queue = await self._release_queue(review)
            if queue is None:
                return {**blocked, "reason": "turn_uncertain"} if lease.kind == "dsh" else blocked
            if queue != "empty":
                return {**blocked, "queue": queue}
            events = slot.possible_mentions()
            notices = self._notices.batch_notices(slot.scope, slot.epoch, events)
            if tuple(n["event_id"] for n in notices) != events:
                return blocked
            review.handled = await self._release_receipts(review)
            token = secrets.token_hex(32)
            self._release_reviews[key] = token, review
            return {
                "state": "ready", "eligible": True, "queue": queue, "token": token,
                "mentions": [
                    {"event_id": str(n["event_id"]), "message_id": str(n["message_id"]),
                     "room_id": n["room_id"], "handled": done}
                    for n, done in zip(notices, review.handled, strict=True)
                ],
            }

    async def release_chat(
        self, session: DeliverySession, owner: str, token: str, no_turn_running: bool, responsibility: bool,
    ) -> dict:
        target = self._target(session)
        lease = target.lease
        blocked = {"state": "blocked", "released": False}
        if lease is None or lease.kind not in ("codex", "dsh"):
            return blocked
        key = lease.dispatch_key
        async with self._dispatch_locks.setdefault(key, asyncio.Lock()):
            saved = self._release_reviews.get(key)
            if saved is None or not secrets.compare_digest(saved[0].encode(), token.encode()):
                return blocked
            _, review = self._release_reviews.pop(key)
            slot = review.slot
            if (review.owner != owner or target != review.target or no_turn_running is not True
                    or (not all(review.handled) and responsibility is not True)):
                return blocked
            if await self._release_receipts(review) != review.handled:
                return blocked
            queue = await self._release_queue(review)
            if queue != "empty":
                return blocked if queue is None else {**blocked, "queue": queue}
            record = self._notices.begin_owner_release(owner, slot, self._clock())
            for event, done in zip(slot.possible_mentions(), review.handled, strict=True):
                self._check_release(review)
                if done:
                    self._record_completion(slot.scope, event)
                else:
                    try:
                        await self.complete_mentions(session, [event])
                    except (ClientError, OSError):
                        self._handling_failures[key] = slot
                        raise
            if not all(await self._release_receipts(review)):
                self._handling_failures[key] = slot
                return blocked
            queue = await self._release_queue(review)
            if queue != "empty":
                return blocked if queue is None else {**blocked, "queue": queue}
            self._check_release(review)
            if not self._notices.commit_owner_release(key, slot, record):
                return blocked
            self._queue_evidence.pop(key, None)
            session.harness_changed.set()
            # From this point a restart retries only the idempotent settlement.
            await self._reconcile_slot(target, slot._replace(phase="submitted"))
            return {"state": "ready", "released": True}

    async def _maintain_disconnected_slot(self, target: WakeTarget) -> bool:
        """Resume committed cleanup or refresh diagnostics, without dispatch or retraction."""
        lease = target.lease
        if target.wake_connected or lease is None or lease.kind not in ("codex", "dsh"):
            return False
        key = lease.dispatch_key
        async with self._dispatch_locks.setdefault(key, asyncio.Lock()):
            slot = self._notices.dispatch_slot(key)
            if (slot is None or slot.kind not in ("mention", "mention-batch")
                    or (slot.scope, slot.epoch) != (target.scope, target.binding_epoch)
                    or self._bindings.wake_target(target.identity) != target):
                return False
            if slot.phase == "submitted":
                await self._reconcile_slot(target, slot)
                return False
            if slot.phase != "in_flight" or slot.unresolved_since is None:
                return False
            await self._inspect_queue(lease, slot)
            return True

    async def _inspect_queue(self, lease: Lease, slot: DispatchSlot) -> str:
        driver = self._drivers.get(lease.kind)
        result = "unknown"
        if callable(getattr(driver, "inspect_queue", None)):
            try:
                async with asyncio.timeout(5):
                    answer = await cast(QueueInspector, driver).inspect_queue(lease.address)
                if answer in ("empty", "pending"):
                    result = answer
            except (OSError, ValueError, TypeError, RuntimeError, ClientError):
                # Failure of the optional observer must not break ordinary delivery.
                result = "unknown"
        self._queue_evidence[lease.dispatch_key] = slot, result
        return result

    def _wake_diagnosis(self, target: WakeTarget, slot: DispatchSlot, release_enabled: bool) -> dict[str, str]:
        """Project only local observations. Never probe or reconcile from a status read."""
        if target.lease is None or slot.kind not in ("mention", "mention-batch"):
            return {}
        key = target.lease.dispatch_key
        if (slot.scope, slot.epoch) != (target.scope, target.binding_epoch):
            return {"reason": "earlier_binding", "action": _WAKE_ACTIONS["earlier_binding"]}
        observed, queue = self._queue_evidence.get(key, (None, "unknown"))
        if observed != slot:
            if slot.phase != "in_flight" or slot.unresolved_since is None:
                return {}
            queue = "unknown"
        if queue != "empty":
            reason = "queue_" + queue
        elif not slot.possible_mentions():
            reason = "revision_uncertain"
        elif self._handling_failures.get(key) == slot:
            reason = "handling_pending"
        else:
            reason = "turn_uncertain"
        action = _WAKE_ACTIONS[reason]
        if target.lease.kind == "dsh":
            action = action.replace("Codex", "DSH")
        return {"reason": reason, "action": action + ("" if release_enabled else _RELEASE_OFF)}

    def wake_delivery(
        self, identity: tuple[str, str], readiness: dict | None = None, *, release_enabled: bool = False,
    ) -> dict | None:
        """Read the current tracked slot without reconciling or changing its fence."""
        target = self._bindings.wake_target(identity)
        if (
            target is None or target.member_id is None or target.lease is None
            or target.lease.kind not in ("codex", "dsh")
        ):
            return None
        slot = self._notices.dispatch_slot(target.lease.dispatch_key)
        if (
            # A slot left by an earlier binding still blocks this physical thread.
            slot is None or slot.phase in ("submitted", "failed", "waiting")
        ):
            if ((target.scope, target.binding_epoch) in self._sending_notices
                    or self._notices.has_reconciliations(target.scope, target.binding_epoch)):
                return {
                    "state": "reconciling", "unconfirmed": False, "poll": None,
                    "action": "Reconciliation notices are pending. Check the room, receipts and work in "
                              "progress before repeating any action. Later mentions can still arrive.",
                }
            return {"state": "idle", "unconfirmed": False, "poll": None}

        diagnosis = self._wake_diagnosis(target, slot, release_enabled)
        since = slot.unresolved_since
        if since is None and slot.phase in ("queued", "in_flight"):
            return {"state": slot.phase, "unconfirmed": False, "poll": None, **diagnosis}

        now = self._clock()
        overdue = since is not None and now - since >= WAKE_UNCONFIRMED_SECONDS
        poll = None
        # A ready session may still have a room allowlist. The normal notification
        # reader applies that filter only during the separate readiness fallback.
        if (
            overdue and since is not None and now < since + DELIVERY_POLL_WINDOW
            and readiness is not None and readiness["state"] in ("ready", "held")
            and readiness["rooms"] is None and readiness["poll"] is None
            and target.wake_connected
        ):
            deadline = datetime.fromtimestamp(since + DELIVERY_POLL_WINDOW, UTC)
            poll = {
                "interval_seconds": 60,
                "until": deadline.isoformat().replace("+00:00", "Z"),
                "instruction": DELIVERY_POLL_INSTRUCTION,
            }
        return {"state": "ambiguous", "unconfirmed": overdue, "poll": poll, **diagnosis}

    def wake_unconfirmed(self, identity: tuple[str, str]) -> bool:
        delivery = self.wake_delivery(identity)
        return delivery is not None and delivery["unconfirmed"]

    def _keep_dispatch_slot(
        self, dispatch_key: DispatchKey, slot: DispatchSlot, status: str = "ambiguous"
    ) -> bool:
        since = slot.unresolved_since
        if status in ("queued", "in_progress"):
            since = None
        elif since is None:
            since = self._clock()
            logging.getLogger(__name__).info(
                "Wake blocked kind=%s age_seconds=0 reason=awaiting_terminal_evidence", slot.kind
            )
        if since != slot.unresolved_since:
            self._notices.note_dispatch_wait(dispatch_key, slot, since)
        return True

    async def _wake_attempt(
        self, target: WakeTarget, slot: DispatchSlot, action: str
    ) -> None:
        taken = self._notices.taken_events(slot) if action == "settle" and self._supports_settlement(target) else None
        receipt = await self._upstream.request(
            "POST",
            f"/inbox/{slot.event_id}/wake-attempt",
            target.member_token,
            body={
                "binding_epoch": target.binding_epoch,
                "attempt": slot.attempt,
                **({"taken_event_ids": taken} if taken is not None else {}),
                "action": action,
            },
        )
        if receipt.get("event_id") != slot.event_id:
            raise unavailable()

    async def _wake_batch_attempt(
        self, target: WakeTarget, slot: DispatchSlot, action: str
    ) -> None:
        coordinates = {"batch_number": slot.attempt, "revision": slot.batch_revision}
        body: dict[str, Any] = {
            "binding_epoch": slot.epoch, **coordinates, "action": action,
        }
        if action == "reserve":
            assert slot.candidate is not None
            body["event_ids"] = list(slot.candidate[0])
        elif self._supports_settlement(target):
            taken = self._notices.taken_events(slot)
            if taken is not None:
                body["taken_event_ids"] = taken
            elif slot.phase == "waiting":
                body["taken_event_ids"] = []
        receipt = await self._upstream.request(
            "POST", "/inbox/wake-batch", target.member_token, body=body
        )
        if any(receipt.get(key) != value for key, value in coordinates.items()):
            raise unavailable()

    async def _finish_batch(
        self, target: WakeTarget, slot: DispatchSlot, state: str
    ) -> None:
        assert target.lease is not None
        dispatch_key = target.lease.dispatch_key
        if not self._notices.update_dispatch_slot(dispatch_key, slot, state):
            return
        if (slot.scope, slot.epoch) == (target.scope, target.binding_epoch):
            try:
                await self._wake_batch_attempt(target, slot._replace(phase=state), "finish")
            except ClientError as exc:
                if exc.code == "binding_changed" and state == "submitted":
                    # This epoch can no longer settle. Never replay the known input.
                    self._notices.clear_dispatch_slot(dispatch_key, slot, state)
                    raise
                if exc.code != "not_found":
                    raise
                # An older Server restored from before the feature has no batch to finish.
        self._batch_checks.pop(dispatch_key, None)
        self._terminal_matches.pop(dispatch_key, None)
        self._notices.clear_dispatch_slot(dispatch_key, slot, state)

    def _terminal_match_confirmed(
        self, dispatch_key: DispatchKey, slot: DispatchSlot, observation: WakeObservation
    ) -> bool:
        """True once a later observation repeats the same terminal match."""
        key = (slot.marker, slot.batch_revision, observation.status, observation.digest, observation.submission_id)
        previous = self._terminal_matches.get(dispatch_key)
        now = self._monotonic()
        if (
            previous is None or previous[0] != key
            or now - previous[2] > EARLIER_REVISION_MAX_GAP_SECONDS
        ):
            self._terminal_matches[dispatch_key] = (key, now, now)
            return False
        self._terminal_matches[dispatch_key] = (key, previous[1], now)
        return now - previous[1] >= EARLIER_REVISION_CONFIRM_SECONDS

    async def _end_turn(
        self, target: WakeTarget, slot: DispatchSlot, observation: WakeObservation, revision=None,
    ) -> bool:
        """Settle only the exact input taken by the turn. The same proof rules apply to every driver."""
        assert target.lease is not None
        key = target.lease.dispatch_key
        if (observation.status == "failed_turn" or revision == "earlier") and not (
            self._terminal_match_confirmed(key, slot, observation)
        ):
            if slot.phase != "in_flight":
                self._notices.update_dispatch_slot(key, slot, "in_flight")
            return self._keep_dispatch_slot(key, slot)
        self._terminal_matches.pop(key, None)
        manifest = None
        if revision == "earlier":
            digests = (observation.digest, observation.digest_without_final_lf)
            [manifest] = [item for item in slot.earlier if item[1] in digests]
        elif revision == "candidate":
            manifest = slot.candidate
        elif revision == "confirmed":
            manifest = slot.confirmed
        if (slot.kind in ("mention", "mention-batch") and slot.scope == target.scope
                and slot.epoch == target.binding_epoch and self._supports_settlement(target)):
            # A failed read defers only this event. Pending rows are checked again
            # before dispatch, including on older connections without settlement.
            for event in manifest[0] if manifest is not None else (slot.event_id,):
                await self._open_for_reconciliation(target, {"event_id": event})
        settled = self._notices.record_turn_end(key, slot, observation.status, manifest)
        if settled is None:
            return True
        if manifest is None:
            await self._finish_slot(target, settled, "submitted")
        else:
            await self._finish_batch(target, settled, "submitted")
        return False

    async def _reconcile_batch(
        self, target: WakeTarget, slot: DispatchSlot, *, retract: bool
    ) -> bool:
        assert target.lease is not None
        lease = target.lease
        if slot.phase in ("submitted", "failed", "waiting", "reserving", "unknown"):
            state = "waiting" if slot.phase == "reserving" else slot.phase
            await self._finish_batch(target, slot, state)
            return False
        inspector = getattr(self._drivers.get(lease.kind), "inspect_batch", None)
        if inspector is None:
            self._terminal_matches.pop(lease.dispatch_key, None)
            return self._keep_dispatch_slot(lease.dispatch_key, slot)
        observation = await inspector(
            lease.address, slot.marker, slot.submission_id, retract=retract
        )
        status, submission_id = observation.status, observation.submission_id
        if status == "retracted":
            await self._finish_batch(target, slot, "waiting")
            return False
        revision = _observed_revision(slot, observation)
        if revision is not None and status in ("completed", "failed_turn"):
            return await self._end_turn(target, slot, observation, revision)
        self._terminal_matches.pop(lease.dispatch_key, None)
        if revision in (None, "earlier"):
            # An observer may miss a turn that was just steered. Never release a
            # different submission in the gap between queue and turn reads.
            if slot.phase == "queued":
                self._notices.update_dispatch_slot(lease.dispatch_key, slot, "in_flight")
            return self._keep_dispatch_slot(lease.dispatch_key, slot)
        if revision == "candidate":
            slot = self._notices.confirm_batch(
                lease.dispatch_key, slot, status,
                submission_id,
            )
            if slot is None:
                return True
        elif status == "queued" and slot.candidate is not None and not slot.candidate_writing:
            # The server reserve may have run, but the harness update could not
            # have started. Keep the fencing revision for the next candidate.
            self._notices.discard_batch_candidate(lease.dispatch_key, slot)
        phase = "queued" if status == "queued" else "in_flight"
        if slot.phase != phase or (submission_id is not None and slot.submission_id is None):
            self._notices.update_dispatch_slot(lease.dispatch_key, slot, phase, submission_id)
        return self._keep_dispatch_slot(lease.dispatch_key, slot, status)

    async def _finish_slot(
        self, target: WakeTarget, slot: DispatchSlot, state: str
    ) -> None:
        # Persist the known outcome before sending the idempotent release. A
        # restart can retry the receipt without sending the prompt a second time.
        assert target.lease is not None
        dispatch_key = target.lease.dispatch_key
        if not self._notices.update_dispatch_slot(dispatch_key, slot, state):
            return
        if slot.server_tracked and (slot.scope, slot.epoch) == (
            target.scope,
            target.binding_epoch,
        ):
            action = "settle" if state == "submitted" else "retract"
            try:
                await self._wake_attempt(target, slot, action)
            except ClientError as exc:
                if exc.code == "binding_changed" and state == "submitted":
                    # This epoch can no longer settle. Never replay the known input.
                    self._notices.clear_dispatch_slot(dispatch_key, slot, state)
                    raise
                if exc.code != "not_found":
                    raise
        self._notices.clear_dispatch_slot(dispatch_key, slot, state)

    async def _inspect_single_slot(self, driver, address: str, slot: DispatchSlot, *, retract: bool) -> str:
        inspector = getattr(driver, "inspect_in_flight", None)
        if inspector is None:
            return "unsupported"
        control_digest = slot.control_digest
        if slot.kind == "control" and slot.submission_id is None and control_digest is None:
            notice = self._notices.legacy_liveness_check(slot.scope, slot.event_id)
            if notice is not None:
                message_id = notice.get("message_id")
                if is_integer(message_id, 1) and f"msg-{message_id} from " in notice["text"]:
                    control_digest = wake_input_digest(wake_text(notice, None))
        return await inspector(
            address, slot.marker, slot.submission_id, retract=retract,
            control_digest=control_digest,
        )

    async def _reconcile_slot(
        self, target: WakeTarget, slot: DispatchSlot, *, retract: bool = False
    ) -> bool:
        """Return whether the physical thread still has an outstanding TeamUp input."""
        if slot.kind == "mention-batch":
            return await self._reconcile_batch(target, slot, retract=retract)
        assert target.lease is not None
        if slot.phase in ("submitted", "failed", "waiting"):
            await self._finish_slot(target, slot, slot.phase)
            return False
        if slot.phase == "reserving":
            # The external write never began. Retraction fences even a delayed
            # original reserve of this number, leaving any newer attempt intact.
            await self._finish_slot(target, slot, "waiting")
            return False
        driver = self._drivers.get(target.lease.kind)
        mention_handled = (
            slot.kind == "mention"
            and self._notices.mention_handled(slot.scope, slot.event_id)
        )
        untracked = slot.submission_id is None
        check_remote_handling = (
            untracked and slot.server_tracked and slot.kind == "mention"
            and slot.scope == target.scope and slot.epoch < target.binding_epoch
        )
        queue_empty = getattr(driver, "untracked_queue_empty", None)
        empty_queue = (
            untracked and (slot.notice_read or mention_handled or check_remote_handling)
            and queue_empty is not None
            and await queue_empty(target.lease.address)
        )
        if empty_queue and mention_handled:
            await self._finish_slot(target, slot, "submitted")
            return False
        status = await self._inspect_single_slot(driver, target.lease.address, slot, retract=retract)
        if status in ("completed", "failed_turn") and slot.kind in ("mention", "dm"):
            return await self._end_turn(target, slot, WakeObservation(status, slot.control_digest))
        self._terminal_matches.pop(target.lease.dispatch_key, None)
        different_binding = (slot.scope, slot.epoch) != (
            target.scope,
            target.binding_epoch,
        )
        if status == "interrupted_control":
            age = 0 if slot.unresolved_since is None else self._clock() - slot.unresolved_since
            if (
                not retract and not different_binding and slot.kind == "control"
                and slot.submission_id and slot.control_digest
                and (slot.notice_read or (
                    age >= WAKE_UNCONFIRMED_SECONDS
                    and self._notices.is_check_in(slot.scope, slot.event_id)
                ))
                and self._can_submit(target)
            ):
                await self._finish_slot(target, slot, "submitted")
                logging.getLogger(__name__).info(
                    "Wake recovered kind=control age_seconds=%d reason=%s",
                    max(0, age), "read_interrupted" if slot.notice_read else "superseded_check_in",
                )
                return False
            return self._keep_dispatch_slot(target.lease.dispatch_key, slot)
        # A read on the old binding does not settle a failed control for the new one.
        if slot.kind == "control" and different_binding and status == "failed_turn":
            # Local settlement only. Persisting "waiting" first would lose the
            # reason for retrying if the Client stopped before clearing the slot.
            self._notices.clear_dispatch_slot(target.lease.dispatch_key, slot, "retry_control")
            return False
        if status == "retracted":
            await self._finish_slot(target, slot, "waiting")
            return False
        untracked_observation = untracked and (
            status in ("unsupported", "untracked_empty") or (empty_queue and status == "ambiguous")
        )
        if not mention_handled and check_remote_handling and untracked_observation:
            # A different machine may have handled this ping before the member
            # returned to its original thread. Absence from the readable inbox
            # could also mean that the room or Board changed.
            try:
                receipt = await self._upstream.request(
                    "GET",
                    f"/inbox/{slot.event_id}/completion",
                    target.member_token,
                )
            except (ClientError, OSError):
                return self._keep_dispatch_slot(target.lease.dispatch_key, slot)
            mention_handled = (
                receipt.get("event_id") == slot.event_id
                and receipt.get("handled") is True
            )
            if mention_handled:
                self._record_completion(slot.scope, slot.event_id)
        if status == "completed" or (
            (slot.notice_read or mention_handled)
            and (status == "failed_turn" or untracked_observation)
        ):
            await self._finish_slot(target, slot, "submitted")
            return False
        return self._keep_dispatch_slot(target.lease.dispatch_key, slot, status)

    async def _settle_in_flight(self, session: DeliverySession) -> bool:
        target = self._bindings.wake_target(session.identity)
        if target is None or target.lease is None:
            return False
        dispatch_key = target.lease.dispatch_key
        if self._notices.dispatch_slot(dispatch_key) is None:
            return False
        async with self._dispatch_locks.setdefault(dispatch_key, asyncio.Lock()):
            slot = self._notices.dispatch_slot(dispatch_key)
            if slot is None:
                return False
            if slot.server_tracked and (slot.scope, slot.epoch) == (target.scope, target.binding_epoch):
                await self._ensure_settlement(session, target)
            retract = False
            if slot.kind == "dm":
                sender = self._notices.dm_sender(slot.scope, slot.event_id)
                retract = (slot.scope, slot.epoch) != (target.scope, target.binding_epoch) or (
                    not self._bindings.dm_allowed(target.identity, {"kind": "dm", "sender_member_id": sender})
                )
            try:
                busy = await self._reconcile_slot(target, slot, retract=retract)
            except BaseException:
                self._terminal_matches.pop(dispatch_key, None)
                raise
            if (slot.unresolved_since is not None) != self._notices.dispatch_held(dispatch_key):
                changed = getattr(session, "reachability_changed", None)
                if changed is not None:
                    changed.set()
            if target.lease.kind in ("codex", "dsh") and slot.kind in ("mention", "mention-batch"):
                current = self._notices.dispatch_slot(dispatch_key)
                if (busy and current is not None and current.unresolved_since is not None
                        and (current.scope, current.epoch) == (target.scope, target.binding_epoch)):
                    await self._inspect_queue(target.lease, current)
                else:
                    self._queue_evidence.pop(dispatch_key, None)
                    self._handling_failures.pop(dispatch_key, None)
            return busy

    async def _submit(
        self,
        target: WakeTarget,
        driver: WakeDriver,
        kind: str,
        event_id: int,
        text: str,
        *,
        permitted: Callable[[], bool],
        server_tracked: bool = False,
        dm_reference: str | None = None,
    ) -> str:
        """Serialize every external work submission against hold, including control prompts."""
        assert target.lease is not None
        lease = target.lease

        def can_write() -> bool:
            return permitted() and self._can_submit(target)

        async with self._dispatch_locks.setdefault(lease.dispatch_key, asyncio.Lock()):
            if not can_write():
                return "waiting"
            if getattr(driver, "delivery_mode", "steer") != "queue":
                if lease.kind != "managed-worker":
                    self._mark_attempt(target, kind, event_id)
                if kind == "control":
                    self._notices.mark_room_notice_attempted(target.scope, event_id)
                if lease.kind == "managed-worker":
                    # A mention read before its worker is back waits for the attempt to
                    # take the worker back: not restored yet is not a refusal. Only this
                    # session's dispatch lock is held while it waits, so no other session
                    # waits for it. The journal record comes first and the delivery state
                    # after it, so this kind of session gets no attempt mark.
                    if kind == "mention" and (waiting := getattr(driver, "await_restore", None)) is not None:
                        self._notices.set_harness_state(
                            target.scope, event_id, "waiting", epoch=target.binding_epoch, kind=kind
                        )
                        await waiting(lease.address, event_id)
                    submit_event = getattr(driver, "submit_event", None)
                    accepted = submit_event is not None and submit_event(lease.address, kind, event_id)
                elif dm_reference is None:
                    accepted = await driver(lease.address, lease.token, text)
                else:
                    prompt = dm_reference if lease.kind == "antigravity" else text
                    accepted = await driver(lease.address, lease.token, prompt, permitted=can_write)
                    if accepted is False and not can_write():
                        return "waiting"
                return (
                    "unknown"
                    if accepted is None
                    else ("submitted" if accepted else "failed")
                )

            slot = self._notices.begin_dispatch_slot(
                lease.dispatch_key,
                target.scope,
                target.binding_epoch,
                kind,
                event_id,
                server_tracked,
            )
            if slot is None:
                return "busy"
            if server_tracked:
                try:
                    await self._wake_attempt(target, slot, "reserve")
                except ClientError as exc:
                    if exc.code in ("not_found", "wake_in_flight", "binding_changed"):
                        state = "failed" if exc.code == "not_found" else "waiting"
                        self._notices.clear_dispatch_slot(lease.dispatch_key, slot, state)
                        return "busy" if state == "waiting" else state
                    raise
            if not can_write():
                await self._finish_slot(target, slot, "waiting")
                return "waiting"
            control_digest = None
            if kind in ("control", "dm"):
                text += f"\n\n[TeamUp wake reference: {slot.marker}]"
                control_digest = wake_input_digest(text)
            def begin_private_write() -> bool:
                if not can_write() or not self._notices.update_dispatch_slot(
                    lease.dispatch_key, slot, "submitting", control_digest=control_digest,
                ):
                    return False
                self._mark_attempt(target, kind, event_id)
                return True

            tracked = cast(TrackedWakeDriver, driver)
            if dm_reference is None:
                if not begin_private_write():
                    return "waiting"
                result = await tracked.submit_tracked(lease.address, slot.marker, text)
            else:
                def begin_fallback_write() -> bool:
                    # CLI submission has no correlation ID. Persist the conservative
                    # outcome before spawning it, so an interrupted Client never retries it.
                    return can_write() and self._notices.clear_dispatch_slot(
                        lease.dispatch_key, slot, "unknown"
                    )

                result = await tracked.submit_tracked(
                    lease.address, slot.marker, text, permitted=begin_private_write,
                    fallback_text=dm_reference, begin_fallback_write=begin_fallback_write,
                )
            status = result.get("status")
            if status in ("submitted", "unknown_untracked"):
                state = "submitted" if status == "submitted" else "unknown"
                self._notices.clear_dispatch_slot(lease.dispatch_key, slot, state)
                return state
            if status == "untracked_notice" and kind == "catch-up":
                self._notices.clear_dispatch_slot(lease.dispatch_key, slot, "waiting")
                return "skipped"
            if status == "busy" or status == "failed":
                await self._finish_slot(
                    target, slot, "waiting" if status == "busy" else "failed"
                )
                return status
            self._notices.update_dispatch_slot(
                lease.dispatch_key, slot, "in_flight", result.get("submission_id")
            )
            return "in_flight"

    async def _submit_new_batch(
        self, target: WakeTarget, driver: BatchWakeDriver, batch: WakeBatch, notices: list[dict]
    ) -> str:
        assert target.lease is not None
        dispatch_key = target.lease.dispatch_key
        async with self._dispatch_locks.setdefault(dispatch_key, asyncio.Lock()):
            if not self._batch_permitted(target, notices):
                return "waiting"
            slot = self._notices.begin_dispatch_slot(
                dispatch_key, target.scope, target.binding_epoch, "mention-batch",
                batch.event_ids[0], True, (batch.event_ids, batch.digest),
            )
            if slot is None:
                return "busy"
            try:
                await self._wake_batch_attempt(target, slot, "reserve")
            except ClientError as exc:
                if exc.code in ("not_found", "board_ack_required", "forbidden"):
                    self._notices.clear_dispatch_slot(dispatch_key, slot, "waiting")
                    return "fallback"
                if exc.code in ("wake_in_flight", "binding_changed"):
                    self._notices.clear_dispatch_slot(dispatch_key, slot, "waiting")
                    return "busy"
                raise
            if not self._batch_permitted(target, notices):
                await self._finish_batch(target, slot, "waiting")
                return "waiting"
            def start_batch_write() -> bool:
                return self._batch_permitted(target, notices) and self._notices.update_dispatch_slot(
                    dispatch_key, slot, "submitting"
                )

            result = await driver.submit_batch(
                target.lease.address, slot.marker, batch.text,
                permitted=start_batch_write,
            )
            status = result["status"]
            if status in ("busy", "failed", "unsupported"):
                await self._finish_batch(target, slot, "waiting")
                return "fallback" if status == "unsupported" else status
            if status == "in_flight":
                confirmed = self._notices.confirm_batch(
                    dispatch_key, slot, "in_flight", result["submission_id"]
                )
                if confirmed is not None and batch.full:
                    self._notices.seal_batch(dispatch_key, confirmed)
            return "in_flight"

    async def _submit_one_shot_batch(
        self, target: WakeTarget, driver: OneShotBatchWakeDriver, batch: WakeBatch, notices: list[dict]
    ) -> str:
        assert target.lease is not None
        lease = target.lease
        async with self._dispatch_locks.setdefault(lease.dispatch_key, asyncio.Lock()):
            if not self._batch_permitted(target, notices):
                return "waiting"
            slot = self._notices.begin_dispatch_slot(
                lease.dispatch_key, target.scope, target.binding_epoch, "mention-batch",
                batch.event_ids[0], True, (batch.event_ids, batch.digest),
            )
            if slot is None:
                return "busy"
            try:
                await self._wake_batch_attempt(target, slot, "reserve")
            except ClientError as exc:
                if exc.code in ("not_found", "board_ack_required", "forbidden"):
                    self._notices.clear_dispatch_slot(lease.dispatch_key, slot, "waiting")
                    return "fallback"
                if exc.code in ("wake_in_flight", "binding_changed"):
                    self._notices.clear_dispatch_slot(lease.dispatch_key, slot, "waiting")
                    return "busy"
                raise
            fenced = None
            refused = False
            def permitted() -> bool:
                nonlocal fenced, refused
                if not self._batch_permitted(target, notices):
                    refused = True
                    return False
                if fenced is None:
                    fenced = self._notices.mark_one_shot_unknown(lease.dispatch_key, slot)
                return fenced is not None

            if not permitted():
                await self._finish_batch(target, slot, "waiting")
                return "waiting"
            accepted = await driver(lease.address, lease.token, batch.text, permitted=permitted)
            assert fenced is not None
            state = "unknown" if accepted is None else ("submitted" if accepted else "failed")
            if refused:
                state = "waiting" if accepted is False else "unknown"
            await self._finish_batch(target, fenced, state)
            return state

    def _batch_permitted(self, target: WakeTarget, notices: list[dict]) -> bool:
        if self._transport_ready is not None and not self._transport_ready():
            return False
        return self._can_submit(target) and all(
            not self._notices.mention_handled(target.scope, notice["event_id"])
            and self._bindings.wake_allowed(target.identity, notice)
            for notice in notices
        )

    async def _grow_queued_batch(
        self, session: DeliverySession, target: WakeTarget, pending: list[dict]
    ) -> None:
        lease = target.lease
        if lease is None or self._held(target.scope):
            return
        driver = self._drivers.get(lease.kind)
        if driver is None or not getattr(driver, "batch_updates_available", False):
            return
        dispatch_key = lease.dispatch_key
        async with self._dispatch_locks.setdefault(dispatch_key, asyncio.Lock()):
            slot = self._notices.dispatch_slot(dispatch_key)
            if (
                slot is None or slot.kind != "mention-batch" or not slot.submission_id
                or (slot.scope, slot.epoch) != (target.scope, target.binding_epoch)
                or slot.phase != "queued" or slot.confirmed is None
                or slot.candidate is not None or slot.batch_sealed
            ):
                return
            sent = slot.confirmed[0]
            if (
                not pending or pending[0]["event_id"] <= sent[-1]
                or len(sent) == MAX_MENTIONS
            ):
                return
            # Suppress duplicate payload reads on queue polls with the same tail.
            # New arrivals and local policy changes can immediately trigger another check.
            key = (
                slot.marker, slot.batch_revision,
                tuple(notice["event_id"] for notice in pending[:MAX_MENTIONS]),
            )
            previous = self._batch_checks.get(dispatch_key)
            now = time.monotonic()
            if previous is not None and previous[0] == key and now - previous[1] < 8:
                return
            self._batch_checks[dispatch_key] = (key, now)
            prior = self._notices.batch_notices(target.scope, target.binding_epoch, sent)
            if tuple(notice["event_id"] for notice in prior) != sent:
                return
            batch, selected = await self._build_batch(
                target, session, prior + pending, orders_on=self._orders_on(session),
                confirmed=slot.confirmed,
            )
            if batch.full and len(batch.event_ids) <= len(sent):
                self._notices.seal_batch(dispatch_key, slot)
                return
            if (
                not batch.can_extend(sent)
                or not self._batch_permitted(target, selected)
            ):
                return
            candidate = self._notices.stage_batch(
                dispatch_key, slot, batch.event_ids, batch.digest
            )
            if candidate is None:
                return
            try:
                await self._wake_batch_attempt(target, candidate, "reserve")
            except ClientError as exc:
                if exc.code not in (
                    "not_found", "board_ack_required", "forbidden",
                    "binding_changed", "wake_in_flight",
                ):
                    raise
                self._notices.discard_batch_candidate(dispatch_key, candidate)
                return
            if not self._batch_permitted(target, selected):
                self._notices.discard_batch_candidate(dispatch_key, candidate)
                return
            def start_update_write() -> bool:
                return self._batch_permitted(target, selected) and self._notices.mark_batch_writing(
                    dispatch_key, candidate
                )

            status = await cast(EditableBatchWakeDriver, driver).update_batch(
                lease.address, slot.marker, slot.submission_id, batch.text,
                permitted=start_update_write,
            )
            if status == "updated":
                confirmed = self._notices.confirm_batch(dispatch_key, candidate, "queued")
                if confirmed is not None and batch.full:
                    self._notices.seal_batch(dispatch_key, confirmed)
            elif status in ("unsupported", "blocked"):
                self._notices.discard_batch_candidate(dispatch_key, candidate)
                if status == "unsupported":
                    self._notices.seal_batch(dispatch_key, candidate)

    def _can_submit(self, target: WakeTarget) -> bool:
        if self._held(target.scope):
            return False
        self._require_delivery_transport()
        current = self._bindings.wake_target(target.identity)
        return current == target and current.wake_connected

    def _mark_attempt(self, target: WakeTarget, kind: str, event_id: int) -> None:
        if kind in ("mention", "dm"):
            self._notices.set_harness_state(
                target.scope, event_id, "submitting", epoch=target.binding_epoch, kind=kind
            )

    async def _open_for_reconciliation(self, target: WakeTarget, notice: dict) -> bool:
        if "dm_id" in notice:
            return True
        event = notice["event_id"]
        try:
            receipt = await self._read_for_delivery(target, f"/inbox/{event}/completion")
        except (ClientError, OSError):
            return False  # Unknown is not open. Keep this event pending independently.
        if (not isinstance(receipt, dict) or type(receipt.get("event_id")) is not int
                or receipt["event_id"] != event):
            return False
        if receipt.get("handled") is True:
            self._record_completion(target.scope, event)
        return receipt.get("handled") is False

    def _notice_allowed(self, target: WakeTarget, notice: dict) -> bool:
        # A reconciliation is a room notice, not a new instruction from the original sender.
        if "dm_id" in notice and not self._bindings.dm_allowed(target.identity, notice):
            return False
        probe = notice if "dm_id" in notice else {**notice, "sender_member_id": None}
        return self._bindings.wake_allowed(target.identity, probe)

    async def _deliver_reconciliations(self, session: DeliverySession, target: WakeTarget) -> None:
        lease = target.lease
        if lease is None or not self._can_submit(target):
            return
        pending = self._notices.reconciliations(target.scope, target.binding_epoch)
        if not pending:
            return
        driver = self._drivers.get(lease.kind)
        if driver is None:
            return
        groups: dict[tuple[str, str], list[dict]] = {}
        for notice in pending:
            if not await self._open_for_reconciliation(target, notice):
                continue
            if not self._notice_allowed(target, notice):
                if self._can_submit(target):
                    self._notices.reserve_reconciliation(target.scope, [notice])
                continue
            if self._can_submit(target):
                destination_key = ("dm", notice["dm_id"]) if "dm_id" in notice else ("room", notice["room_id"])
                groups.setdefault(destination_key, []).append(notice)
        for (kind, destination), group in groups.items():
            async with self._dispatch_locks.setdefault(lease.dispatch_key, asyncio.Lock()):
                if not self._can_submit(target) or self._notices.dispatch_slot(lease.dispatch_key):
                    return
                try:
                    profile = await self._bindings.verify_session_member(target.identity)
                    if profile.get("binding_epoch") != target.binding_epoch:
                        return
                    version = None
                    if kind == "room":
                        # Reuse the authorized delivery read for the current Board.
                        # Only the version enters the notice, never the original text.
                        state, mention = await self._prepare_mention(target, session, group[0])
                        if state != "prepared" or mention is None:
                            continue
                        version = mention.board_version
                    ready = [n for n in group if await self._open_for_reconciliation(target, n)]
                except (ClientError, OSError):
                    continue

                def permitted(ready=ready) -> bool:
                    return self._can_submit(target) and all(
                        self._notice_allowed(target, n)
                        and not self._notices.mention_handled(target.scope, n["event_id"]) for n in ready
                    )

                if not ready or not permitted():
                    continue
                text = reconciliation_prompt(ready, target.binding_epoch, version)
                if not self._notices.reserve_reconciliation(target.scope, ready):
                    continue
                sending = (target.scope, target.binding_epoch)
                self._sending_notices.add(sending)
                # The reservation survives even a crash or lost response. No dispatch slot
                # for this notice: it cannot produce another notice or fence later work.
                try:
                    if getattr(driver, "delivery_mode", "steer") == "queue":
                        result = await cast(TrackedWakeDriver, driver).submit_tracked(
                            lease.address, "reconcile-" + secrets.token_hex(16), text, permitted=permitted,
                        )
                        delivered = result.get("status") in ("submitted", "in_flight", "queued")
                    else:
                        delivered = await driver(lease.address, lease.token, text, permitted=permitted) is True
                except (ClientError, OSError, RuntimeError, ValueError):
                    delivered = False
                finally:
                    self._sending_notices.discard(sending)
                if delivered:
                    self._notices.reconciliation_delivered(target.scope, ready)

    async def deliver_loop(self, binding: Any, session: DeliverySession) -> None:
        poll_delay = IN_FLIGHT_POLL_SECONDS
        while True:
            try:
                await session.identity_ready.wait()
                self._notices.abandon_submitting(self._target(session).scope)
                while session.identity_ready.is_set():
                    session.harness_changed.clear()
                    actor = self._target(session)
                    scope, token = actor.scope, actor.member_token
                    if self._held(scope):
                        deadline = self._hold_until.get(scope, 0)
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                        elif await self._maintain_disconnected_slot(actor):
                            with suppress(TimeoutError):
                                await asyncio.wait_for(session.harness_changed.wait(), 8)
                        else:
                            await session.harness_changed.wait()
                        continue
                    await self.sync_notifications(session)
                    self._requeue_denied(session, scope, actor.binding_epoch)
                    busy = await self._settle_in_flight(session)
                    if not busy and self._notices.has_reconciliations(scope, actor.binding_epoch):
                        await self._deliver_reconciliations(session, actor)
                    pending = self._notices.undecided(scope, epoch=actor.binding_epoch)
                    if busy and pending:
                        await self._grow_queued_batch(session, actor, pending)
                        pending = self._notices.undecided(scope, epoch=actor.binding_epoch)
                    blocked = busy
                    dispatched: set[int] = set()
                    for index, notice in enumerate(pending):
                        if notice["event_id"] in dispatched:
                            continue
                        self._bindings.require_session_binding(session.identity)
                        self._require_delivery_transport()
                        target = self._bindings.wake_target(session.identity)
                        if target is None or not target.wake_connected:
                            state = "waiting"
                        elif not self._bindings.wake_allowed(session.identity, notice):
                            state = "not_allowed"
                        elif blocked or target.lease is None:
                            state = "waiting"
                        else:
                            driver = self._drivers.get(target.lease.kind)
                            selected_ids = None
                            if (getattr(driver, "batch_tracking_available", False) or
                                    getattr(driver, "one_shot_batch_available", False)):
                                state, selected_ids = await self._hand_off(
                                    token, session, notice, following=pending[index + 1:]
                                )
                            else:
                                state, _ = await self._hand_off(token, session, notice)
                            if state == "in_flight":
                                slot = self._notices.dispatch_slot(target.lease.dispatch_key)
                                if slot is not None and slot.kind == "mention-batch":
                                    manifest = slot.confirmed or slot.candidate
                                    selected_ids = manifest[0] if manifest else ()
                            if selected_ids:
                                dispatched.update(selected_ids)
                            if state in ("submitted", "in_flight", "failed", "unknown"):
                                self._bindings.record_wake_outcome(
                                    session.identity,
                                    "submitted" if state == "in_flight" else state,
                                )
                            # A later order can go first. Its manifest owns the
                            # result, so leave this earlier information pending.
                            if selected_ids and notice["event_id"] not in selected_ids:
                                busy = state == "in_flight"
                                break
                        if state in ("in_flight", "busy"):
                            busy = True
                            blocked = True
                            if state == "busy":
                                state = "waiting"
                        elif state == "waiting":
                            blocked = True
                        self._notices.set_harness_state(
                            scope, notice["event_id"], state,
                            epoch=actor.binding_epoch, kind=notice.get("kind"),
                        )
                    if not busy:
                        control_waiting = await self._deliver_room_notices(
                            token, session
                        )
                        catch_up_waiting = await self.deliver_catch_up(token, session)
                        control_waiting = control_waiting or catch_up_waiting
                    else:
                        control_waiting = False
                    current = self._bindings.wake_target(session.identity)
                    lease = current.lease if current is not None else None
                    if lease is not None and (
                        busy or self._notices.dispatch_slot(lease.dispatch_key)
                    ):
                        try:
                            await asyncio.wait_for(
                                session.harness_changed.wait(), poll_delay
                            )
                            poll_delay = IN_FLIGHT_POLL_SECONDS
                        except TimeoutError:
                            poll_delay = min(8, poll_delay * 2)
                    elif lease is not None and (control_waiting or self._notices.has_reconciliations(scope, actor.binding_epoch)):
                        with suppress(TimeoutError):
                            await asyncio.wait_for(session.harness_changed.wait(), 5)
                    elif blocked or not pending:
                        await session.harness_changed.wait()
            except (ClientError, OSError, sqlite3.Error):
                await asyncio.sleep(1)

    def _orders_on(self, session: DeliverySession) -> bool:
        """Only the receiving account can opt in. Older stores have no setting."""
        owner = getattr(session, "owner_id", None)
        read = getattr(self._notices, "same_account_orders", None)
        if not owner or read is None:
            return False
        try:
            return read(owner) is True
        except sqlite3.Error:
            return False

    async def _hand_off(
        self, token: str, session: DeliverySession, notice: dict,
        *, following: list[dict] | None = None,
    ) -> tuple[str, tuple[int, ...] | None]:
        target = self._bindings.wake_target(session.identity)
        if target is None or not target.wake_connected or target.lease is None:
            return "waiting", None
        lease = target.lease
        driver = self._drivers.get(lease.kind)
        if driver is None:
            return "failed", None
        profile = (
            await self._bindings.verify_session_member(session.identity)
            if target.member_id is not None
            or getattr(driver, "delivery_mode", "steer") == "queue"
            else {}
        )
        if (
            target.binding_epoch > 1
            and profile.get("binding_epoch") != target.binding_epoch
        ):
            raise unavailable()
        await self._ensure_settlement(session, target, profile)
        if self._target(session) != target or target.member_token != token:
            session.harness_changed.set()
            return "waiting", None
        if notice.get("kind") == "dm":
            return await self._hand_off_dm(target, session, driver, notice), None
        one_shot = (following is not None and profile.get("wake_batches") is True
                    and is_integer(profile.get("binding_epoch"), 1)
                    and getattr(driver, "one_shot_batch_available", False))
        if one_shot:
            await asyncio.sleep(ONE_SHOT_COALESCE_SECONDS)
            current = self._notices.undecided(target.scope, epoch=target.binding_epoch)
            if not current or current[0]["event_id"] != notice["event_id"]:
                session.harness_changed.set()
                return "waiting", None
            following = current[1:]
        state, mention = await self._prepare_mention(target, session, notice)
        if mention is None:
            return state, None
        orders_on = self._orders_on(session)
        handling_supported = is_integer(profile.get("binding_epoch"), 1)
        if one_shot:
            assert following is not None
            batch, selected = await self._build_batch(
                target, session, [notice, *following], first=mention, orders_on=orders_on,
                one_shot=cast(OneShotBatchWakeDriver, driver),
            )
            if len(selected) > 1 or (selected and selected[0]["event_id"] != notice["event_id"]):
                result = await self._submit_one_shot_batch(
                    target, cast(OneShotBatchWakeDriver, driver), batch, selected,
                )
                if result != "fallback":
                    return result, batch.event_ids if result in ("submitted", "unknown", "failed") else None
        if (
            following is not None and handling_supported and profile.get("wake_batches") is True
            and getattr(driver, "batch_tracking_available", False)
        ):
            batch, selected = await self._build_batch(
                target, session, [notice, *following], first=mention, orders_on=orders_on
            )
            state = await self._submit_new_batch(
                target, cast(BatchWakeDriver, driver), batch, selected
            )
            if state != "fallback":
                return state, None
        prompt = wake_prompt(
            {**notice, "same_account": mention.same_account},
            mention.sender_role,
            mention.room_name,
            {"text": mention.body},
            {"version": mention.board_version, "rules": mention.rules, "protocol": mention.protocol},
            redelivered=mention.redelivered,
            handling_supported=handling_supported,
            orders_on=orders_on,
        )
        state = await self._submit(
            target,
            driver,
            "mention",
            mention.event_id,
            prompt,
            permitted=lambda: self._batch_permitted(target, [notice]),
            server_tracked=handling_supported,
        )
        return state, None

    async def _hand_off_dm(self, target, session, driver, notice) -> str:
        message_id, dm_id = notice["message_id"], notice["dm_id"]
        try:
            role = await self._sender_role(target.member_token, session, notice)
            page = await self._read_for_delivery(
                target, f"/dms/{dm_id}/messages",
                query={"after": message_id - 1, "limit": 1},
            )
        except ClientError as error:
            if error.code == "not_found":
                return "failed"
            if error.code == "binding_changed":
                return "waiting"
            raise

        messages = page.get("messages")
        if not isinstance(messages, list) or len(messages) != 1:
            return "failed"
        message = messages[0]
        if (
            not isinstance(message, dict)
            or message.get("message_id") != message_id
            or message.get("dm_id") != dm_id
            or message.get("sender_member_id") != notice["sender_member_id"]
            or not BOARD_TEXT(message.get("text"))
        ):
            return "failed"

        def permitted():
            return (
                (self._transport_ready is None or self._transport_ready())
                and self._bindings.wake_allowed(target.identity, notice)
            )

        same_account = (
            message.get("same_account") is True
            and target.member_id is not None
            and message["sender_member_id"] != target.member_id
        )
        reference = dm_prompt(
            {**notice, "same_account": same_account},
            clean(role, 200), orders_on=self._orders_on(session),
        )
        return await self._submit(
            target, driver, "dm", notice["event_id"], reference,
            permitted=permitted,
            dm_reference=reference,
        )

    async def _build_batch(
        self, target: WakeTarget, session: DeliverySession, notices: list[dict],
        *, first: WakeMention | None = None, one_shot: OneShotBatchWakeDriver | None = None,
        orders_on: bool = False, confirmed: tuple[tuple[int, ...], str] | None = None,
    ) -> tuple[WakeBatch, list[dict]]:
        # Read small windows concurrently, then select in original event order.
        builder = BatchBuilder(ordered=one_shot is not None, orders_on=orders_on)

        def append(mention: WakeMention) -> bool:
            nonlocal builder
            trial = copy.deepcopy(builder) if one_shot is not None else builder
            if not trial.append(mention):
                return False
            if one_shot is not None:
                assert target.lease is not None
                if not one_shot.batch_fits(target.lease.address, trial.build().text):
                    return False
                builder = trial
            return True
        if first is not None and not append(first):
            return builder.build(), []
        selected = notices[:1] if first is not None else []
        start = len(selected)
        while start < len(notices) and not builder.full:
            window = notices[start:start + 8]
            for index, notice in enumerate(window):
                if notice.get("kind") == "dm":
                    window = window[:index]
                    break
            if not window:
                break
            outcomes = await asyncio.gather(
                *(self._prepare_mention(target, session, notice) for notice in window)
            )
            for notice, (state, mention) in zip(window, outcomes, strict=True):
                if state == "waiting":
                    return builder.build(), selected
                if mention is not None:
                    if orders_on and confirmed is None and selected:
                        # Select orders first, leaving the other kind in the journal.
                        # Never reorder an already submitted batch.
                        if builder.order and mention.same_account is not True:
                            continue
                        if not builder.order and mention.same_account is True:
                            builder = BatchBuilder(ordered=one_shot is not None, orders_on=True)
                            selected = []
                    if not append(mention):
                        return builder.build(), selected
                    selected.append(notice)
                    if confirmed is not None and len(selected) == len(confirmed[0]):
                        # Never replace a queued prefix with newly rendered authority,
                        # even after restart, a setting change or a revoked mark.
                        prefix = builder.build()
                        if (prefix.event_ids, prefix.digest) != confirmed:
                            builder.full = True
                            return builder.build(), selected
                elif state == "not_allowed":
                    self._notices.set_harness_state(
                        target.scope, notice["event_id"], state, epoch=target.binding_epoch
                    )
                    if one_shot is not None:
                        return builder.build(), selected
                elif one_shot is not None:
                    return builder.build(), selected
            start += len(window)
        return builder.build(), selected

    async def _prepare_mention(
        self, target: WakeTarget, session: DeliverySession, notice: dict
    ) -> tuple[str, WakeMention | None]:
        token = target.member_token
        if not self._can_submit(target):
            return "waiting", None
        if not self._bindings.wake_allowed(session.identity, notice):
            return "not_allowed", None
        room = notice["room_id"]
        try:
            role, room_name = await self._names(token, session, notice)
            page = await self._read_for_delivery(
                target,
                f"/rooms/{room}/messages",
                query={
                    "after": notice["message_id"] - 1,
                    "limit": 1,
                    "delivery": "true",
                },
            )
            board = page.get("delivery_board")
            if board is None:
                board = await self._read_for_delivery(target, f"/rooms/{room}/board")
        except ClientError as exc:
            if exc.code == "binding_changed" or not self._can_submit(target):
                return "waiting", None
            if exc.code in (
                "unavailable",
                "not_registered",
                "unauthorized",
                "binding_displaced",
                "binding_unbound",
                "member_identity_changed",
            ):
                # A remote takeover may have committed before its hint reached us.
                # Let the worker verify authority again before deciding this notice.
                raise
            return "failed", None
        except OverflowError:
            return "failed", None
        if not self._can_submit(target):
            return "waiting", None
        self._bindings.require_session_binding(session.identity, target.revision)
        messages = page.get("messages") if isinstance(page, dict) else None
        message = next(
            (
                item
                for item in messages or []
                if isinstance(item, dict)
                and item.get("message_id") == notice["message_id"]
                and BOARD_TEXT(item.get("text"))
            ),
            None,
        )
        if message is None or not (
            isinstance(board, dict)
            and is_integer(board.get("version"), 1)
            and isinstance(board.get("rules"), str)
            and isinstance(board.get("protocol"), str)
        ):
            return "failed", None
        self._require_delivery_transport()
        if self._held(target.scope):
            return "waiting", None
        if not self._bindings.wake_allowed(session.identity, notice):
            return "not_allowed", None
        event_id = notice["event_id"]
        if self._notices.mention_handled(target.scope, event_id):
            return "skipped", None
        return "prepared", WakeMention(
            event_id, notice["message_id"], notice["sender_member_id"], role, room,
            room_name, board["version"], board["rules"], board["protocol"],
            message["text"], int(notice.get("redeliver_count") or 0) > 0,
            same_account=(
                message.get("same_account") is True
                and message.get("sender_member_id") == notice["sender_member_id"]
                and message.get("room_id") == room
                and target.member_id is not None and notice["sender_member_id"] != target.member_id
            ),
        )

    async def _deliver_room_notices(self, token: str, session: DeliverySession) -> bool:
        self._bindings.require_session_binding(session.identity)
        target = self._target(session)
        scope = target.scope
        if (
            target.member_token != token
            or self._held(scope)
            or not target.wake_connected
        ):
            return True
        lease = target.lease
        acting_by_room: dict[str, str] | None = None
        for notice in self._notices.pending_room_notices(scope):
            if self._bindings.wake_target(session.identity) != target or self._held(
                scope
            ):
                return True
            event_id = notice["event_id"]
            room_id = notice["room_id"]
            if not wakes_harness(notice["kind"]):
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            wake_scope = {"room_id": room_id, "sender_member_id": None}
            if not self._bindings.wake_allowed(session.identity, wake_scope):
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            if lease is None:
                return True
            driver = self._drivers.get(lease.kind)
            if driver is None:
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            try:
                if target.member_id is not None:
                    await self._bindings.verify_session_member(session.identity)
                revision = target.revision
                room = await self._read_for_delivery(target, f"/rooms/{room_id}")
            except ClientError as exc:
                if (
                    exc.code != "not_found"
                    or self._bindings.wake_target(session.identity) != target
                ):
                    return True
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            except OSError:
                return True
            guarded = notice["kind"] in LEADER_KINDS
            ranking = None
            acting = None
            if guarded:
                try:
                    ranking = await self._read_for_delivery(
                        target, f"/rooms/{room_id}/leadership/candidates"
                    )
                except ClientError as exc:
                    if exc.code not in OBSOLETE_CODES:
                        return True
                except OSError:
                    return True
            if ranking is None and notice["kind"] == "child_lease_due":
                if acting_by_room is None:
                    try:
                        acting_by_room = await self._acting_members(target)
                    except ClientError as exc:
                        if exc.code not in OBSOLETE_CODES:
                            return True
                        acting_by_room = {}
                    except OSError:
                        return True
                acting = acting_by_room.get(room_id)
            self._bindings.require_session_binding(session.identity, revision)
            self._require_delivery_transport()
            refreshed = self._bindings.wake_target(session.identity)
            if refreshed != target:
                return True
            current = (
                room.get("archived_at") is None
                and self._bindings.wake_allowed(session.identity, wake_scope)
                and (
                    "expires_at" not in notice
                    or room.get("expires_at") == notice["expires_at"]
                )
                and (
                    acting == target.member_id
                    if acting is not None
                    else not guarded or leadership_notice_is_current(ranking, notice)
                )
            )
            if current:
                state = await self._submit(
                    refreshed,
                    driver,
                    "control",
                    event_id,
                    wake_text(notice, ranking),
                    permitted=partial(
                        self._bindings.wake_allowed, session.identity, wake_scope
                    ),
                )
                if state in ("waiting", "busy"):
                    return True
                self._bindings.record_wake_outcome(
                    session.identity, "submitted" if state == "in_flight" else state
                )
            self._notices.mark_room_notice_attempted(scope, event_id)
        return False

    async def _read_for_delivery(self, target: WakeTarget, path: str, **kwargs) -> dict:
        if not self._can_submit(target):
            raise ClientError(
                "binding_changed", "The wake target changed during delivery"
            )
        return await self._upstream.request("GET", path, target.member_token, **kwargs)

    async def _acting_members(self, target: WakeTarget) -> dict[str, str]:
        page = await self._read_for_delivery(target, "/rooms")
        rooms = page.get("rooms") if isinstance(page, dict) else None
        acting: dict[str, str] = {}
        for summary in rooms if isinstance(rooms, list) else ():
            if not isinstance(summary, dict) or not is_uuid(summary.get("room_id")):
                continue
            leadership = summary.get("leadership")
            if isinstance(leadership, dict) and is_uuid(leadership.get("acting_member_id")):
                acting.setdefault(summary["room_id"], leadership["acting_member_id"])
        return acting

    def record_catch_up(
        self, session: DeliverySession, catch_up_notice_fn: Callable
    ) -> None:
        target = self._target(session)
        contact = self.contact_for(target.scope)
        pending = contact.pending
        assert pending is not None
        admits = partial(
            self._bindings.catch_up_permitted, session.identity, drivers=self._drivers
        )
        rooms = select_rooms(pending.rooms, admits)
        event_id = max(
            (
                entry.last_event_id
                for room_id, entry in pending.rooms.items()
                if admits(room_id)
            ),
            default=0,
        )
        if not rooms or not event_id:
            contact.pending = None
            return
        names = {
            room_id: self._notices.room_name(target.scope, room_id)
            for room_id, _ in rooms
        }
        notice = catch_up_notice_fn(event_id, pending, rooms, names)
        try:
            recorded = self._notices.record_local_notice(
                target.scope, notice, replaces=pending.replaces
            )
        except sqlite3.Error:
            recorded = False
        if not recorded:
            contact.pending = None
            return
        pending.notice = notice
        self._notice_output.emit(
            {key: val for key, val in notice.items() if key != "text"}
        )
        session.harness_changed.set()

    async def deliver_catch_up(self, token: str, session: DeliverySession) -> bool:
        target = self._target(session)
        contact = self.contact_for(target.scope)
        pending = contact.pending
        if pending is None or pending.notice is None:
            return False
        if self._clock() > pending.deadline:
            contact.pending = None
            return False
        lease = target.lease if target.wake_connected else None
        if lease is None:
            return False
        driver = self._drivers.get(lease.kind)
        if driver is None:
            contact.pending = None
            return False
        if target.member_id is not None:
            await self._bindings.verify_session_member(session.identity)
        self._bindings.require_session_binding(session.identity)
        refreshed = self._bindings.wake_target(session.identity)
        if (
            contact.pending is not pending
            or refreshed is None
            or refreshed.lease is not lease
        ):
            return False
        self._require_delivery_transport()
        notice = pending.notice

        def permitted():
            return self._clock() <= pending.deadline and all(
                self._bindings.wake_allowed(
                    session.identity,
                    {"room_id": row["room_id"], "sender_member_id": None},
                )
                for row in notice["rooms"]
            )

        if not permitted():
            contact.pending = None
            return False
        state = await self._submit(
            refreshed,
            driver,
            "catch-up",
            notice["event_id"],
            notice["text"],
            permitted=permitted,
        )
        if state not in ("busy", "waiting") and contact.pending is pending:
            contact.pending = None
        return state in ("busy", "waiting")
