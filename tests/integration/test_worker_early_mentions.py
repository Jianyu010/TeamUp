"""Mentions that reach a worker before the Supervisor has taken it back (#1041).

docs/modules/managed-workers.md, "A mention that arrives before the worker is restored". After a start or an outage the
Supervisor first claims a worker's session, then checks the lead and the worker, and only then takes
the worker back. From the claim on, the Client delivers the worker's mentions, so what comes first
is chance. Here the check gets no answer until the mentions were delivered.

The Client, the Server and the journal are real; the relay loses or holds the reads, and only the
native CLI is a stand-in. The 30 and the five minutes are a few seconds here.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import pytest
import test_worker_notice_recovery as recovery
from teamup_client.ipc import ClientError, call
from test_worker_client_loss import held as cli_runs
from test_worker_client_loss import kill_client, mention, turns, wait_until
from test_worker_client_loss import lab as _lab_fixture
from test_worker_notice_recovery import (
    answered,
    assert_redacted,
    client,
    hold_next,
    journal,
    launched,
    marks,
    notices,
    said,
    sent,
)
from test_worker_notice_recovery import relay as _relay_fixture
from test_worker_notice_recovery import two as _two_fixture

lab = _lab_fixture
relay = _relay_fixture
two = _two_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


class LeadIdentity:
    """Matches the reads in which the lead's session proves who it is.

    The Supervisor makes one before it claims the workers' sessions and another before it takes a
    worker back. The worker's own session makes the same read, so the lead is told apart by the
    credential that lists the room's tasks.
    """

    def __init__(self):
        self.lead, self.workers = None, {}
        self.lost = lambda: False  # Asked at each such read.
        self.only = None  # Match the reads of this task's worker instead.
        self.listening = threading.Event()  # Another session has opened its event stream.

    def search(self, data):
        credential = re.search(rb"\r\nauthorization: *([^\r]+)", data, re.IGNORECASE)
        if credential and re.match(rb"GET \S*/tasks\?", data):
            self.lead = credential[1]
        if credential and credential[1] != self.lead and (task := re.match(rb"GET \S*/tasks/([-0-9a-f]{36})[ ?]", data)):
            self.workers[task[1].decode()] = credential[1]
        if credential and credential[1] != self.lead and re.match(rb"GET \S*/events[ ?]", data):
            self.listening.set()
        whose = self.workers.get(self.only) if self.only else self.lead
        return (credential and credential[1] == whose
                and re.match(rb"GET \S*/members/me[ ?]", data) and self.lost())


@pytest.fixture
def reads(relay):
    relay.drop = LeadIdentity()
    return relay.drop


def stored(lab):
    """What the Client has decided about each mention it has stored, by message."""
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".notices.sqlite3")) as db:
        return dict(db.execute("SELECT message_id, harness_state FROM notices"))


def decide(lab, message, state):
    """Change that decision behind the Client's back."""
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".notices.sqlite3", autocommit=True)) as db:
        assert db.execute(
            "UPDATE notices SET harness_state=? WHERE message_id=?", (state, message)).rowcount == 1


def idle(lab, reads, task):
    wait_until(lambda: launched(lab, task)["pid"] is None and reads.lead)


def ask(lab, task, *keys):
    member = launched(lab, task)["member"]
    return [mention(lab, member, key)["message_id"] for key in keys]


def ask_while_stopped(lab, task, *keys):
    with lab.dev.daemon():  # A Client without workers: the mentions wait for the next one.
        messages = ask(lab, task, *keys)
        wait_until(lambda: set(messages) <= set(stored(lab)))
        return messages


def claimed(lab, task):
    """Whether the Supervisor has claimed the worker's session, so that mentions can reach it.
    The Supervisor asks for this state too, when it checks the worker."""
    worker, (install,) = launched(lab, task), json.loads(lab.dev.config_path.read_text())["installs"]
    status = asyncio.run(call(lab.dev.socket_path, install["binding_key"], "binding_status", {},
                              {"kind": worker["kind"], "id": worker["session"]}))
    assert worker["member"] in json.dumps(status), "that was not the worker's session"
    return status["wake_capable"]


