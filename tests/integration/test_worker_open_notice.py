"""The Client ends while the message that a worker won't answer is still open (#1133).

Contract: docs/modules/managed-workers.md, "When retries stop". The message may have reached the Server, but
its answer was never stored, so the sender's open room command holds back everything that comes later. The next
Client settles that command first. The Client, the Server, the journal and the queue are real; the relay loses
the requests or the answers, and only the native CLI is a stand-in.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest
from teamup_client.ipc import ClientError
from test_worker_client_loss import kill_client, messages
from test_worker_client_loss import lab as _lab_fixture
from test_worker_early_mentions import (
    answers,
    ask,
    ended,
    from_workers,
    give_back,
    key_of,
    settled,
    the_end,
    unrestored,
    waiting_mention,
)
from test_worker_early_mentions import limits as _limits_fixture
from test_worker_early_mentions import reads as _reads_fixture
from test_worker_launch_outage import (
    JOIN_ROOM,
    Lost,
    could_not_launch,
    could_not_start,
    launch,
)
from test_worker_notice_recovery import (
    assert_redacted,
    client,
    journal,
    launched,
    launched_state,
    marks,
    said,
    sent,
    turns,
    wait_until,
)
from test_worker_notice_recovery import relay as _relay_fixture
from test_worker_turn_outage import first_turn_waits, ready_worker, waiting

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture
limits = _limits_fixture
reads = _reads_fixture
relay = _relay_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

NO_ANSWER = b"will not answer this mention"


class LostMessage:
    """Every try to send a message with this text is lost: on the way there, or only its answer."""

    def __init__(self, relay, text, lost):
        self.text, self.lost, self.on, self.count = text, lost, True, 0
        self.passed_on = relay._request
        relay._request = self.request

    def request(self, pair, state, target, data):
        if data.startswith(b"POST") and self.text in data:
            self.count += 1
            if self.on and self.lost == "request":
                return False
            state["lost"] = self.on
        return self.passed_on(pair, state, target, data)


def open_message(lab):
    """The one message whose outcome this Client has not stored, as the Client before the repair left it too."""
    with closing(sqlite3.connect(f"{lab.dev.socket_path}.rooms.sqlite3")) as db:
        (request, attempts), = db.execute(
            "SELECT request, attempts FROM room_commands "
            "WHERE kind='send_message' AND blocked=0 AND rejection IS NULL AND receipt IS NULL").fetchall()
    assert attempts, "the message was never tried"
    return json.loads(request)["parameters"]


def no_open_message(lab):
    """A message is in the room before its sender has stored the receipt, so wait for this."""
    with closing(sqlite3.connect(f"{lab.dev.socket_path}.rooms.sqlite3")) as db:
        return not db.execute("SELECT 1 FROM room_commands WHERE kind='send_message' "
                              "AND blocked=0 AND rejection IS NULL AND receipt IS NULL").fetchall()


def reachable(lab):
    try:
        return bool(lab.call("get_board"))
    except ClientError:
        return False


def in_room(lab, key):
    return [row for row in messages(lab) if row["client_message_id"] == key]


def assert_next_mention_is_answered(lab, task, before):
    later, = ask(lab, task, "later")
    wait_until(lambda: key_of(lab, later) in sent(lab, task), 30)
    assert "SECOND" in sent(lab, task)[key_of(lab, later)]["text"]
    assert turns(lab.root / "dsh") == before + 1, "a turn that was over started again"
    return key_of(lab, later)


def stopped_with_an_open_notice(lab, relay, limits, lost):
    """A mention ran out of time, and the Client was killed before it knew whether the lead was told."""
    limits(wait=3, first=1)
    notice = LostMessage(relay, NO_ANSWER, lost)
    with client(lab, "before", impatient=True) as proc:
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        reads, (message,) = waiting(lab, relay, task, "one")
        wait_until(lambda: notice.count, 30)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    relay.drop, reads.on = None, False
    key = key_of(lab, message)
    assert list(marks(lab, task).values()) == ["blocked"] and launched_state(lab, task) == "active"
    left = open_message(lab)
    assert (left["client_message_id"], left["text"]) == (key, the_end(task))
    assert len(in_room(lab_reader(lab), key)) == (lost == "answer")
    return notice, task, key, before


class lab_reader:
    """Reads the room from the Server's own record while no Client runs."""

    def __init__(self, lab):
        self.db = lab.db

    def call(self, *_, **__):
        with closing(sqlite3.connect(self.db)) as db:
            return {"messages": [{"client_message_id": key} for key, in db.execute(
                "SELECT client_message_id FROM messages")]}


