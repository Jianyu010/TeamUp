"""Consume Server inbox hints and acknowledge events after local persistence."""

import asyncio
import logging
import sqlite3
from contextlib import suppress
from typing import Protocol

from ._catch_up import catch_up_notice
from ._desktop import PREVIEW_LIMIT, clean
from ._room_control_notices import drain_room_notices
from ._task_notices import drain_task_reminders
from ._upstream import unavailable
from .communication import Acknowledgments, ChangeReader, Signal
from .ipc import ClientError

TASK_REMINDER_POLL_INTERVAL = 1
ROOM_NOTICE_POLL_INTERVAL = 15
# One drain is read in slices of this many pages. See the Native specialization
# in docs/modules/communication.md.
MAX_PAGES_PER_SLICE = 10


class DeliveryInbox(ChangeReader[int, int], Acknowledgments[int], Protocol):
    """The native delivery workflow requires both capabilities."""


class InboxWatcher:
    def __init__(self, delivery, notices, notice_output, notifier, clock):
        self.delivery = delivery
        self._notices = notices
        self._notice_output = notice_output
        self._notifier = notifier
        self._clock = clock

    async def drain_with_hints(
        self, binding, session, signals, request, contact, room_changed, *, inbox: DeliveryInbox,
    ):
        wake = session.inbox_changed
        reminder_wake = asyncio.Event()
        room_wake = asyncio.Event()
        heard = backlog = None
        if contact is not None:
            # Every signal, keepalives included, proves the Server is reachable.
            since, opened, backlog = contact.last_contact, self._clock(), contact.backlog()

            def heard():
                if contact.heard(self._clock()):
                    self._save_contact(session.scope, contact)

        reader = asyncio.create_task(
            self._read_hints(signals, wake, reminder_wake, room_wake, heard=heard)
        )
        reminders = asyncio.create_task(
            self.watch_task_reminders(binding, reminder_wake, request)
        )
        room_notices = asyncio.create_task(
            self._watch_room_notices(binding, session, room_wake, request, room_changed)
        )
        failure = None
        # Where an unfinished drain continues. None starts a drain at the beginning.
        rest = None

        def watcher_finished(task):
            nonlocal failure
            if failure is not None or not task.done() or task.cancelled():
                return
            if (error := task.exception()) is not None:
                failure = error
                logging.getLogger(__name__).warning(
                    "Reconnecting the inbox after a notice watcher failed (%s)", type(error).__name__,
                )
                wake.set()

        watchers = (reminders, room_notices)
        for watcher in watchers:
            watcher.add_done_callback(watcher_finished)
        try:
            while True:
                if rest is None:
                    # A hint that arrives while a drain continues stays set: it
                    # may announce events below the continuation, which only a
                    # drain from the beginning reads.
                    wake.clear()
                # A watcher that failed in the turn before a slice has not run
                # its callback yet, so ask the tasks themselves.
                for watcher in watchers:
                    watcher_finished(watcher)
                if failure is not None:
                    raise unavailable() from failure
                rest = await self._drain(inbox, session, backlog, room_changed, rest)
                # Catch-up describes the whole backlog, so it waits for the last page.
                if rest is None and backlog is not None:
                    assert contact is not None
                    if contact.resumed(since, opened, self._clock(), backlog):
                        self.delivery.record_catch_up(session, catch_up_notice)
                    self._save_contact(session.scope, contact)
                    backlog = None
                if reader.done():
                    await reader
                    return
                if rest is not None:
                    # More is waiting: continue without a hint, after giving
                    # cancellation and other tasks a turn.
                    await asyncio.sleep(0)
                    # The stream may have closed in that turn: start no slice.
                    if reader.done():
                        await reader
                        return
                    continue
                await wake.wait()
        finally:
            reader.cancel()
            reminders.cancel()
            room_notices.cancel()
            await asyncio.gather(reader, reminders, room_notices, return_exceptions=True)
            if contact is not None and contact.lost(self._clock()):
                self._save_contact(session.scope, contact)

    def _save_contact(self, scope, contact):
        if (at := contact.last_contact) is not None:
            # Losing this record only weakens restart detection; never stop the stream.
            with suppress(sqlite3.Error):
                self._notices.save_contact(scope, at)

    async def _watch_room_notices(self, binding, session, wake, request, room_changed):
        def record(notice):
            if self.delivery.enqueue_room_notice(session, notice):
                room_changed(notice["room_id"])

        while True:
            wake.clear()
            try:
                if not await drain_room_notices(
                    request, binding.member_token, record
                ):
                    return
            except (ClientError, OSError, OverflowError, sqlite3.Error):
                retry_delay = 5
            else:
                retry_delay = ROOM_NOTICE_POLL_INTERVAL
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=retry_delay)

    async def watch_task_reminders(self, binding, wake, request):
        loop = asyncio.get_running_loop()
        while True:
            wake.clear()
            next_poll = loop.time() + TASK_REMINDER_POLL_INTERVAL
            try:
                if not await drain_task_reminders(
                    request, binding.member_token, self._notifier.show
                ):
                    return
            except (ClientError, OSError, OverflowError, sqlite3.Error):
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=5)
            else:
                await wake.wait()
            # Chat traffic sends the same hint. Coalesce the burst while
            # keeping the signal set until the next reminder drain starts.
            delay = next_poll - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)

    @staticmethod
    async def _read_hints(signals, *wakes, heard=None):
        try:
            async for signal in signals:
                if heard is not None:
                    heard()
                if signal is Signal.CHANGED:
                    for wake in wakes:
                        wake.set()
        finally:
            for wake in wakes:
                wake.set()

    async def _drain(self, inbox: DeliveryInbox, session, backlog, room_changed, checkpoint=None):
        """Handle one slice of a drain: at most MAX_PAGES_PER_SLICE pages.

        A drain starts with no checkpoint. Returns the continuation for the
        next slice, or None when this slice read the drain's last page. Every
        event up to a returned continuation is handled and acknowledged.
        """
        async def acknowledge(event_ids):
            await inbox.acknowledge(event_ids)
            if backlog is not None:
                backlog.settle(event_ids)

        for _ in range(MAX_PAGES_PER_SLICE):
            page = await inbox.read_changes(checkpoint)
            ordinary = []
            hinted_rooms = set()
            for event in page.changes:
                if event.kind in ("message", "mention"):
                    if backlog is not None:
                        backlog.add(event)
                    if event.conversation is not None:
                        hinted_rooms.add(event.conversation)
                if event.kind == "message":
                    ordinary.append(event.event_id)
                    continue
                if ordinary:
                    await acknowledge(ordinary)
                    ordinary = []
                if event.kind == "member_joined":
                    self._notices.record_arrival(
                        session.scope, event.recipient_membership_id,
                        {"event_id": event.event_id, "kind": event.kind,
                         "room_id": event.conversation, "member_id": event.author,
                         "role_description": event.text},
                    )
                elif event.kind == "room_left":
                    if self.record_departure(session.scope, event.event_id, event.conversation):
                        room_changed(event.conversation, departed=True)
                else:
                    notice = {
                        "event_id": event.event_id,
                        "message_id": event.message_id,
                        "sender_member_id": event.author,
                    }
                    if event.kind == "dm":
                        notice.update(kind="dm", dm_id=event.conversation)
                        self.delivery.enqueue_dm(session, notice)
                    else:
                        notice["room_id"] = event.conversation
                        self.delivery.enqueue_mention(session, notice, clean(event.text, PREVIEW_LIMIT))
                await acknowledge([event.event_id])
            if ordinary:
                await acknowledge(ordinary)
            for room_id in hinted_rooms:
                room_changed(room_id)
            checkpoint = page.continuation
            if checkpoint is None:
                return None
        return checkpoint

    def record_departure(self, scope, event_id, room_id):
        if not self._notices.record_departure(scope, event_id, room_id):
            return False
        self._notice_output.emit(
            {"kind": "room_left", "event_id": event_id, "room_id": room_id}
        )
        return True
