"""Native implementation of the bound communication contracts."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from teamup_client._inbox import InboxWatcher
from teamup_client.communication import Signal, TextMessage
from teamup_client.ipc import ClientError
from teamup_client.providers.native import NativeInbox, NativeSender, NativeWatcher

ROOM = "00000000-0000-4000-8000-000000000001"
AUTHOR = "00000000-0000-4000-8000-000000000002"
PEER = "00000000-0000-4000-8000-000000000003"
MESSAGE = TextMessage(ROOM, "wake-9", "Ready", (PEER, AUTHOR))


@pytest.mark.parametrize("durable", [True, False])
def test_sender_uses_one_path_and_preserves_addressing(durable):
    receipt = {"message_id": 42}
    submit = AsyncMock(return_value=receipt if durable else None)
    request = AsyncMock(return_value=receipt)
    sender = NativeSender(request, "bound", submit, 9)
    assert asyncio.run(sender.send_message(MESSAGE)) == receipt
    body = {
        "text": "Ready",
        "client_message_id": "wake-9",
        "mention_member_ids": [PEER, AUTHOR],
        "wake_event_id": 9,
    }
    submit.assert_awaited_once_with({"room_id": ROOM, **body})
    if durable:
        request.assert_not_awaited()
    else:
        request.assert_awaited_once_with(
            "POST", f"/rooms/{ROOM}/messages", "bound", body=body
        )


@pytest.mark.parametrize(
    "code", ["command_outcome_unknown", "board_ack_required", "conflict"]
)
def test_no_direct_post_after_a_failed_command(code):
    request = AsyncMock()
    failure = ClientError(code, "failed")
    sender = NativeSender(request, "bound", AsyncMock(side_effect=failure), 9)
    with pytest.raises(ClientError) as exc:
        asyncio.run(sender.send_message(MESSAGE))
    assert exc.value is failure
    request.assert_not_awaited()


def test_watcher_separates_contact_from_complete_change_frames():
    async def lines():
        for line in (
            ": ready",
            "event: inbox_changed",
            "",
            "data: {}",
            "",
            "event: inbox_changed",
            "data: {}",
            "",
        ):
            yield line

    @asynccontextmanager
    async def events(token):
        assert token == "bound"
        yield lines()

    async def run():
        watcher = NativeWatcher(SimpleNamespace(events=events), "bound")
        async with watcher.watch_changes() as signals:
            return [signal async for signal in signals]

    assert asyncio.run(run()) == [Signal.CONTACT] * 7 + [Signal.CHANGED]


def test_page_is_read_only_and_rejects_repeated_cursor():
    events = [{"kind": "message", "event_id": n} for n in range(1, 101)]
    request = AsyncMock(return_value={"events": events})
    inbox = NativeInbox(request, "bound")
    page = asyncio.run(inbox.read_changes(None))
    assert page.continuation == 100
    assert [change.event_id for change in page.changes] == list(range(1, 101))
    with pytest.raises(ClientError) as error:
        asyncio.run(inbox.read_changes(page.continuation))
    assert error.value.code == "unavailable"
    assert request.await_args.kwargs["query"]["after"] == 100
    assert [call.args for call in request.await_args_list] == [
        ("GET", "/inbox", "bound")
    ] * 2


def test_failed_persistence_leaves_mention_available_on_reconnect():
    event = {
        "kind": "mention",
        "event_id": 7,
        "message": {
            "message_id": 4,
            "room_id": ROOM,
            "sender_member_id": AUTHOR,
            "text": "Ready",
        },
    }
    actions = []

    async def request(method, path, token, **kwargs):
        actions.append((method, path))
        return {"events": [event]} if method == "GET" else {}

    def enqueue(session, notice, preview):
        assert notice["sender_member_id"] == AUTHOR and preview == "Ready"
        if len(actions) == 1:
            raise OSError("storage unavailable")
        actions.append("persisted")

    watcher = InboxWatcher(
        SimpleNamespace(enqueue_mention=enqueue), None, None, None, None
    )

    async def drain():
        await watcher._drain(
            NativeInbox(request, "bound"), None, None, lambda room: None
        )

    with pytest.raises(OSError):
        asyncio.run(drain())
    asyncio.run(drain())
    assert actions == [
        ("GET", "/inbox"),
        ("GET", "/inbox"),
        "persisted",
        ("POST", "/inbox/7/ack"),
    ]


def test_arrival_kind_negotiation_and_persist_before_ack():
    event = {
        "kind": "member_joined", "event_id": 7, "member_id": AUTHOR, "room_id": ROOM,
        "recipient_membership_id": "f" * 32, "role_description": "X" * 200,
    }
    for drops in (1, 2):
        request = AsyncMock(side_effect=[
            *[ClientError("invalid_request", "Unsupported kind") for _ in range(drops)],
            {"events": []}, {"events": []},
        ])
        inbox = NativeInbox(request, "bound")
        asyncio.run(inbox.read_changes(None))
        asyncio.run(inbox.read_changes(None))
        kinds = [call.kwargs["query"]["kinds"] for call in request.await_args_list]
        expected = ["message,mention,dm,room_left,member_joined",
                    "message,mention,dm,room_left", "message,mention,dm"]
        assert kinds == expected[:drops + 1] + [expected[drops]]
    request = AsyncMock(side_effect=ClientError("unauthorized", "Denied"))
    with pytest.raises(ClientError):
        asyncio.run(NativeInbox(request, "bound").read_changes(None))
    assert request.await_count == 1

    actions = []

    async def request_event(method, path, token, **kwargs):
        actions.append(path)
        return {"events": [event]}

    def record(scope, generation, notice):
        assert generation == event["recipient_membership_id"]
        assert notice == {k: v for k, v in event.items() if k != "recipient_membership_id"}
        if len(actions) == 1:
            raise OSError("storage unavailable")
        actions.append("persisted")

    watcher = InboxWatcher(None, SimpleNamespace(record_arrival=record), None, None, None)

    async def drain():
        await watcher._drain(
            NativeInbox(request_event, "bound"), SimpleNamespace(scope="one"), None, None
        )

    with pytest.raises(OSError):
        asyncio.run(drain())
    asyncio.run(drain())
    assert actions == ["/inbox", "/inbox", "persisted", "/inbox/7/ack"]
    event["recipient_membership_id"] = None
    with pytest.raises(ClientError):
        asyncio.run(drain())
    assert actions[-1] == "/inbox"