# --- a mention -----------------------------------------------------------------------------------


@pytest.mark.parametrize("lost", ["answer", "request"])
def test_the_next_client_settles_the_open_notice_and_answers_the_next_mention(lab, relay, limits, lost):
    notice, task, key, before = stopped_with_an_open_notice(lab, relay, limits, lost)
    notice.on = False
    with client(lab, "after", impatient=True):
        later = assert_next_mention_is_answered(lab, task, before)
        assert [row["client_message_id"] for row in answers(lab, task)] == [key, later]
        assert ended(lab, task)[key]["text"] == the_end(task)
        wait_until(lambda: no_open_message(lab))
        assert_redacted(lab, "after")
        everything = from_workers(lab)
    tried = notice.count
    with client(lab, "again", impatient=True):
        settled(lab, "again")
        time.sleep(2)  # A retry comes after a second here.
        assert from_workers(lab) == everything and notice.count == tried
    assert turns(lab.root / "dsh") == before + 1


def test_a_mention_waits_while_the_notice_of_the_last_client_is_still_lost(lab, relay, limits):
    notice, task, key, before = stopped_with_an_open_notice(lab, relay, limits, "request")
    tried = notice.count
    with client(lab, "after", impatient=True):
        later, = ask(lab, task, "later")
        wait_until(lambda: notice.count > tried + 1, 30)
        assert turns(lab.root / "dsh") == before, "a later answer overtook the message"
        notice.on = False
        wait_until(lambda: key_of(lab, later) in sent(lab, task), 30)
        assert [row["client_message_id"] for row in answers(lab, task)] == [key, key_of(lab, later)]


@pytest.mark.parametrize("lost", ["answer", "request"])
@pytest.mark.parametrize("ended_by", ["wake", "membership", "task"])
def test_an_open_notice_is_not_sent_without_permission(lab, relay, limits, ended_by, lost):
    notice, task, key, before = stopped_with_an_open_notice(lab, relay, limits, lost)
    with lab.dev.daemon():  # A Client without workers.
        wait_until(lambda: reachable(lab))  # The killed Client left its socket behind.
        if ended_by == "wake":
            may_wake(lab, task, False)
        elif ended_by == "task":
            lab.call("finish_task", task_id=task["task_id"])
        else:
            worker = launched(lab, task)["member"]
            with closing(sqlite3.connect(lab.db)) as db:
                (membership,), = db.execute("SELECT membership_id FROM room_members WHERE room_id=? AND member_id=?",
                                            (task["room_id"], worker))
            lab.call("remove_room_member", member_id=worker, membership_id=membership)
        everything = from_workers(lab)
    notice.on, tried = False, notice.count
    with client(lab, "after", impatient=True):
        settled(lab, "after")  # Another task gets its turn, so nothing waits for this one.
        time.sleep(2)  # A retry comes after a second here.
        assert notice.count == tried, "the message was sent without permission"
        assert from_workers(lab) == everything
        assert_redacted(lab, "after")
        if ended_by == "wake":  # The worker is still good: once it may be woken again, it goes on.
            may_wake(lab, task, True)
            later = assert_next_mention_is_answered(lab, task, before)
            keys = [key, later] if lost == "answer" else [later]
            assert [row["client_message_id"] for row in answers(lab, task)] == keys, "a refused message went out"
            everything = from_workers(lab)
    runs = turns(lab.root / "dsh")
    with client(lab, "again", impatient=True):
        settled(lab, "again")
        time.sleep(2)
        assert from_workers(lab) == everything and notice.count == tried, "a refused message went out later"
    assert turns(lab.root / "dsh") == runs


