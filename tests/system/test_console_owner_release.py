"""The owner release routes against the real Client, Coordinator and ConsoleReader (#951).

The unit tests in test_console_owner_release_routes.py model the reader's answers; these
system tests drive the real checks through a real Client and a temporary Server, so a missing
owner, member, disabled-setting or sign-in check fails here. Nothing touches a real profile,
Codex Desktop or a real Server. Two accounts on one Client are not covered here: the stack has
one account.
"""

import pytest

from tests.scenarios._room_sync import console_session_id, room_sync_stack
from tests.system.test_console_reads_after_leaving import loopback_console

SETTING = "/api/codex-owner-release"
REVIEW = "/api/sessions/release-review"
RELEASE = "/api/sessions/release-chat"
TOKEN = "0123456789abcdef" * 4  # the contract's token format
OTHER_MEMBER = "a4a4610b-42b2-45d3-9002-c4ee89fe3427"


def origin(console):
    return {"Origin": str(console.base_url).rstrip("/")}


def release_routes(console, session, member):
    """Both session routes for ``session`` naming ``member`` as the expected member."""
    query = {"session": session, "expected_member": member}
    review = console.post(REVIEW, params=query, json={}, headers=origin(console))
    chat = console.post(
        RELEASE, params=query,
        json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
        headers=origin(console),
    )
    return review, chat


def test_the_release_is_off_by_default_and_both_session_routes_are_forbidden(ws):
    with room_sync_stack(ws) as stack, loopback_console(stack) as console:
        session = console_session_id(console, stack.reader)
        assert session, "the reader's session is ready in the Workspace"
        read = console.get(SETTING)
        assert read.status_code == 200 and read.json() == {"state": "ready", "enabled": False}
        review, chat = release_routes(console, session, stack.reader.member_id)
        assert review.status_code == 403 and review.json() == {"state": "forbidden"}
        assert chat.status_code == 403 and chat.json() == {"state": "forbidden"}
        assert "token" not in review.json()


def test_the_signed_in_owner_switches_the_setting_through_its_route(ws):
    with room_sync_stack(ws) as stack, loopback_console(stack) as console:
        on = console.post(SETTING, json={"enabled": True}, headers=origin(console))
        assert on.status_code == 200 and on.json() == {"state": "ready", "enabled": True}
        assert console.get(SETTING).json() == {"state": "ready", "enabled": True}
        off = console.post(SETTING, json={"enabled": False}, headers=origin(console))
        assert off.status_code == 200 and off.json() == {"state": "ready", "enabled": False}
        for body in ({"enabled": "yes"}, {"enabled": 1}, {}, {"enabled": True, "other": 1}):
            assert console.post(SETTING, json=body, headers=origin(console)).status_code == 400
        assert console.post(SETTING, json={"enabled": True}).status_code in (401, 403)  # no Origin


def test_a_session_named_with_another_members_id_is_refused(ws):
    """The real reader compares expected_member with the session's member before anything else."""
    with room_sync_stack(ws) as stack, loopback_console(stack) as console:
        session = console_session_id(console, stack.reader)
        assert console.post(SETTING, json={"enabled": True}, headers=origin(console)).status_code == 200
        review, chat = release_routes(console, session, OTHER_MEMBER)
        assert review.status_code == 409 and review.json() == {"state": "member_identity_changed"}
        assert chat.status_code == 409 and chat.json() == {"state": "member_identity_changed"}


def test_a_signed_out_console_answers_sign_in_required_on_both_session_routes(ws):
    with room_sync_stack(ws) as stack, stack.console(stack.first_reader, sign_in=False) as console:
        review, chat = release_routes(console, "9" * 64, stack.reader.member_id)
        for answer in (review, chat):
            assert answer.status_code == 409, answer.text
            assert answer.json().get("state") == "sign_in_required"
        # Signed out, the setting route answers the same way: nothing of the release is
        # readable until the owner signs in again.
        setting = console.get(SETTING)
        assert setting.status_code == 409 and setting.json().get("state") == "sign_in_required"


@pytest.mark.parametrize("query", [
    {"session": "9" * 64},
    {"expected_member": OTHER_MEMBER},
    {"session": "not-hex", "expected_member": OTHER_MEMBER},
    {"session": "9" * 64, "expected_member": "not-a-uuid"},
])
def test_a_malformed_session_query_is_refused_before_any_release(ws, query):
    with room_sync_stack(ws) as stack, loopback_console(stack) as console:
        console.post(SETTING, json={"enabled": True}, headers=origin(console))
        for path, body in ((REVIEW, {}), (RELEASE, {"token": TOKEN, "no_turn_running": True, "responsibility": True})):
            answer = console.post(path, params=query, json=body, headers=origin(console))
            assert answer.status_code == 400, (path, query, answer.status_code)
