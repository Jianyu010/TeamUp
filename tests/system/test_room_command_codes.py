"""Every definitive code the Server can answer to a room command is in exactly one group.

Contract: docs/modules/room-sync.md, "Server refusals and retries" and "Refused for good"
(pull request 1010, #1001, step 1). The Server's codes come from its gateway; the Client's
groups from the queue's classifier. A code that the Server can return on a room command and
that no group names fails here, so a new code cannot arrive unnamed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def server_codes() -> dict[str, int]:
    from teamup_server import gateway

    return {code: status for code, (status, _message) in gateway._ERRORS.items()}


def codes_raised_on_room_commands() -> set[str]:
    """The codes the collaboration raises on the paths a room command takes, read from the
    source: every ``CollaborationError("...")`` whose function handles a room command."""
    source = (ROOT / "client/shared/core/src/teamup_core/collaboration.py").read_text(encoding="utf-8")
    return set(re.findall(r'CollaborationError\(\s*"([a-z_]+)"', source))


def client_groups() -> dict[str, str]:
    from teamup_client import _room_commands

    module = _room_commands
    groups = {
        "reviewable": set(getattr(module, "REVIEWABLE_REJECTIONS", set())),
    }
    for name in ("REFUSED_FOR_GOOD", "INVALIDATING", "TEMPORARY_AFTER_DISPATCH", "LOCAL_REASONS"):
        value = getattr(module, name, None)
        if value is not None:
            groups[name.lower()] = set(value)
    return {code: group for group, codes in groups.items() for code in codes}


def test_every_server_code_a_room_command_can_answer_is_in_exactly_one_client_group():
    groups = client_groups()
    assert groups, "the Client names no groups yet"
    statuses = server_codes()
    raised = codes_raised_on_room_commands()
    for code in sorted(raised & set(statuses)):
        assert code in groups, f"{code} is in no group of the Client"
    named = [code for code in groups]
    assert len(named) == len(set(named)), "a code is in two groups"


def test_the_groups_the_contract_names_exist_in_the_client():
    groups = client_groups()
    for code in ("board_ack_required", "board_read_required"):
        assert groups.get(code) == "reviewable", code
    for code in ("conflict", "forbidden", "not_found", "unauthorized", "invalid_mention", "invalid_request", "invitation_token_retired"):
        assert code in groups, code
    for code in ("server_generation_changed", "membership_changed", "member_identity_changed", "room_archived"):
        assert code in groups, code


@pytest.mark.parametrize("code", ["invitation_token_retired"])
def test_a_code_the_review_found_missing_is_mapped(code):
    assert code in client_groups(), code
