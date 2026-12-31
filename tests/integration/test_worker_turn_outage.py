"""The Server goes away while the turn for a mention begins, and comes back (#1057).

The worker has taken the mention, so the journal has its record, and nothing has been started for
it yet. The Client, the Server and the journal are real; the relay takes the Server away at exactly
that moment, and only the native CLI is a stand-in.
"""

import os
import re
import time

import pytest
from test_worker_client_loss import lab as _lab_fixture
from test_worker_early_mentions import answers, ask, from_workers, stored
from test_worker_notice_recovery import (
    answered,
    client,
    launched,
    marks,
    turns,
    wait_until,
)
from test_worker_notice_recovery import relay as _relay_fixture

lab = _lab_fixture
relay = _relay_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


class LastTurnBegins:
    """Matches the first read of the last mention's text. Its turn begins with that."""

    def __init__(self, lab, task, count):
        self.lab, self.task, self.count, self.begun = lab, task, count, set()

    def search(self, data):
        # Only a turn reads a single message like this, and it may read it more than once.
        if not (read := re.match(rb"GET \S*/messages\?after=(\d+)&limit=1 ", data)):
            return False
        # The first turn goes on only when the worker has taken the other mention too.
        wait_until(lambda: len(marks(self.lab, self.task)) == self.count, 8)
        self.begun.add(read[1])
        return len(self.begun) == self.count


@pytest.mark.parametrize("keys", [("one",), ("one", "two")], ids=["alone", "behind another turn"])
def test_a_mention_survives_an_outage_while_its_turn_begins(lab, relay, keys):
    dsh = lab.root / "dsh"
    with client(lab, "client", impatient=True):
        task = answered(lab, dsh, "dsh")
        wait_until(lambda: launched(lab, task)["pid"] is None)
        before, first = turns(dsh), from_workers(lab)
        relay.leave_after = LastTurnBegins(lab, task, len(keys))
        messages = ask(lab, task, *keys)
        wait_until(lambda: relay.leave_after is None)
        time.sleep(1)  # The Client notices the outage.
        assert turns(dsh) == before + len(keys) - 1, "a turn started without the Server"
        relay.up()
        wait_until(lambda: set(marks(lab, task).values()) <= {"sent", "blocked"}, 40)
        assert set(marks(lab, task).values()) == {"sent"}, f"a mention was lost: {marks(lab, task)}"
        assert all(stored(lab)[message] == "submitted" for message in messages)
        assert [row["client_message_id"] for row in answers(lab, task)] == [
            f"wake-{event}" for event in sorted(marks(lab, task))]
        assert all("SECOND" in row["text"] for row in answers(lab, task))
        assert len(from_workers(lab)) == len(first) + len(keys), "the lead got something else too"
        assert turns(dsh) == before + len(keys), "a mention was answered more than once"