@pytest.mark.parametrize("lost", ["answer", "request"])
def test_a_notice_stays_refused_when_the_same_policy_comes_back(lab, relay, limits, lost):
    notice, task, key, before = stopped_with_an_open_notice(lab, relay, limits, lost)
    policy, tried = lab.policy.read_bytes(), notice.count
    with client(lab, "after", impatient=True):
        wait_until(lambda: notice.count > tried, 30)  # The next Client tries again, and hears nothing either.
        lab.policy.unlink()
        wait_until(lambda: any(row[0] == "revoked" for row in said(lab, "after")))
        time.sleep(1)  # A try that had begun before that is lost as well.
        notice.on, tried = False, notice.count
        assert_redacted(lab, "after")
    give_back(lab, policy)
    with client(lab, "again", impatient=True):
        later = assert_next_mention_is_answered(lab, task, before)
        keys = [key, later] if lost == "answer" else [later]
        assert [row["client_message_id"] for row in answers(lab, task)] == keys, "a refused message went out later"
        wait_until(lambda: no_open_message(lab))
        assert notice.count == tried


@pytest.mark.parametrize("unread", ["no answer", "incomplete"])
def test_an_open_notice_outlasts_a_check_that_cannot_be_read(lab, relay, limits, unread):
    """Nobody has refused the message, so it still goes out, once."""
    notice, task, key, before = stopped_with_an_open_notice(lab, relay, limits, "request")
    notice.on, tried = False, notice.count
    this_task = re.compile(rb"GET \S*/tasks/" + task["task_id"].encode() + b" ")
    if unread == "no answer":
        relay.drop, relay.dropped = this_task, 0
    else:
        relay.spoil = this_task
    with client(lab, "after", impatient=True):
        if unread == "no answer":
            wait_until(lambda: relay.dropped > 2, 30)
            assert notice.count == tried and open_message(lab)["client_message_id"] == key
            relay.drop = None
        else:
            wait_until(lambda: relay.spoiled, 30)
        wait_until(lambda: key in sent(lab, task), 30)
        later = assert_next_mention_is_answered(lab, task, before)
        assert [row["client_message_id"] for row in answers(lab, task)] == [key, later]
        wait_until(lambda: no_open_message(lab))
        assert notice.count == tried + 1


def may_wake(lab, task, allowed):
    """The owner's own command for this session."""
    (install,) = json.loads(lab.dev.config_path.read_text())["installs"]
    rules = ["--room", task["room_id"], "--sender", lab.leader] if allowed else []
    subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "wake", "--config", lab.dev.config_path,
         install["harness_instance_id"], launched(lab, task)["session"], *rules],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
        stdout=subprocess.DEVNULL, timeout=30, check=True)


@pytest.mark.parametrize("lost", ["answer", "request"])
def test_an_open_answer_stays_an_answer(lab, relay, lost):
    """It has the same key as the notice would have, and still goes out as the answer (#1003).

    Contract: docs/modules/managed-workers.md, "A finished answer is delivered"."""
    answer = LostMessage(relay, b"SECOND", lost)
    with client(lab, "before", impatient=True) as proc:
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        message, = ask(lab, task, "one")
        wait_until(lambda: answer.count, 30)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    key, left = key_of(lab, message), open_message(lab)
    assert left["client_message_id"] == key and "SECOND" in left["text"]
    answer.on = False
    with client(lab, "after", impatient=True):
        later = assert_next_mention_is_answered(lab, task, before + 1)
        rows = answers(lab, task)
        assert [row["client_message_id"] for row in rows] == [key, later]
        assert rows[0]["text"] == left["text"] and ended(lab, task) == {}, "the answer was changed"
        wait_until(lambda: no_open_message(lab))


