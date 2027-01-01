"""The command that `stage_command` returns says the same as the row it wrote (#1119, F24).

A blocked command is written as refused for membership_changed, a dispatching one as unknown
with its first attempt marker. The returned command carried the defaults never_sent, no reason
and zero attempts for both, so a caller that answered from it without reloading described
another state than the store held.
"""

import pytest
from teamup_client._room_store import CommandScope, open_room_store

SCOPE = CommandScope("server", "account", "member", "room")


def body(operation_id):
    return {
        "operation_id": operation_id,
        "kind": "send_message",
        "parameters": {"room_id": "room", "client_message_id": operation_id, "text": "x"},
    }


@pytest.mark.parametrize(
    ("flags", "state", "reason", "attempts"),
    [
        ({}, "never_sent", None, 0),
        ({"blocked": True}, "refused", "membership_changed", 0),
        ({"dispatching": True}, "unknown", None, 1),
    ],
    ids=["staged", "blocked", "dispatching"],
)
def test_the_returned_command_says_what_the_row_says(private_test_dir, flags, state, reason, attempts):
    with open_room_store(private_test_dir / f"{state}.sock") as store:
        staged = store.stage_command(
            SCOPE, "generation", "membership", "key", "intent", body("op-1"), **flags
        )
        assert staged is not None
        row = store.find_command(SCOPE, "send_message", "key", "intent")
        assert row is not None, "the row that was written cannot be read back"
        assert (row.state, row.reason, row.attempts) == (state, reason, attempts)
        # The returned command carries the state and the reason of the row. Its attempt count
        # is the one before the first dispatch marker.
        assert (staged.state, staged.reason) == (row.state, row.reason)
        assert staged.attempts == row.attempts - int(flags.get("dispatching", False))
        assert (staged.operation_id, staged.blocked, staged.receipt) == (
            "op-1", bool(flags.get("blocked")), None,
        )
