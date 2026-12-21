"""The shared Page and Change constructor defaults.

The Native provider builds both with the same calls, so these defaults stay
covered after the external chat history cases were removed.
"""

from teamup_client.communication import Change, Page

ROOM = "group"
PEER = "peer"


def test_page_and_change_keep_every_existing_constructor_call_working():
    page = Page((Change("1", "message", ROOM, "1", PEER, "text"),), None)
    assert page.order == "none"
    assert page.changes[0].ordered_at is None
    # An unrecognized declaration claims nothing either.
    assert Page((), None, "sorted").order == "sorted"