# --- without a record, and the other two notices -------------------------------------------------


def test_an_open_notice_about_a_mention_that_was_never_taken(lab, reads, relay, limits):
    """The worker wasn't back in time, so the journal has no row for the mention. The next Client has it back."""
    notice = LostMessage(relay, NO_ANSWER, "answer")
    dsh, task, message = waiting_mention(lab, reads)
    before, key = turns(dsh), key_of(lab, message)
    limits(wait=2, first=1)
    with unrestored(lab, reads, "before", task) as proc:
        time.sleep(4.5)
        reads.lost = lambda: False
        wait_until(lambda: notice.count, 30)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    assert marks(lab, task) == {} and open_message(lab)["client_message_id"] == key
    notice.on = False
    with client(lab, "after", impatient=True):
        later = assert_next_mention_is_answered(lab, task, before)
        assert [row["client_message_id"] for row in answers(lab, task)] == [key, later]
        wait_until(lambda: no_open_message(lab))
        assert list(ended(lab, task)) == [key]


def test_an_open_notice_from_a_worker_the_client_gave_up(lab, relay):
    """Its process record is damaged, so no Client takes it back. Each mention still gets its message."""
    notice = LostMessage(relay, NO_ANSWER, "answer")
    with client(lab, "first", impatient=True):
        dsh, task = ready_worker(lab)
    before = turns(dsh)
    with journal(lab) as db:
        db.execute("UPDATE launches SET pid=4000001, pgid=4000002, started='damaged' WHERE task=?", (task["task_id"],))
    with client(lab, "before", impatient=True) as proc:
        message, = ask(lab, task, "one")
        wait_until(lambda: notice.count, 30)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    key = key_of(lab, message)
    assert marks(lab, task) == {} and open_message(lab)["client_message_id"] == key
    notice.on = False
    with client(lab, "after", impatient=True):
        later, = ask(lab, task, "later")
        wait_until(lambda: key_of(lab, later) in sent(lab, task), 30)
        wait_until(lambda: no_open_message(lab))
        assert list(ended(lab, task)) == [key, key_of(lab, later)]
        assert len(answers(lab, task)) == 2 and turns(dsh) == before


def test_the_open_notice_about_a_first_turn(lab, relay, limits):
    limits(wait=3, first=1)
    notice = LostMessage(relay, b"could not start its first turn", "answer")
    with client(lab, "before", impatient=True) as proc:
        dsh, task, reads = first_turn_waits(lab, relay)
        wait_until(lambda: launched_state(lab, task) == "active", 30)
        reads.on = False
        wait_until(lambda: notice.count, 30)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    relay.drop = None
    key = f"worker-{task['task_id']}"
    assert open_message(lab)["client_message_id"] == key
    notice.on, before = False, turns(dsh)
    with client(lab, "after", impatient=True):
        later = assert_next_mention_is_answered(lab, task, before)
        assert [row["client_message_id"] for row in from_workers(lab)] == [key, later]
        assert sent(lab, task)[key]["text"] == could_not_start(task)


def test_the_open_notice_about_a_launch_does_not_hold_the_lead(lab, relay, limits):
    """The lead's own member sends this one, so it is the lead's queue that it holds."""
    limits(wait=3, first=1)
    Lost(relay, JOIN_ROOM, every=True)
    notice = LostMessage(relay, b"could not launch", "answer")
    with client(lab, "before", impatient=True) as proc:
        dsh, task = launch(lab)
        wait_until(lambda: notice.count, 40)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    assert open_message(lab)["text"] == could_not_launch(task)
    notice.on = False
    with client(lab, "after", impatient=True):
        wait_until(lambda: no_open_message(lab), 30)
        lab.call("send_message", client_message_id="from-the-lead", text="The lead goes on.")
        assert [row["client_message_id"] for row in messages(lab)] == [f"worker-{task['task_id']}", "from-the-lead"]
        assert launched_state(lab, task) == "blocked"
