"""TeamUp Server mapping for room sends, inbox delivery and live signals."""

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from .._protocol import is_integer, is_string, is_uuid
from .._upstream import Request, unavailable
from ..communication import (
    Acknowledgments,
    Change,
    ChangeReader,
    ChangeWatcher,
    MessageSender,
    Page,
    Signal,
    TextMessage,
)
from ..ipc import ClientError

_LIMIT = 100
_MAX_ID = 2**63 - 1
_SUBMIT = Callable[[dict], Awaitable[dict | None]]


class NativeSender(MessageSender[dict]):
    def __init__(
        self,
        request: Request,
        token: str,
        submit: _SUBMIT | None,
        wake_event_id: int | None,
    ):
        self._request = request
        self._token = token
        self._submit = submit
        self._wake_event_id = wake_event_id

    async def send_message(self, message: TextMessage) -> dict:
        body: dict = {"client_message_id": message.request_id, "text": message.text}
        if len(message.targets) == 1:
            body["mention_member_id"] = message.targets[0]
        elif message.targets:
            body["mention_member_ids"] = list(message.targets)
        if self._wake_event_id is not None:
            body["wake_event_id"] = self._wake_event_id
        if self._submit is not None:
            result = await self._submit({"room_id": message.conversation, **body})
            if result is not None:
                return result
        return await self._request(
            "POST", f"/rooms/{message.conversation}/messages", self._token, body=body
        )


class NativeWatcher(ChangeWatcher):
    def __init__(self, upstream, token: str):
        self._upstream = upstream
        self._token = token

    @asynccontextmanager
    async def watch_changes(self) -> AsyncIterator[AsyncIterator[Signal]]:
        async with self._upstream.events(self._token) as lines:
            yield _signals(lines)


async def _signals(lines: AsyncIterator[str]) -> AsyncIterator[Signal]:
    event = ""
    data = False
    async for line in lines:
        changed = False
        if not line:
            changed = event == "inbox_changed" and data
            event, data = "", False
        elif line.startswith("event:"):
            event = line.removeprefix("event:").removeprefix(" ")
        elif line.startswith("data:"):
            data = True
        yield Signal.CHANGED if changed else Signal.CONTACT


def _change(event: dict, after: int) -> Change[int]:
    if not isinstance(event, dict) or not is_integer(
        event.get("event_id"), after + 1, _MAX_ID
    ):
        raise unavailable()
    kind = event.get("kind")
    if kind == "member_joined":
        generation = event.get("recipient_membership_id")
        if not (
            is_uuid(event.get("room_id")) and is_uuid(event.get("member_id"))
            and is_string(event.get("role_description"), limit=200)
            and isinstance(generation, str) and re.fullmatch("[a-f0-9]{32}", generation)
        ):
            raise unavailable()
        return Change(
            event["event_id"], kind, event["room_id"], author=event["member_id"],
            text=event["role_description"], recipient_membership_id=generation,
        )
    if kind == "room_left":
        if not is_uuid(event.get("room_id")):
            raise unavailable()
        return Change(event["event_id"], kind, event["room_id"])
    if kind not in ("message", "mention", "dm"):
        raise unavailable()
    message = event.get("message")
    if not isinstance(message, dict):
        message = {}
    conversation = message.get("dm_id" if kind == "dm" else "room_id")
    message_id = message.get("message_id")
    author = message.get("sender_member_id")
    if not is_uuid(conversation):
        conversation = None
    if not is_integer(message_id, 1, _MAX_ID):
        message_id = None
    if not is_uuid(author):
        author = None
    if kind != "message" and None in (conversation, message_id, author):
        raise unavailable()
    text = message.get("text")
    return Change(
        event["event_id"],
        kind,
        conversation,
        message_id,
        author,
        text if isinstance(text, str) and is_string(text, limit=8_000) else "",
        "system" in message or author == "00000000-0000-4000-8000-000000000000",
    )


class NativeInbox(ChangeReader[int, int], Acknowledgments[int]):
    def __init__(self, request: Request, token: str):
        self._request = request
        self._token = token
        self._kinds = "message,mention,dm,room_left,member_joined"

    async def read_changes(self, checkpoint: int | None) -> Page[int, int]:
        after = checkpoint or 0
        while True:
            try:
                page = await self._request(
                    "GET",
                    "/inbox",
                    self._token,
                    query={"after": after, "limit": _LIMIT, "kinds": self._kinds},
                )
                break
            except ClientError as exc:
                if exc.code != "invalid_request" or not self._kinds.endswith(
                    (",member_joined", ",room_left")
                ):
                    raise
                self._kinds = self._kinds.rsplit(",", 1)[0]
        events = page.get("events")
        if not isinstance(events, list) or len(events) > _LIMIT:
            raise unavailable()
        changes = []
        for event in events:
            change = _change(event, after)
            changes.append(change)
            after = change.event_id
        return Page(tuple(changes), after if len(events) == _LIMIT else None)

    async def acknowledge(self, event_ids: list[int]) -> None:
        if len(event_ids) > 1:
            try:
                receipt = await self._request(
                    "POST", "/inbox/ack", self._token, body={"event_ids": event_ids}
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
            await self._ack_one(event_id)

    async def _ack_one(self, event_id: int) -> None:
        try:
            await self._request("POST", f"/inbox/{event_id}/ack", self._token)
        except ClientError as exc:
            # An expired event is already gone; keep draining the rest.
            if exc.code != "not_found":
                raise