@contextmanager
def unrestored(lab, reads, name, task, *, check=lambda: True, **client_options):
    """A Client that has claimed the worker, whose check then gets no answer. ``check`` says at
    each read whether it is lost, and may keep it waiting first."""

    def after_the_claim():
        try:
            return claimed(lab, task) and check()
        except (ConnectionError, FileNotFoundError):  # The Client doesn't listen yet.
            return False
        except ClientError:  # Nobody can tell, for example because the Server is away.
            return True

    reads.listening.clear()
    reads.lost = after_the_claim
    with client(lab, name, impatient=True, ready=None) as proc:
        assert reads.listening.wait(15), "the worker's session did not connect"
        wait_until(lambda: claimed(lab, task))
        yield proc


def is_ready(lab, name):
    return any(row[0] == "ready" for row in said(lab, name))


def restore(lab, reads, name):
    assert not is_ready(lab, name), "the worker was back too early"
    reads.lost = lambda: False
    wait_until(lambda: is_ready(lab, name), 30)


OPEN = (None, "waiting", "submitting", "not_allowed")


@contextmanager
def late_worker(lab, reads, name, task, messages):
    """A Client whose worker is back only after these mentions have arrived."""
    with unrestored(lab, reads, name, task) as proc:
        # Now the mentions can be delivered, and an ordinary start needs a few hundredths of a
        # second for that. A Client that keeps them waiting, as it should, takes the whole time.
        until = time.monotonic() + 3
        while time.monotonic() < until and any(stored(lab).get(m) in OPEN for m in messages):
            time.sleep(0.05)
        assert set(messages) <= set(stored(lab)), "the mentions did not arrive"
        restore(lab, reads, name)
        yield proc


def answers(lab, task):
    """The worker's answers to mentions in the order of the room."""
    rows = [row for key, row in sent(lab, task).items() if key.startswith("wake-")]
    return sorted(rows, key=lambda row: row["message_id"])


def ended(lab, task):
    """The messages that say a mention will not be answered, by key."""
    return {key: row for key, row in sent(lab, task).items() if "will not answer" in row["text"]}


def the_end(task):
    return f"TeamUp · the worker for task #{task['task_number']} will not answer this mention."


def key_of(lab, message):
    """The key of the worker's answer to this mention, once the Client has stored the mention."""
    wait_until(lambda: message in stored(lab))
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".notices.sqlite3")) as db:
        (event,), = db.execute("SELECT event_id FROM notices WHERE message_id=?", (message,))
    return f"wake-{event}"


@pytest.fixture
def limits(monkeypatch):
    """Set how long a mention waits and how long the first restore call may take, in seconds,
    in every Client that the test starts from now on."""

    def set_to(*, wait, first):
        monkeypatch.setattr(recovery, "_IMPATIENT", recovery._IMPATIENT + f"""
import teamup_client._workers as workers
workers.MENTION_WAIT_SECONDS = {wait}
workers.FIRST_RESTORE_SECONDS = {first}
""")

    return set_to


def waiting_mention(lab, reads):
    """A worker with its first answer, and a mention that nobody has delivered yet."""
    dsh = lab.root / "dsh"
    with client(lab, "before"):
        task = answered(lab, dsh, "dsh")
        idle(lab, reads, task)
    message, = ask_while_stopped(lab, task, "one")
    return dsh, task, message


def assert_answered_once(lab, reads, task, message, before):
    """The worker answered this mention, and nobody was told that it won't."""
    wait_until(lambda: key_of(lab, message) in sent(lab, task))
    idle(lab, reads, task)
    assert "SECOND" in sent(lab, task)[key_of(lab, message)]["text"]
    assert ended(lab, task) == {}
    assert turns(lab.root / "dsh") == before + 1


def assert_a_restart_changes_nothing(lab, task, message, everything):
    """This mention is over: the next Client neither starts it nor writes about it again."""
    dsh = lab.root / "dsh"
    before = turns(dsh)
    with client(lab, "again"):
        settled(lab, "again")
        assert sent(lab, task) == everything
        assert stored(lab)[message] not in (*OPEN, "submitted")
    assert turns(dsh) == before


