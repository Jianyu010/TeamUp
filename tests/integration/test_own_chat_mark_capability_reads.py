"""A failed read of the capabilities is no answer for the mark (#1100).

The rule, from the Lab lead's decision of 16:25 UTC and the contract of #1110
(docs/modules/mcp-client-v1.md, "Settlement and heartbeat fields"): "Only a clear answer settles
support for that connection... If the read fails, both extensions stay off and the Client retries
on the same connection at most once per heartbeat interval (15 seconds)... The Client ignores
answers from a previous connection or binding." Until there is a clear yes, there is no mark.

The case runs on the rig of test_own_chat_mark: a real Client behind the relay of
test_member_origin_approval, whose reads of ``GET /v1/sync/capabilities`` are scripted here.
"""

from __future__ import annotations

import time

from teamup_client.ipc import ClientError
from test_own_chat_mark import (  # noqa: F401 - desk is a fixture
    CALL,
    CAPABILITIES,
    Chat,
    desk,
    marks,
)

UNAVAILABLE = (503, "unavailable")
INTERVAL = 15  # the heartbeat interval of the contract's sentence


class Reads(dict):
    """The relay's canned answers, where the reads of one route follow a script.

    ``script`` holds one step per read of ``route``, in the order the reads arrive: ``fail``
    answers with the canned status and code, ``pass`` forwards the read to the Server.

    ``unavailable_for`` makes every read after the script fail while it arrives less than that
    many seconds after the first read of the route: the second question comes no earlier than
    one heartbeat interval after the failed one, so a Client that asks again too soon learns
    nothing.
    """

    def __init__(self, answers, route, script, *, unavailable_for=None):
        super().__init__(answers)
        self.route, self.script = route, list(script)
        self.unavailable_for = unavailable_for
        self.arrived = []  # when each read of the route reached the relay

    def __contains__(self, asked):
        if asked != self.route:
            return dict.__contains__(self, asked)
        self.arrived.append(time.monotonic())
        if self.script:
            return self.script.pop(0)["step"] == "fail"
        if self.unavailable_for is not None:
            return self.arrived[-1] - self.arrived[0] < self.unavailable_for
        return False  # every further read of the route goes to the Server


def say_dm(chat, key, source=None):
    """A direct message; after an uncertain send the Client's own instruction is followed once."""
    try:
        return chat.say("dm", key, source)
    except ClientError as error:
        if "retry with the same request ID" not in str(error):
            raise
        return chat.say("dm", key, source)


def test_a_failed_first_read_keeps_the_mark_for_a_later_direct_message(desk):  # noqa: F811
    """The first capabilities read after a start fails, and a later direct message of the same
    connection has the mark.

    The chat exists before the scripted connection starts, and that connection sends direct
    messages only: no room command of it reads the capabilities a second time. The endpoint stays
    unavailable for one heartbeat interval from the first read, so a mark can only come from a
    question that the Client asked again after that interval.
    """
    with desk.client():
        chat = Chat(desk)
    desk.relay.answers[("GET", CAPABILITIES)] = UNAVAILABLE
    desk.relay.answers = Reads(desk.relay.answers, ("GET", CAPABILITIES), [{"step": "fail"}],
                               unavailable_for=INTERVAL - 0.5)
    desk.relay.posts.clear()
    with desk.client():
        say_dm(chat, "warm-up")  # the Client has found its member again
        marked = []
        for attempt in range(10):
            key = f"later {attempt}"
            say_dm(chat, key, CALL)
            marked.append(marks(desk, key))
            if True in marked[-1]:
                break
            time.sleep(2)
        assert [True] in marked, f"no later direct message of the connection had the mark: {marked}"
        assert len(desk.relay.answers.arrived) >= 2, "the failed read was never asked again"
