"""A direct caller of the core gets the usual `invalid_request` for a `taken_event_ids` that is
not a list (#1119, F6).

mcp-client-v1.md, "Settlement": anything but a list is an invalid request. The gateway checks
that before it calls the core (tests/server/src/teamup_server/test_wake_settlement_values.py);
a caller of `Collaboration.wake_batch` itself gets the same answer, never a TypeError from the
check of the list's items.
"""

import pytest
from teamup_core import Collaboration, CollaborationError

KEYS = {"alice": "A" * 43}
TOKEN = "B" * 42 + "A"


@pytest.fixture
def collaboration(tmp_path):
    return Collaboration(tmp_path / "core.db", KEYS)


def settle(collaboration, taken):
    """What a direct caller sends to finish a batch it never reserved."""
    return collaboration.wake_batch(
        TOKEN, binding_epoch=1, batch_number=1, revision=1,
        action="finish", event_ids=[], taken_event_ids=taken,
    )


@pytest.mark.parametrize(
    "taken",
    [5, True, 1.5, (1,), {1}, {"a": 1}, "1", b"1"],
    ids=["int", "bool", "float", "tuple", "set", "dict", "str", "bytes"],
)
def test_a_taken_event_ids_that_is_not_a_list_is_an_invalid_request(collaboration, taken):
    with pytest.raises(CollaborationError) as refused:
        settle(collaboration, taken)
    assert refused.value.code == "invalid_request"


@pytest.mark.parametrize(
    "taken", [[1, "x"], [0], [True], [1.5], [1, None]],
    ids=["text in it", "zero", "bool", "float", "null in it"],
)
def test_a_list_with_a_wrong_item_is_still_an_invalid_request(collaboration, taken):
    with pytest.raises(CollaborationError) as refused:
        settle(collaboration, taken)
    assert refused.value.code == "invalid_request"


def test_a_list_of_event_ids_is_not_refused_as_an_invalid_request(collaboration):
    """The list goes on to the member lookup. This caller has no member, so the call is refused
    there, with another code."""
    with pytest.raises(CollaborationError) as refused:
        settle(collaboration, [1, 2])
    assert refused.value.code != "invalid_request"


def test_leaving_the_list_out_is_not_an_invalid_request(collaboration):
    """No list means no proof, which is not an invalid request."""
    with pytest.raises(CollaborationError) as refused:
        settle(collaboration, None)
    assert refused.value.code != "invalid_request"