def settled(lab, name):
    """The Client has gone through its work: it has looked at a task that came after it."""
    other = lab.create("dsh")
    wait_until(lambda: ("duplicate_or_quota", other["task_number"], None) in said(lab, name))


def test_mentions_that_arrive_before_the_worker_are_answered_once_and_in_order(lab, reads):
    dsh = lab.root / "dsh"
    with client(lab, "before"):
        task = answered(lab, dsh, "dsh")
        idle(lab, reads, task)
    waiting = ask_while_stopped(lab, task, "one", "two")
    before = turns(dsh)
    with late_worker(lab, reads, "after", task, waiting):
        ask(lab, task, "three")
        wait_until(lambda: "sent" in marks(lab, task).values())
        try:
            wait_until(lambda: len(answers(lab, task)) == 3)
        except AssertionError:
            pytest.fail(f"the worker is back and answers, but mentions were lost: {marks(lab, task)}")
        idle(lab, reads, task)
        rows = answers(lab, task)
        # A mention's event has a higher number the later it was sent.
        assert [row["client_message_id"] for row in rows] == [f"wake-{event}" for event in sorted(marks(lab, task))]
        assert all("SECOND" in row["text"] for row in rows)
        assert set(marks(lab, task).values()) == {"sent"}
        assert turns(dsh) == before + 3, "a mention was answered more than once"


def test_a_mention_over_the_limit_is_refused_for_good(lab, reads):
    dsh = lab.root / "dsh"
    policy = json.loads(lab.policy.read_text())
    lab.policy.write_text(json.dumps(policy | {"max_followups": 1}))
    with client(lab, "before"):
        task = answered(lab, dsh, "dsh")
        ask(lab, task, "one")
        wait_until(lambda: len(answers(lab, task)) == 1)
        idle(lab, reads, task)
    allowed = marks(lab, task)
    over, = ask_while_stopped(lab, task, "two")
    before = turns(dsh)
    with unrestored(lab, reads, "after", task):
        wait_until(lambda: any(row[0] == "followup_quota" for row in said(lab, "after")))
        wait_until(lambda: stored(lab)[over] not in OPEN)
        decision = stored(lab)[over]
        assert decision != "submitted"
        restore(lab, reads, "after")  # The refusal did not have to wait for the worker.
    with client(lab, "again"):  # A refusal stays one: the next start doesn't ask the worker again.
        settled(lab, "again")
        assert not any(row[0] == "followup_quota" for row in said(lab, "again"))
        assert stored(lab)[over] == decision
        assert ended(lab, task) == {}, "a refusal is silent"
    assert marks(lab, task) == allowed
    assert turns(dsh) == before


