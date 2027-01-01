"""Every definitive refusal a room command can reach is in exactly one of the Client's groups.

Contract: docs/modules/room-sync.md, "Server refusals and retries" and "Refused for good",
at 95de4901057b4a4431c90fbf3daf319ed661db3f (pull request 1010, #1001, step 1). The list of
reachable codes is written down by hand from the contract, not taken from the Client's own
groups; a second check reads the Server's room-command paths and fails on a code that is
raised there and not on the list. Only definitive refusals count: ``unavailable`` (503) means
"possibly sent" and is not one. The group names are the ones the builder uses in
``teamup_client._room_commands``: ``REVIEWABLE_REJECTIONS``, ``TEMPORARY_AFTER_DISPATCH``,
``REFUSED_FOR_GOOD``, ``INVALIDATING`` and ``NATIVE_OTHER``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server/src/teamup_server/gateway.py"
CORE = ROOT / "client/shared/core/src/teamup_core/collaboration.py"

# Definitive refusals that POST /v1/room-commands can answer, from the contract. The five
# invalidating codes, the reviewable Board codes, the refused-for-good codes, and the
# delay codes a future Server may answer after dispatch. "unavailable" is not here.
REACHABLE = {
    "board_read_required", "board_ack_required",  # reviewable
    "conflict", "forbidden", "not_found", "unauthorized", "invalid_mention", "invalid_request",
    "invitation_token_retired",  # refused for good
    "server_generation_changed", "membership_changed", "member_identity_changed", "room_archived",  # invalidation
    "rate_limited", "binding_cooldown", "wake_in_flight", "sync_reset_required",  # a delay after dispatch
}
GROUPS = ("REVIEWABLE_REJECTIONS", "TEMPORARY_AFTER_DISPATCH", "REFUSED_FOR_GOOD", "INVALIDATING", "NATIVE_OTHER")


def groups() -> dict[str, list[str]]:
    from teamup_client import _room_commands

    found = {}
    for name in GROUPS:
        value = getattr(_room_commands, name, None)
        assert value is not None, f"the Client names no {name}"
        found[name] = sorted(value)
    return found


# The functions a room command goes through, from submit_room_command down to the executors
# it dispatches to; the list is the Server's own names, so a renamed executor shows up here.
ROOM_COMMAND_FUNCTIONS = {
    "submit_room_command", "_check_room_command_preconditions", "_execute_room_command",
    "_new_command_membership", "confirm_room_leadership", "create_room", "handoff_room_leadership",
    "join_room", "leave_room", "remove_room_member", "send_message", "create_task", "join_task",
    "record_task_progress", "finish_task", "acknowledge_board", "publish_board", "invite_to_room",
    "revoke_room_invitation", "accept_invitation",
}


def raised_on_room_command_paths() -> set[str]:
    """Codes the Server raises inside the functions a room command goes through, read with
    the AST so only those function bodies count."""
    import ast

    tree = ast.parse(CORE.read_text(encoding="utf-8"))
    codes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in ROOM_COMMAND_FUNCTIONS:
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and getattr(call.func, "id", getattr(call.func, "attr", None)) == "CollaborationError":
                    for argument in call.args:
                        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                            codes.add(argument.value)
    return codes


def test_every_reachable_definitive_refusal_is_in_exactly_one_group():
    """The comparison itself: every code on the list is in one group of the Client, never two."""
    seen = {}
    for group, codes in groups().items():
        for code in codes:
            assert code not in seen, f"{code} is in both {seen[code]} and {group}"
            seen[code] = group
    for code in sorted(REACHABLE):
        assert code in seen, f"{code} is in no group of the Client"


def test_unsupported_capability_is_the_clients_own_refusal_for_good():
    """The Server never answers unsupported_capability on this route; it is the Client's own
    decision when a required capability is gone, a refusal for good (room-sync.md, line of
    "Permanent capability loss ends the request as a refusal for good")."""
    assert "unsupported_capability" not in REACHABLE
    assert "unsupported_capability" not in raised_on_room_command_paths()
    assert "unsupported_capability" in groups()["REFUSED_FOR_GOOD"]


def test_a_room_command_path_raises_no_code_that_is_not_on_the_list():
    """The list is written by hand; this is the second check that keeps it honest."""
    unknown = raised_on_room_command_paths() - REACHABLE - {"unavailable", "command_outcome_unknown", "not_sent", "command_not_sent"}
    unknown = {code for code in unknown if code in _gateway_codes()}
    assert not unknown, f"raised on a Server path but not on the list: {sorted(unknown)}"


def _gateway_codes() -> set[str]:
    source = SERVER.read_text(encoding="utf-8")
    return set(re.findall(r'^\s{4}"([a-z_]+)":\s*\(', source, re.MULTILINE))


@pytest.mark.parametrize("mistake", ["a_code_without_a_group", "a_code_in_two_groups"])
def test_the_comparison_catches_both_mistakes(mistake, monkeypatch):
    import teamup_client._room_commands as module

    if mistake == "a_code_without_a_group":
        monkeypatch.setattr(module, "REVIEWABLE_REJECTIONS", set(module.REVIEWABLE_REJECTIONS) - {"board_ack_required"})
    else:
        monkeypatch.setattr(module, "REFUSED_FOR_GOOD", set(module.REFUSED_FOR_GOOD) | {"board_ack_required"})
    with pytest.raises(AssertionError):
        test_every_reachable_definitive_refusal_is_in_exactly_one_group()


def test_unavailable_is_not_a_definitive_refusal():
    assert "unavailable" not in REACHABLE
    assert "unavailable" not in {code for codes in groups().values() for code in codes}
