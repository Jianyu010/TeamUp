"""A worker whose Board acknowledgement was closed answers its next mention (#1068).

Contract: docs/modules/room-sync.md, "Command and session contract". The Client, the Server and the
queue are real, and only the native CLI is a stand-in. The queue's own cases, a chat's among them,
are in tests/client/shared/src/teamup_client/test_board_acknowledgement.py.
"""

import os
import sqlite3
from contextlib import closing

import pytest
from teamup_core._room_changes import rotate_generation
from test_worker_client_loss import lab as _lab_fixture
from test_worker_early_mentions import ask, key_of
from test_worker_notice_recovery import (
    answered,
    client,
    launched,
    marks,
    sent,
    turns,
    wait_until,
)
from test_worker_notice_recovery import relay as _relay_fixture
from test_worker_open_notice import no_open_message

lab = _lab_fixture
relay = _relay_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


class LostBeforeARestore:
    """One acknowledgement gets lost, and the Server is restored before the Client can ask again."""

    def __init__(self, db):
        self.db, self.lost = db, False

    def search(self, data):
        if self.lost or not (data.startswith(b"POST") and b'"acknowledge_board"' in data):
            return False
        with closing(sqlite3.connect(self.db, autocommit=True, timeout=5)) as db:
            rotate_generation(db)
        self.lost = True
        return True


def acknowledgement_is_closed(lab):
    with closing(sqlite3.connect(f"{lab.dev.socket_path}.rooms.sqlite3")) as db:
        return bool(db.execute("SELECT 1 FROM room_commands WHERE kind='acknowledge_board' AND blocked=1").fetchone())


@pytest.mark.parametrize("restart", [False, True], ids=["same Client", "Client restarted"])
def test_a_worker_answers_the_next_mention_after_a_closed_acknowledgement(lab, relay, restart):
    dsh = lab.root / "dsh"

    def mention_ends(name, state):
        message, = ask(lab, task, name)
        event = int(key_of(lab, message)[5:])
        wait_until(lambda: marks(lab, task).get(event) in ("sent", "blocked"), 30)
        assert marks(lab, task)[event] == state, "a closed acknowledgement decides about this mention"
        # A Client that stops before its notice is settled has its own cases, in test_worker_open_notice.py.
        wait_until(lambda: f"wake-{event}" in sent(lab, task) and no_open_message(lab), 30)
        return sent(lab, task).get(f"wake-{event}")

    def next_mention_is_answered():
        assert "SECOND" in mention_ends("next", "sent")["text"]
        assert turns(dsh) == before + 1

    with client(lab, "client", impatient=True):
        task = answered(lab, dsh, "dsh")
        wait_until(lambda: launched(lab, task)["pid"] is None)
        before = turns(dsh)
        relay.drop = LostBeforeARestore(lab.db)
        mention_ends("one", "blocked")
        assert relay.drop.lost
        if not acknowledgement_is_closed(lab):  # The turn gave up before the Client asked again.
            mention_ends("two", "blocked")
        assert acknowledgement_is_closed(lab) and turns(dsh) == before
        if not restart:
            next_mention_is_answered()
    if restart:
        with client(lab, "again", impatient=True):
            next_mention_is_answered()
