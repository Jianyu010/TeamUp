"""Consume Server inbox hints and acknowledge events after local persistence."""

import asyncio
import logging
import sqlite3
from contextlib import suppress

from ._catch_up import Backlog, catch_up_notice
from ._desktop import PREVIEW_LIMIT, clean
from ._protocol import is_integer, is_string, is_uuid
from ._room_control_notices import drain_room_notices
from ._task_notices import drain_task_reminders
from ._upstream import unavailable
from .ipc import ClientError

TASK_REMINDER_POLL_INTERVAL = 1
ROOM_NOTICE_POLL_INTERVAL = 15


class InboxWatcher:
    def __init__(self, delivery, notices, notice_output, notifier, clock):
        self.delivery = delivery
        self._notices = notices
        self._notice_output = notice_output
        self._notifier = notifier
        self._clock = clock

    async def drain_with_hints(self, binding, session, lines, request, contact, room_changed):
        wake = session.inbox_changed
        reminder_wake = asyncio.Event()
        room_wake = asyncio.Event()
        heard = backlog = None
        if contact is not None:
            # Every SSE line, keepalives included, proves the Server is reachable.
            since, opened, backlog = contact.last_contact, self._clock(), Backlog()

            def heard():
                if contact.heard(self._clock()):
                    self._save_contact(session.scope, contact)

        reader = asyncio.create_task(
            self._read_hints(lines, wake, reminder_wake, room_wake, heard=heard)
        )
        reminders = asyncio.create_task(
            self.watch_task_reminders(binding, reminder_wake, request)
        )
        room_notices = asyncio.create_task(
            self._watch_room_notices(binding, session, room_wake, request, room_changed)
        )
        failure = None

        def watcher_finished(task):
            nonlocal failure
            if not task.cancelled() and (error := task.exception()) is not None:
                failure = error
                logging.getLogger(__name__).warning(
                    "Reconnecting the inbox after a notice watcher failed (%s)", type(error).__name__,
                )
                wake.set()

        for watcher in (reminders, room_notices):
            watcher.add_done_callback(watcher_finished)
        try:
            while True:
                wake.clear()
                if failure is not None:
                    raise unavailable() from failure
                await self._drain(binding.member_token, session, request, backlog, room_changed)
                if backlog is not None:
                    assert contact is not None
                    if contact.resumed(since, opened, self._clock(), backlog):
                        self.delivery.record_catch_up(session, catch_up_notice)
                    self._save_contact(session.scope, contact)
                    backlog = None
                if reader.done():
                    await reader
                    return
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
    async def _read_hints(lines, *wakes, heard=None):
        event = ""
        data = False
        try:
            async for line in lines:
                if heard is not None:
                    heard()
                if not line:
                    if event == "inbox_changed" and data:
                        for wake in wakes:
                            wake.set()
                    event, data = "", False
                elif line.startswith("event:"):
                    event = line.removeprefix("event:").removeprefix(" ")
                elif line.startswith("data:"):
                    data = True
        finally:
            for wake in wakes:
                wake.set()

    async def _drain(self, token, session, request, backlog, room_changed):
        scope = session.scope
        after = 0
        limit = 100
        kinds = "message,mention,dm,room_left"
        while True:
            try:
                page = await request(
                    "GET", "/inbox", token, query={"after": after, "limit": limit, "kinds": kinds}
                )
            except ClientError as exc:
                if exc.code == "invalid_request" and kinds.endswith(",room_left"):
                    # Servers from before the lifecycle upgrade still serve these kinds.
                    kinds = "message,mention,dm"
                    continue
                raise
            events = page.get("events")
            if not isinstance(events, list) or len(events) > limit:
                raise unavailable()
            ordinary = []
            hinted_rooms = set()
            for event in events:
                if (
                    not isinstance(event, dict)
                    or not is_integer(event.get("event_id"), after + 1, 2**63 - 1)
                    or event.get("kind") not in ("message", "mention", "dm", "room_left")
                ):
                    raise unavailable()
                event_id = event["event_id"]
                after = event_id
                if event["kind"] in ("message", "mention"):
                    if backlog is not None:
                        backlog.add(event)
                    message = event.get("message")
                    if isinstance(message, dict) and is_uuid(room_id := message.get("room_id")):
                        hinted_rooms.add(room_id)
                if event["kind"] == "message":
                    ordinary.append(event_id)
                    continue
                await self._ack_room_messages(token, request, ordinary)
                ordinary = []
                if event["kind"] == "room_left":
                    room_id = event.get("room_id")
                    if not is_uuid(room_id):
                        raise unavailable()
                    if self.record_departure(scope, event_id, room_id):
                        room_changed(room_id, departed=True)
                elif event["kind"] == "dm":
                    # A DM notice is typed and body-free: no desktop or wake
                    # pipeline, and no session authorization change.
                    notice = _dm_notice(event)
                    if self._notices.record(scope, notice):
                        self._notice_output.emit(notice)
                elif event["kind"] == "mention":
                    notice = _notice(event)
                    text = event["message"].get("text")
                    preview = clean(text, PREVIEW_LIMIT) if is_string(text, limit=8_000) else ""
                    self.delivery.enqueue_mention(session, notice, preview)
                await self._ack_inbox_event(token, request, event_id)
            await self._ack_room_messages(token, request, ordinary)
            for room_id in hinted_rooms:
                room_changed(room_id)
            if len(events) < limit:
                return

    async def _ack_room_messages(self, token, request, event_ids):
        if len(event_ids) > 1:
            try:
                receipt = await request(
                    "POST", "/inbox/ack", token, body={"event_ids": event_ids}
                )
            except ClientError as exc:
                if exc.code not in ("not_found", "board_ack_required"):
                    raise
            else:
                acknowledged = receipt.get("event_ids")
                if (
                    receipt.keys() != {"event_ids"}
                    or not isinstance(acknowledged, list)
                    or any(type(event_id) is not int for event_id in acknowledged)
                    or acknowledged != event_ids
                ):
                    raise unavailable()
                return
        for event_id in event_ids:
            await self._ack_inbox_event(token, request, event_id)

    @staticmethod
    async def _ack_inbox_event(token, request, event_id):
        try:
            await request("POST", f"/inbox/{event_id}/ack", token)
        except ClientError as exc:
            # An expired event is already gone; keep draining the rest.
            if exc.code != "not_found":
                raise

    def record_departure(self, scope, event_id, room_id):
        if not self._notices.record_departure(scope, event_id, room_id):
            return False
        self._notice_output.emit(
            {"kind": "room_left", "event_id": event_id, "room_id": room_id}
        )
        return True


def _notice(event):
    message = event.get("message")
    if (
        not isinstance(message, dict)
        or not is_uuid(message.get("room_id"))
        or not is_integer(message.get("message_id"), 1, 2**63 - 1)
        or not is_uuid(message.get("sender_member_id"))
    ):
        raise unavailable()
    return {
        "event_id": event["event_id"],
        "room_id": message["room_id"],
        "message_id": message["message_id"],
        "sender_member_id": message["sender_member_id"],
    }


def _dm_notice(event):
    message = event.get("message")
    if (
        not isinstance(message, dict)
        or not is_uuid(message.get("dm_id"))
        or not is_integer(message.get("message_id"), 1, 2**63 - 1)
        or not is_uuid(message.get("sender_member_id"))
    ):
        raise unavailable()
    return {
        "event_id": event["event_id"],
        "kind": "dm",
        "dm_id": message["dm_id"],
        "message_id": message["message_id"],
        "sender_member_id": message["sender_member_id"],
    }