def test_mentions_the_worker_took_never_run_again_after_a_crash(lab, reads):
    """The worker took both mentions, and the Client ends before it has noted that."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        idle(lab, reads, task)
        hold_next(dsh)
        taken = ask(lab, task, "one")
        cli_runs(dsh)
        taken += ask(lab, task, "two")
        wait_until(lambda: [stored(lab).get(m) for m in taken] == ["submitted"] * 2)
        running, queued = sorted(marks(lab, task))
        assert marks(lab, task) == {running: "running", queued: "queued"}
        kill_client(proc, [dsh])
    for message in taken:
        decide(lab, message, "waiting")
    before = turns(dsh)
    with late_worker(lab, reads, "after", task, taken):
        wait_until(lambda: marks(lab, task) == {running: "blocked", queued: "sent"})
        assert notices(lab, task) == [f"wake-{running}"]
        # The journal's record decides the delivery state: the second mention was taken.
        assert stored(lab)[taken[1]] == "submitted" and stored(lab)[taken[0]] not in OPEN
        ask(lab, task, "three")  # Later mentions are still answered, so nothing hangs.
        wait_until(lambda: len(answers(lab, task)) == 3)
        idle(lab, reads, task)
        assert ["SECOND" in row["text"] for row in answers(lab, task)] == [False, True, True]
        assert turns(dsh) == before + 2, "a mention from before the crash ran again"


@pytest.mark.parametrize("state", ["failed", "submitting", "unknown"])
def test_a_mention_an_older_version_closed_stays_closed(lab, reads, state):
    dsh, task, old = waiting_mention(lab, reads)
    decide(lab, old, state)
    before = turns(dsh)
    with late_worker(lab, reads, "after", task, [old]):
        new, = ask(lab, task, "two")
        wait_until(lambda: "sent" in marks(lab, task).values())
        idle(lab, reads, task)
        assert stored(lab)[old] == ("failed" if state == "failed" else "unknown")
        assert list(marks(lab, task).values()) == ["sent"]
        assert [row["client_message_id"] for row in answers(lab, task)] == [key_of(lab, new)]
        assert turns(dsh) == before + 1, "a mention from before the update started by surprise"


# --- how long a mention waits --------------------------------------------------------------------


@pytest.mark.parametrize("obstacle", ["errors", "first call", "retry"])
def test_a_mention_that_waited_too_long_never_starts(lab, reads, limits, obstacle):
    """The limit is reached while every restore call fails, while the first one has no outcome
    after its own limit, or while a retry is still running that then succeeds."""
    dsh, task, message = waiting_mention(lab, reads)
    limits(wait=4, first=2 if obstacle == "first call" else 1)
    before, calls, go_on = turns(dsh), [], threading.Event()

    def check():
        calls.append(time.monotonic())
        if obstacle == "first call" or (obstacle == "retry" and calls[-1] > calls[0] + 0.5):
            go_on.wait(9)  # The Client itself waits ten seconds for an answer.
            return False
        return True

    with unrestored(lab, reads, "after", task, check=check):
        time.sleep(7.5)  # The time is the condition here: both limits have passed.
        go_on.set()
        restore(lab, reads, "after")
        key = key_of(lab, message)
        wait_until(lambda: key in sent(lab, task), 30)
        assert sent(lab, task)[key]["text"] == the_end(task)
        assert sent(lab, task)[key]["mention_member_id"] == lab.leader
        later, = ask(lab, task, "later")
        wait_until(lambda: key_of(lab, later) in sent(lab, task))
        idle(lab, reads, task)
        assert "SECOND" in sent(lab, task)[key_of(lab, later)]["text"]
        assert turns(dsh) == before + 1, "something started for a mention that was over"
        assert_redacted(lab, "after")
        assert list(ended(lab, task)) == [key]
        everything = sent(lab, task)
    assert_a_restart_changes_nothing(lab, task, message, everything)


def test_a_first_call_that_succeeds_late_still_starts_the_mention(lab, reads, limits):
    dsh, task, message = waiting_mention(lab, reads)
    limits(wait=2, first=60)
    before, go_on = turns(dsh), threading.Event()
    with unrestored(lab, reads, "after", task, check=lambda: not go_on.wait(9)):
        time.sleep(5)  # More than the mention may wait, less than the call may take.
        go_on.set()
        restore(lab, reads, "after")
        assert_answered_once(lab, reads, task, message, before)


def test_time_without_the_server_does_not_count(lab, reads, relay, limits):
    dsh, task, message = waiting_mention(lab, reads)
    limits(wait=8, first=1)
    before = turns(dsh)
    with unrestored(lab, reads, "after", task):
        relay.down()
        time.sleep(12)
        relay.up()
        restore(lab, reads, "after")
        assert_answered_once(lab, reads, task, message, before)


def test_each_start_gives_a_waiting_mention_the_whole_time_again(lab, reads, limits):
    """The Client is killed while the mention waits: it was never taken, and still waits."""
    dsh, task, message = waiting_mention(lab, reads)
    limits(wait=8, first=1)
    before = turns(dsh)
    for name in ("first", "second"):
        with unrestored(lab, reads, name, task) as proc:
            time.sleep(5)
            assert stored(lab)[message] == "waiting" and marks(lab, task) == {}
            if name == "first":
                kill_client(proc, [dsh])
            else:
                restore(lab, reads, name)
                assert_answered_once(lab, reads, task, message, before)


def test_a_mention_of_an_ended_task_ends_in_silence(lab, reads):
    dsh, task, message = waiting_mention(lab, reads)
    with lab.dev.daemon():
        lab.call("finish_task", task_id=task["task_id"])
    before = turns(dsh)
    with unrestored(lab, reads, "after", task):
        restore(lab, reads, "after")
        wait_until(lambda: stored(lab)[message] not in OPEN)
        wait_until(lambda: any(number == task["task_number"] for _, number, _ in said(lab, "after")))
        assert_redacted(lab, "after")
        settled(lab, "after")
        assert list(sent(lab, task)) == [f"worker-{task['task_id']}"], "the lead was told something"
    assert turns(dsh) == before


def test_nothing_goes_out_for_a_worker_that_was_removed_from_the_room(lab, reads):
    dsh, task, _ = waiting_mention(lab, reads)
    worker = launched(lab, task)["member"]
    with closing(sqlite3.connect(lab.db)) as db:  # The Server's own record of the membership.
        (membership,), = db.execute(
            "SELECT membership_id FROM room_members WHERE room_id=? AND member_id=?", (task["room_id"], worker))
    with lab.dev.daemon():
        lab.call("remove_room_member", member_id=worker, membership_id=membership)
    before = turns(dsh)
    with client(lab, "after", impatient=True):
        settled(lab, "after")
        time.sleep(2)  # A retry comes after a second here.
        assert list(sent(lab, task)) == [f"worker-{task['task_id']}"], "the lead was told something"
        assert_redacted(lab, "after")
    assert turns(dsh) == before


def test_a_worker_the_client_gave_up_tells_the_lead(lab, reads):
    """The journal's process record is damaged, so the Client doesn't take the worker back."""
    dsh, task, message = waiting_mention(lab, reads)
    with journal(lab) as db:
        db.execute("UPDATE launches SET pid=4000001, pgid=4000002, started='damaged' WHERE task=?", (task["task_id"],))
    before = turns(dsh)
    with client(lab, "after", impatient=True):
        wait_until(lambda: key_of(lab, message) in sent(lab, task), 30)
        assert ended(lab, task)[key_of(lab, message)]["text"] == the_end(task)
        assert_redacted(lab, "after")
        everything = sent(lab, task)
    assert turns(dsh) == before
    assert_a_restart_changes_nothing(lab, task, message, everything)


def test_a_waiting_mention_does_not_hold_up_another_worker(lab, two, reads):
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before"):
        task, other = answered(lab, dsh, "dsh"), answered(lab, codex, "codex")
        idle(lab, reads, task)
        idle(lab, reads, other)
    waiting, = ask_while_stopped(lab, task, "one")
    free, = ask_while_stopped(lab, other, "two")
    before, at_once = turns(dsh), turns(codex)
    reads.only, reads.lost = task["task_id"], lambda: True  # Only this worker's own reads fail.
    with client(lab, "after", impatient=True, ready=None):
        wait_until(lambda: key_of(lab, free) in sent(lab, other))
        assert "SECOND" in sent(lab, other)[key_of(lab, free)]["text"] and turns(codex) == at_once + 1
        assert turns(dsh) == before and key_of(lab, waiting) not in sent(lab, task)
        reads.lost = lambda: False
        assert_answered_once(lab, reads, task, waiting, before)


# --- the message that a mention will not be answered ---------------------------------------------


@contextmanager
def expired(lab, reads, limits):
    """A mention has waited too long. The message about it is still to be sent."""
    dsh, task, message = waiting_mention(lab, reads)
    limits(wait=2, first=1)
    before = turns(dsh)
    with unrestored(lab, reads, "after", task):
        time.sleep(4.5)
        yield task, message, before


@pytest.mark.parametrize("lost", ["request", "answer"])
def test_a_lost_message_about_the_end_is_sent_again_under_its_key(lab, reads, relay, limits, monkeypatch, lost):
    monkeypatch.setattr(recovery, "NOTICE", b"will not answer this mention")
    with expired(lab, reads, limits) as (task, message, before):
        relay.lose = lost
        restore(lab, reads, "after")
        wait_until(lambda: relay.notices, 30)
        later, = ask(lab, task, "later")
        tried = relay.notices
        if lost == "request":
            wait_until(lambda: relay.notices > tried + 1, 30)  # It's still being tried.
            assert turns(lab.root / "dsh") == before, "a later answer overtook the message"
        relay.lose = None
        wait_until(lambda: key_of(lab, later) in sent(lab, task), 60)
        rows = answers(lab, task)
        assert [row["client_message_id"] for row in rows] == [key_of(lab, message), key_of(lab, later)]
        assert rows[0]["text"] == the_end(task) and "SECOND" in rows[1]["text"]
        assert turns(lab.root / "dsh") == before + 1


def test_a_refused_message_about_the_end_is_not_sent_again(lab, reads, relay, limits, monkeypatch):
    monkeypatch.setattr(recovery, "NOTICE", b"will not answer this mention")
    with expired(lab, reads, limits) as (task, message, before):
        relay.refuse_once = re.compile(b"will not answer this mention")
        restore(lab, reads, "after")
        wait_until(lambda: relay.notices, 30)
        later, = ask(lab, task, "later")
        wait_until(lambda: key_of(lab, later) in sent(lab, task), 30)
        idle(lab, reads, task)
        time.sleep(2)  # A retry comes after a second here.
        assert relay.notices == 1, "a refused message was sent again"
        assert [row["client_message_id"] for row in answers(lab, task)] == [key_of(lab, later)]
        assert stored(lab)[message] not in (*OPEN, "submitted")
        assert turns(lab.root / "dsh") == before + 1
        assert_redacted(lab, "after")


# --- a crash around the journal record -----------------------------------------------------------

_CRASH = """
import os, re, sqlite3
class Journal(sqlite3.Connection):
    def execute(self, statement, *args):
        record = re.match(r"\\s*INSERT\\s.*INTO\\s+replies\\b", statement, re.IGNORECASE | re.DOTALL)
        if record and {before}:
            os._exit(9)
        result = super().execute(statement, *args)
        if record:
            if self.in_transaction:
                self.commit()
            os._exit(9)
        return result
