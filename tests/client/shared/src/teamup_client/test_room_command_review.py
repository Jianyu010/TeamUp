"""Review findings on step 1 of the durable room command outcomes (#1001).

Contract: docs/modules/room-sync.md, "Durable room command outcomes". Each case was red on
f896e51425b6b561e2c67241a5ff6fffc99b1256, except where its text says that it guards what
already works. The older Client is the real v0.5.3 room store, kept as test data.
"""

import asyncio

import pytest
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError
from teamup_mcp.main import outcome_support_hint
from test_room_command_outcomes import (
    SCOPE,
    older_store,
    posts,
    row,
    stage_full_send,
    text_of,
)
from test_room_commands import MEMBER, PARAMS, ROOM, TASK, Binding, Server, send

KEYED = {
    "teamup_send_message": {"client_message_id": "key-1", "text": "Hello"},
    "teamup_create_task": {"client_task_id": "key-1", "title": "Survey"},
    "teamup_report_progress": {"task_id": TASK, "client_progress_id": "key-1", "note": "Half done"},
    "teamup_join_room": {"client_request_id": "key-1"},
    "teamup_leave_room": {"client_request_id": "key-1"},
}


def refused(server, store, **overrides):
    with pytest.raises(ClientError) as heard:
        asyncio.run(send(server.client(store), **overrides))
    return heard.value


def failed_read(server, store):
    """An outage at the first read: the message stays unsent, for a later try."""
    answer = server.request

    async def outage(method, path, token, **options):
        raise ClientError("unavailable", "the Server is away")

    server.request = outage
    error = refused(server, store)
    server.request = answer
    assert error.disposition["state"] == "temporary"


def test_the_text_of_a_message_an_older_client_blocked_after_a_failed_read_is_erased(tmp_path):
    """The failed read left a reason of its own. The block came from the older Client, which
    records none, so the row counts as a legacy block: no text, no replay, the key kept."""
    socket_path, server = tmp_path / "client.sock", Server()
    with open_room_store(socket_path) as store:
        stage_full_send(store, server, SCOPE)
        failed_read(server, store)
        operation = row(store).operation_id
    with older_store().open_room_store(socket_path) as older:
        older.block_command(operation)
    for _ in range(2):
        with open_room_store(socket_path) as store:
            blocked = row(store)
            assert blocked.operation_id == operation and blocked.blocked
            assert blocked.request is None, "the text is still in the store"
            error = refused(server, store)
            assert error.disposition == {
                "state": "refused", "reason": "legacy_unclassified", "holds_slot": False, "can_retry": False,
                "can_withdraw": False, "can_stop_trying": False,
            }
    assert posts(server) == 0


def test_a_failed_read_alone_never_costs_the_text(tmp_path):
    """Guards what already works: without the older Client's block, reopening keeps the
    message, and the same request sends it once."""
    socket_path, server = tmp_path / "client.sock", Server()
    with open_room_store(socket_path) as store:
        stage_full_send(store, server, SCOPE)
        failed_read(server, store)
    with open_room_store(socket_path) as store:
        assert text_of(row(store)) == PARAMS["text"]
        assert asyncio.run(send(server.client(store)))["message_id"] == 1
    assert posts(server) == len(server.messages) == 1


@pytest.mark.parametrize("ending", ["late_receipt", "access_lost"])
def test_nobody_is_told_to_repeat_a_command_an_older_client_ended_after_a_board_change(tmp_path, ending):
    """The reason ``board_changed`` can outlive the recovery. State and ``can_retry`` decide."""
    socket_path, server = tmp_path / "client.sock", Server()
    with open_room_store(socket_path) as store, older_store().open_room_store(socket_path) as older:
        staged = stage_full_send(store, server, SCOPE)
        assert store.mark_command_dispatch(staged)
        store.board_changed(staged.operation_id)
        if ending == "late_receipt":
            older.save_command_receipt(
                staged.operation_id, {"kind": "send_message", "room_id": ROOM, "message_id": 1}
            )
        else:
            older.invalidate_commands("profile", "account", MEMBER, room_id=ROOM)
        error = refused(server, store)
    assert error.disposition["state"] == ("confirmed" if ending == "late_receipt" else "unknown")
    assert error.disposition["can_retry"] is False
    arguments = {"room_id": ROOM, **KEYED["teamup_send_message"]}
    hint = outcome_support_hint("teamup_send_message", arguments, error.code, error.disposition)
    assert "acknowledge" not in hint and "repeat" not in hint, hint
    if ending == "access_lost":
        assert "Do not resend" in hint
    assert posts(server) == 0


def test_a_command_that_can_still_be_recovered_keeps_the_board_advice():
    """Guards what already works."""
    waiting = {"state": "unknown", "reason": "board_changed", "holds_slot": False, "can_retry": True}
    for tool, arguments in KEYED.items():
        hint = outcome_support_hint(tool, {"room_id": ROOM, **arguments}, "command_outcome_unknown", waiting)
        assert "acknowledge the Board" in hint and "same call" in hint


@pytest.mark.parametrize("tool", KEYED)
def test_every_call_with_a_key_hears_that_a_final_refusal_used_it_up(tool):
    arguments = {"room_id": ROOM, **KEYED[tool]}
    final = {"state": "refused", "reason": "access_lost", "holds_slot": False, "can_retry": False}
    hint = outcome_support_hint(tool, arguments, "not_found", final)
    assert "key is used up" in hint and "new key" in hint, hint
    for code, disposition in (
        ("command_outcome_unknown", {**final, "state": "unknown", "reason": "outcome_unknown", "can_retry": True}),
        ("command_outcome_unknown", {**final, "state": "unknown"}),
        ("unavailable", {**final, "state": "temporary", "reason": "unavailable", "can_retry": True}),
        ("board_ack_required", {**final, "reason": "board_ack_required", "can_retry": True}),
    ):
        assert "used up" not in outcome_support_hint(tool, arguments, code, disposition), disposition


def test_a_call_without_a_key_hears_nothing_about_keys():
    """Guards what already works."""
    final = {"state": "refused", "reason": "access_lost", "holds_slot": False, "can_retry": False}
    for tool, arguments in (("teamup_finish_task", {"task_id": TASK}), ("teamup_join_room", {})):
        assert "key" not in outcome_support_hint(tool, {"room_id": ROOM, **arguments}, "not_found", final)


def test_a_waiting_message_never_hears_another_messages_outcome(tmp_path):
    """An uncertain message holds the slot and the room data names no Board version. The next
    message was never queued, so it is only waiting. The first one stays recoverable."""
    server = Server()
    with open_room_store(tmp_path / "client.sock") as store:
        server.fail_after_commit = True
        assert refused(server, store).code == "command_outcome_unknown"
        first, board = row(store), server.version
        server.version = None
        error = refused(server, store, client_message_id="send-2", text="Another message")
        assert error.code == "command_pending"
        assert error.disposition == {
            "state": "temporary", "reason": "command_pending", "holds_slot": False, "can_retry": True,
            "can_withdraw": False, "can_stop_trying": False,
        }
        assert row(store) == first, "the waiting message changed the first one"
        server.version = board
        client = server.client(store)
        assert asyncio.run(send(client))["message_id"] == 1
        second = asyncio.run(
            client.execute(Binding(), "send_message", {**PARAMS, "client_message_id": "send-2", "text": "Another message"})
        )
        assert second["message_id"] == 2
    assert [message["text"] for message in server.messages] == [PARAMS["text"], "Another message"]
