"""The owner's `record_session_origin` passes a refusal on with its reason and disposition (#1119, F8).

The answer is re-wrapped so that it names the session. The code and that text stay as they are,
and the optional reason and disposition of the refusal go on to the caller: whether it may retry,
or must not, is read from the error it gets.
"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client._coordinator import Coordinator
from teamup_client.ipc import ClientError

PARAMS = {
    "harness_instance_id": "ordinary",
    "session_key": "chat-1",
    "origin": "normal",
    "expected_member_id": str(uuid4()),
}
REFUSAL = {"state": "refused", "reason": "stale_board_version", "holds_slot": False, "can_retry": True}


def answer(refusal):
    """What the owner's call raises when the bindings refuse with ``refusal``."""
    coordinator = object.__new__(Coordinator)

    async def record_session_origin(identity, origin, expected_member_id, *, requester_member_id=None):
        assert identity == ("ordinary", "chat-1") and origin == "normal"
        assert expected_member_id == PARAMS["expected_member_id"] and requester_member_id is None
        raise refusal

    coordinator.bindings = SimpleNamespace(
        retired={}, pending_retirements=set(), record_session_origin=record_session_origin,
    )
    coordinator._sessions = {}
    with pytest.raises(ClientError) as caught:
        asyncio.run(coordinator._owner("record_session_origin", dict(PARAMS)))
    return caught.value


def test_a_refusal_keeps_its_code_and_names_the_session():
    error = answer(ClientError("conflict", "The Board changed."))
    assert (error.code, error.message) == ("conflict", "Session ordinary chat-1: The Board changed.")


def test_a_refusal_keeps_its_reason_and_its_disposition():
    refusal = ClientError("conflict", "The Board changed.", reason="stale_board_version", disposition=REFUSAL)
    error = answer(refusal)
    assert (error.reason, error.disposition) == (refusal.reason, refusal.disposition)
    assert error.disposition_reported is True


def test_a_refusal_without_them_stays_without_them():
    error = answer(ClientError("conflict", "The Board changed."))
    assert (error.reason, error.disposition, error.disposition_reported) == (None, None, False)
