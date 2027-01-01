"""What a chat reads when a room call was refused or is unsettled (#1102, F6).

The state of the call reaches the chat twice: as data in ``_meta`` and as one plain sentence in
the text, because some apps show only the text (docs/modules/room-sync.md). The adapter gets the
error from a local socket here, as it does from a real Client.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import tempfile
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from teamup_client._local import listen
from teamup_mcp import main

ROOM = "12345678-1234-4567-abcd-123456789abc"
TASK = "12345678-1234-4567-abcd-123456789abd"
SEND = ("teamup_send_message", {"room_id": ROOM, "client_message_id": "key-1", "text": "the private draft"})
ACKNOWLEDGE = ("teamup_ack_board", {"room_id": ROOM, "version": 3})
CLOSE = ("teamup_finish_task", {
    "room_id": ROOM, "task_id": TASK, "outcome": "stale", "outcome_reason": "Owner left", "expected_version": 2,
})
# The Client reports no action flag in these cases, and a missing flag counts as false
# (mcp-client-v1.md, "Results").
FLAGS = {"can_withdraw": False, "can_stop_trying": False}
NOT_KNOWN = "The state of this call is not known here. Check before you repeat it."
UNKNOWN = "The room command outcome is unknown. Do not post again."


def outcome(state, reason, *, can_retry, holds_slot=False):
    return {"state": state, "reason": reason, "holds_slot": holds_slot, "can_retry": can_retry}


def refuse(call, error):
    """The tool result for a call that the Client answers with this error."""
    name, arguments = call

    async def serve(reader, writer):
        request = json.loads(await reader.readline())
        mine = f"teamup_{request['method']}" == name
        writer.write(json.dumps({"error": error} if mine else {"result": {}}).encode() + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def run(socket_path):
        server = main.create_mcp(str(socket_path), secrets.token_urlsafe(32))
        async with (
            listen(socket_path, serve),
            create_connected_server_and_client_session(server) as session,
        ):
            return await session.call_tool(name, arguments)

    with tempfile.TemporaryDirectory() as directory:
        result = asyncio.run(run(Path(directory) / "client.sock"))
    assert result.isError
    (content,) = result.content
    return content.text, result.meta


# What the Client really says for each state, and what the adapter adds to it. The whole text is
# compared: it says the state once, and says what to do about a repeat without a contradiction.
CASES = {
    "refused for good, with a key": (
        SEND, "forbidden", "The acting member has no room leadership",
        outcome("refused", "access_lost", can_retry=False),
        "State: refused. This key is used up. A new message needs a new key.",
    ),
    "refused for good, without a key": (
        ACKNOWLEDGE, "not_found", "Resource missing or inaccessible",
        outcome("refused", "access_lost", can_retry=False),
        "State: refused. Do not repeat this call.",
    ),
    "the key belongs to another request": (
        SEND, "conflict", "The room command retry key refers to a different request",
        outcome("refused", "key_mismatch", can_retry=False),
        "State: refused.",
    ),
    "refused until the Board is acknowledged": (
        SEND, "board_ack_required", "Confirm the current board before exchanging messages",
        outcome("refused", "board_ack_required", can_retry=True),
        "State: refused. You may repeat this same call after that.",
    ),
    "acknowledged before it was read": (
        ACKNOWLEDGE, "board_read_required", "Read the current board before acknowledging it",
        outcome("refused", "board_read_required", can_retry=True),
        "State: refused. You may repeat this same call after that.",
    ),
    "behind an earlier command": (
        SEND, "command_pending",
        "The room has an unresolved command. This request was not queued. Wait for the earlier command.",
        outcome("temporary", "command_pending", can_retry=True),
        "State: temporary. You may repeat this same call after that.",
    ),
    "temporary": (
        SEND, "unavailable", "TeamUp Server is unavailable",
        outcome("temporary", "unavailable", can_retry=True),
        "State: temporary. You may repeat this same call later.",
    ),
    "temporary, and the Client says to retry": (
        SEND, "unavailable", "Retry the same request later.",
        outcome("temporary", "unavailable", can_retry=True, holds_slot=True),
        "State: temporary.",
    ),
    "not sent yet": (
        SEND, "command_not_sent", "The room command was not sent; retry with the same request key",
        outcome("never_sent", "not_sent", can_retry=True, holds_slot=True),
        "State: never_sent.",
    ),
    "unknown, may be repeated": (
        SEND, "command_outcome_unknown", f"{UNKNOWN} Recover only the exact original request.",
        outcome("unknown", "outcome_unknown", can_retry=True, holds_slot=True),
        "State: unknown.",
    ),
    "unknown, the Board first": (
        SEND, "command_outcome_unknown", f"{UNKNOWN} Review and acknowledge the Board before exact recovery.",
        outcome("unknown", "board_changed", can_retry=True),
        "State: unknown. First read the Board, then acknowledge the Board and repeat the exact same call.",
    ),
    "unknown, not to be repeated": (
        SEND, "command_outcome_unknown", f"{UNKNOWN} Recovery has ended.",
        outcome("unknown", "server_restored", can_retry=False),
        "State: unknown. Delivery remains unknown. Recovery has ended. Do not resend.",
    ),
    "a closed acknowledgement": (
        ACKNOWLEDGE, "command_outcome_unknown",
        "The acknowledgement outcome is unknown. Read the Board and acknowledge it again.",
        outcome("unknown", "server_restored", can_retry=False),
        "State: unknown.",
    ),
    "confirmed": (
        SEND, "command_result_unavailable", "The command committed but its result is unavailable. Do not resend.",
        outcome("confirmed", "confirmed", can_retry=False),
        "State: confirmed. The operation committed. Do not resend.",
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_the_text_says_the_state_and_whether_to_repeat_without_json(case):
    call, code, message, disposition, told = CASES[case]
    text, meta = refuse(call, {"code": code, "message": message, "disposition": disposition})
    assert text == f"{code}: {message} {told}"
    assert not [part for part in ("{", "}", "can_retry", "holds_slot", *FLAGS) if part in text], text
    assert meta == {"disposition": disposition | FLAGS}


def test_a_request_to_send_the_same_again_is_not_contradicted():
    """After a Board change the Client asks for the same request again, but marks it as a used key."""
    message = "The earlier operation did not commit. Resubmit the same request after Board review."
    text, _ = refuse(SEND, {
        "code": "conflict", "message": message, "reason": "stale_board_version",
        "disposition": outcome("refused", "key_mismatch", can_retry=False),
    })
    assert text == f"conflict: {message} (reason: stale_board_version) State: refused."


@pytest.mark.parametrize(("code", "message", "disposition", "advice"), [
    ("command_outcome_unknown", f"{UNKNOWN} Recover only the exact original request.",
     outcome("unknown", "outcome_unknown", can_retry=True, holds_slot=True),
     "State: unknown. Retry this close with exactly the same arguments"),
    ("command_pending", "The room has an unresolved command.", outcome("temporary", "command_pending", can_retry=True),
     "State: temporary. An earlier command in this room is still unsettled"),
], ids=["unknown", "behind an earlier command"])
def test_an_unsettled_close_goes_from_the_state_to_its_own_advice(code, message, disposition, advice):
    text, meta = refuse(CLOSE, {"code": code, "message": message, "disposition": disposition})
    assert text.startswith(f"{code}: {message} {advice}"), text
    assert "{" not in text
    assert meta == {"disposition": disposition | FLAGS}


@pytest.mark.parametrize("disposition", [
    outcome("postponed_by_newer", "unavailable", can_retry=True),
    outcome("refused", "reason_from_newer", can_retry=False),
    outcome("postponed_by_newer", "reason_from_newer", can_retry=True),
], ids=["state", "reason", "both"])
def test_a_state_or_reason_from_a_newer_client_gives_a_neutral_sentence(disposition):
    """This version cannot say whether a repeat is safe, so it doesn't pass on the Client's word for it."""
    text, meta = refuse(SEND, {"code": "command_blocked", "message": "Blocked", "disposition": disposition})
    assert text == f"command_blocked: Blocked {NOT_KNOWN}"
    assert not meta


def test_a_client_that_sends_no_state_gets_no_sentence_about_it():
    """An older Client, or an error that isn't about a room call."""
    text, meta = refuse(SEND, {"code": "command_blocked", "message": "Blocked"})
    assert text == "command_blocked: Blocked"
    assert not meta