connect = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: connect(*args, **{{"factory": Journal, **kwargs}})
"""


@pytest.mark.parametrize("moment", ["before", "after"])
def test_a_client_that_ends_around_the_journal_record_loses_nothing(lab, reads, monkeypatch, moment):
    dsh, task, message = waiting_mention(lab, reads)
    before, normal = turns(dsh), recovery._IMPATIENT
    monkeypatch.setattr(recovery, "_IMPATIENT", normal + _CRASH.format(before=moment == "before"))
    with client(lab, "crash", impatient=True, ready=None) as proc:
        assert proc.wait(timeout=30) == 9
    assert list(marks(lab, task).values()) == ([] if moment == "before" else ["queued"])
    left = stored(lab)[message]
    monkeypatch.setattr(recovery, "_IMPATIENT", normal)
    with client(lab, "after", impatient=True):
        assert_answered_once(lab, reads, task, message, before)
        assert left == "waiting", "the mention was marked before the journal had it"
        assert stored(lab)[message] not in ("failed", "unknown")


def test_a_mention_offered_again_during_its_turn_counts_as_taken(lab, reads):
    """Its delivery state got lost, so it's offered once more while the worker answers it."""
    dsh = lab.root / "dsh"
    with client(lab, "before"):
        task = answered(lab, dsh, "dsh")
        idle(lab, reads, task)
        before = turns(dsh)
        hold_next(dsh)
        first, = ask(lab, task, "one")
        cli_runs(dsh)
        wait_until(lambda: stored(lab).get(first) == "submitted")
        assert list(marks(lab, task).values()) == ["running"]
        decide(lab, first, "waiting")
        second, = ask(lab, task, "two")  # A new mention makes the Client look at what is open.
        wait_until(lambda: stored(lab).get(second) == "submitted")
        assert stored(lab)[first] == "submitted", "the running mention was not counted as taken"
        (dsh / "exit").touch()
        wait_until(lambda: "sent" in marks(lab, task).values())
        idle(lab, reads, task)
        assert turns(dsh) == before + 2, "a mention started twice"
