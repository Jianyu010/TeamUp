"""Both action flags are in every disposition of a room command (#1001, step 2, part A).

Contract: docs/modules/mcp-client-v1.md, "Results", and docs/modules/room-sync.md, "Reading
failures", at d81dcb4d1ea2d37dba646e3af50f1a69544e377f. In part A both flags are false. They do
not depend on a stored message or on the reference, and a reader takes a flag that an older
Client does not send as false.
"""

import asyncio

import pytest
from teamup_client._room_commands import KINDS
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError
from test_room_command_outcomes import row
from test_room_commands import MEMBER, PARAMS, ROOM, TASK, Binding, Server

FLAGS = {"can_withdraw": False, "can_stop_trying": False}
REFERENCE = "a4f0c2f1-6b7e-4d3a-9f1a-2b3c4d5e6f70"
OLDER = {"state": "unknown", "reason": "outcome_unknown", "holds_slot": True, "can_retry": True}
CALLS = {
    "create_room": {"name": "Recovery"},
    "join_room": {"room_id": ROOM},
    "leave_room": {"room_id": ROOM},
    "remove_room_member": {"room_id": ROOM, "member_id": MEMBER, "reason": "Done"},
    "publish_board": {"room_id": ROOM, "expected_version": 5, "rules": "New", "protocol": "New"},
    "ack_board": {"room_id": ROOM, "version": 5},
    "send_message": PARAMS,
    "create_task": {"room_id": ROOM, "client_task_id": "key-1", "title": "Survey", "description": "Ask"},
    "join_task": {"room_id": ROOM, "task_id": TASK},
    "report_progress": {"room_id": ROOM, "task_id": TASK, "client_progress_id": "key-1", "note": "Half done"},
    "finish_task": {"room_id": ROOM, "task_id": TASK},
    "handoff_room_leadership": {"room_id": ROOM, "leadership_epoch": 1, "mode": "auto"},
    "confirm_room_leadership": {"room_id": ROOM, "leadership_epoch": 1},
    "invite_to_room": {"room_id": ROOM, "member_id": MEMBER},
    "revoke_room_invitation": {"room_id": ROOM, "invitation_id": REFERENCE},
}


class Leading(Server):
    """The caller leads the room, which some commands need before they go out."""

    async def request(self, method, path, token, *, query=None, body=None):
        answer = await super().request(method, path, token, query=query, body=body)
        if path == "/rooms":
            answer["rooms"][0]["leadership_epoch"] = 1
        return answer


def refusal(store, server, method):
    with pytest.raises(ClientError) as heard:
        asyncio.run(server.client(store).execute(Binding(), method, dict(CALLS[method])))
    return heard.value


def test_every_room_command_is_covered_here():
    assert set(CALLS) == set(KINDS)


@pytest.mark.parametrize("method", CALLS)
def test_a_command_that_was_never_stored_reports_both_flags_as_false(tmp_path, method):
    """The Server cannot even be asked what it supports, so nothing is stored."""
    server = Server()

    async def outage(*_args, **_options):
        raise ClientError("unavailable", "the Server is away")

    server.request = outage
    with open_room_store(tmp_path / "client.sock") as store:
        error = refusal(store, server, method)
        assert row(store) is None, "the command was stored after all"
    assert error.disposition == {
        "state": "temporary", "reason": "unavailable", "holds_slot": False, "can_retry": True, **FLAGS,
    }


@pytest.mark.parametrize("method", CALLS)
def test_a_command_whose_outcome_is_unknown_reports_both_flags_as_false(tmp_path, method):
    server = Leading()
    server.commands = list(KINDS.values())
    server.fail_before_commit = True
    with open_room_store(tmp_path / "client.sock") as store:
        error = refusal(store, server, method)
    assert len(server.attempts) == 1, "the command never went out"
    assert error.code == "command_outcome_unknown"
    assert {name: error.disposition[name] for name in ("state", *FLAGS)} == {"state": "unknown", **FLAGS}


@pytest.mark.parametrize("sent", [
    {}, {"can_withdraw": False}, {"can_stop_trying": False}, FLAGS,
], ids=["neither", "only-withdraw", "only-stop", "both"])
@pytest.mark.parametrize("reference", [{}, {"operation_ref": REFERENCE}], ids=["no-reference", "reference"])
def test_a_flag_that_an_older_client_does_not_send_counts_as_false(sent, reference):
    error = ClientError("command_outcome_unknown", "Unknown.", disposition=OLDER | sent | reference)
    assert error.disposition == OLDER | FLAGS | reference


@pytest.mark.parametrize("reference", [None, "", "draft-4100", 7, {"id": REFERENCE}])
def test_what_is_no_reference_is_dropped_and_the_flags_stay(reference):
    error = ClientError(
        "command_outcome_unknown", "Unknown.", disposition=OLDER | FLAGS | {"operation_ref": reference}
    )
    assert error.disposition == OLDER | FLAGS
