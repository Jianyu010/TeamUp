"""What `taken_event_ids` may be when a Client settles a wake over HTTP (#1026).

mcp-client-v1.md, "Settlement": an empty list proves that the submission never reached the app,
and leaving the field out supplies no proof. Null is neither, so it is an invalid request, and
an invalid request changes no state. The saved interface is in tests/contract.
"""

from types import SimpleNamespace

import pytest
from test_contract import confirm, error, get, join, post, room, send
from test_member_bindings import deployment as _deployment

deployment = _deployment


@pytest.fixture(params=["batch", "single"])
def wake(deployment, request):
    """A new mention, reserved by a Client that settles its wakes."""
    client, _, _, member, _, _ = deployment
    path = room(client)
    join(client, "target", path)
    for name in ("sender", "target"):
        confirm(client, name, path)
    send(client, path, "ping", target=member).raise_for_status()

    def mention():
        response = get(client, "target", "/inbox?kinds=mention&unprocessed=true&wake_settlement=true")
        (event,) = response.json()["events"]
        return event

    event = mention()["event_id"]

    def reserve(number):
        if request.param == "batch":
            return post(client, "target", "/inbox/wake-batch", json={
                "binding_epoch": 1, "batch_number": number, "revision": 1, "action": "reserve",
                "event_ids": [event]})
        return post(client, "target", f"/inbox/{event}/wake-attempt", json={
            "binding_epoch": 1, "attempt": number, "action": "reserve"})

    def settle(**taken):
        if request.param == "batch":
            return post(client, "target", "/inbox/wake-batch", json={
                "binding_epoch": 1, "batch_number": 1, "revision": 1, "action": "finish", **taken})
        return post(client, "target", f"/inbox/{event}/wake-attempt", json={
            "binding_epoch": 1, "attempt": 1, "action": "settle", **taken})

    assert mention()["wake_taken"] is False, "a new mention starts untaken"
    reserve(1).raise_for_status()
    assert mention()["wake_taken"] is None, "a reservation is uncertain"
    return SimpleNamespace(
        taken=lambda: mention()["wake_taken"], reserve=reserve, settle=settle)


@pytest.mark.parametrize(("taken", "mark"), [({}, None), ({"taken_event_ids": []}, False)],
                         ids=["left out", "empty list"])
def test_leaving_the_list_out_proves_nothing_and_an_empty_one_proves_non_use(wake, taken, mark):
    assert wake.settle(**taken).status_code == 200
    assert wake.taken() is mark
    assert wake.reserve(2).status_code == 200, "the reservation was not released"


def test_null_is_an_invalid_request_that_changes_nothing(wake):
    error(wake.settle(taken_event_ids=None), 422, "invalid_request")
    # Still reserved: nothing else can be, and the same reservation can still be settled.
    error(wake.reserve(2), 409, "wake_in_flight")
    assert wake.settle(taken_event_ids=[]).status_code == 200
    # Only a mark that null left alone can become "untaken" again.
    assert wake.taken() is False
