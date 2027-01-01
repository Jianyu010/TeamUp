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

    def hand_out(*, unprocessed=True):
        """A read by a Client whose app has no queue, such as Claude Code: no wake_settlement."""
        query = "/inbox?kinds=mention" + ("&unprocessed=true" if unprocessed else "")
        (read,) = get(client, "target", query).json()["events"]
        assert read["event_id"] == event
        return read.get("wake_taken", "no mark on this page")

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
        event=event, taken=lambda: mention()["wake_taken"], hand_out=hand_out,
        reserve=reserve, settle=settle)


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


# A Client whose app has no queue never sends `wake_settlement`. The page that hands it a mention
# still shows the mark from before, and every later one shows unknown (#1076).


def test_the_page_that_hands_an_untaken_mention_out_still_says_so_once(wake):
    assert wake.settle(taken_event_ids=[]).status_code == 200
    assert wake.hand_out() is False, "the proof was erased before anyone could read it"
    assert wake.hand_out() is None, "it was handed out before, so nobody can prove non-use"
    assert wake.taken() is None


def test_an_ordinary_read_that_came_first_leaves_the_mark_unknown(wake):
    assert wake.settle(taken_event_ids=[]).status_code == 200
    wake.hand_out(unprocessed=False)
    assert wake.hand_out() is None
    assert wake.taken() is None


def test_an_open_attempt_is_never_shown_as_untaken(wake):
    assert wake.hand_out() is None
    # That page handed the mention out, so an empty settlement brings no proof back.
    assert wake.settle(taken_event_ids=[]).status_code == 200
    assert wake.hand_out() is None
    assert wake.taken() is None


def test_a_taken_mention_stays_taken_however_often_it_is_handed_out(wake):
    assert wake.settle(taken_event_ids=[wake.event]).status_code == 200
    assert [wake.hand_out(), wake.hand_out(), wake.taken()] == [True, True, True]


def test_a_settlement_without_proof_is_not_shown_as_untaken(wake):
    assert wake.settle().status_code == 200
    assert [wake.hand_out(), wake.hand_out()] == [None, None]
