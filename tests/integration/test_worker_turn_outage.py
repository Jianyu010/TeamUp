"""The Server goes away or gives no answer while a worker's turn begins (#1057).

docs/modules/managed-workers.md, "When the Server is away as a turn begins", "The first task turn"
and "When retries stop". The worker has joined its task or taken a mention, and nothing has been
started for that turn yet. The Client, the Server and the journal are real; the relay takes the
Server away or loses the turn's own reads, and only the native CLI is a stand-in.
"""

import os
import re
import sqlite3
import time
from contextlib import closing

import pytest
import test_worker_notice_recovery as recovery
from teamup_core._room_changes import rotate_generation
from test_worker_client_loss import held, kill_client
from test_worker_client_loss import lab as _lab_fixture
from test_worker_early_mentions import (
    answers,
    ask,
    ended,
    from_workers,
    give_back,
    key_of,
    settled,
    stored,
    the_end,
)
from test_worker_early_mentions import limits as _limits_fixture
from test_worker_notice_recovery import (
    answered,
    assert_redacted,
    client,
    hold_next,
    journal,
    launched,
    launched_state,
    marks,
    notices,
    sent,
    turns,
    wait_until,
)
from test_worker_notice_recovery import relay as _relay_fixture
from test_worker_notice_recovery import two as _two_fixture

lab = _lab_fixture
limits = _limits_fixture
relay = _relay_fixture
two = _two_fixture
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


class FirstTurnBegins:
    """Matches the first check after the worker has joined its task."""

    joined = False

    def search(self, data):
        if data.startswith(b"POST") and b"join_task" in data:
            self.joined = True
        return self.joined and re.match(rb"GET \S*/account/members[ ?]", data)


class Unanswered:
    """Matches the reads with which a turn begins, while the Client stays connected.

    A turn for a mention reads the mention's text. The first turn has none, and there it is the
    worker's own read of its task, once it has joined it. The lead reads tasks too, and is told apart by the credential
    that lists the room's tasks.
    """

    def __init__(self, what):
        self.what, self.lead, self.on, self.count = what, None, True, 0
        self.begins = FirstTurnBegins()
        self.begun = what == "mention"
        self.workers, self.only = {}, None  # Match the reads of this task's worker alone.

    def search(self, data):
        self.begun = self.begun or bool(self.begins.search(data))
        credential = re.search(rb"\r\nauthorization: *([^\r]+)", data, re.IGNORECASE)
        if credential and re.match(rb"GET \S*/tasks\?", data):
            self.lead = credential[1]
        if credential and credential[1] != self.lead and (task := re.match(rb"GET \S*/tasks/([-0-9a-f]{36})[ ?]", data)):
            self.workers[task[1].decode()] = credential[1]
        read = rb"messages\?after=\d+&limit=1 " if self.what == "mention" else rb"tasks/[-0-9a-f]{36}[ ?]"
        if not (self.on and self.begun and self.lead and credential and credential[1] != self.lead
                and re.match(rb"GET \S*/" + read, data)
                and (self.only is None or self.workers[self.only] == credential[1])):
            return False
        self.count += 1
        return True


def hold_back(relay, what):
    """From now on no turn of this kind can begin, and the Client stays connected."""
    relay.drop = Unanswered(what)
    return relay.drop


def ready_worker(lab, kind="dsh"):
    home = lab.root / kind
    task = answered(lab, home, kind)
    wait_until(lambda: launched(lab, task)["pid"] is None)
    return home, task


def waiting(lab, relay, task, *keys):
    """These mentions are taken, and the turn for the first has asked and got no answer."""
    reads = hold_back(relay, "mention")
    wait_until(lambda: reads.lead)
    messages = ask(lab, task, *keys)
    taken(lab, task, messages, reads)
    return reads, messages


def taken(lab, task, messages, reads):
    wait_until(lambda: len(marks(lab, task)) == len(messages) and reads.count)
    time.sleep(1.5)  # A retry comes after a second here.
    assert set(marks(lab, task).values()) == {"queued"}, f"the mention lost its place: {marks(lab, task)}"


def first_turn_waits(lab, relay):
    """A worker that has joined its task, and whose first turn gets no answer."""
    dsh = lab.root / "dsh"
    (dsh / "hold").write_text("0")
    reads = hold_back(relay, "first")
    wait_until(lambda: reads.lead)
    task = lab.create("dsh")
    wait_until(lambda: reads.count)
    time.sleep(1.5)
    assert launched_state(lab, task) == "queued", f"the first turn is {launched_state(lab, task)}"
    entry = launched(lab, task)
    assert [entry[column] for column in ("pid", "pgid", "started", "reply_event")] == [None] * 4
    assert turns(dsh) == 1, "only the probe has run"
    return dsh, task, reads


def assert_nothing_more(lab, name, home, everything, runs):
    """The Client has gone through its work, and nothing was started or said."""
    settled(lab, name)
    time.sleep(2)  # A retry comes after a second here.
    assert from_workers(lab) == everything, "something was said"
    assert turns(home) == runs, "a turn started"


def change_on_the_server(lab, statement, *values):
    """The Server's own record, because nobody can reach the Server through the relay."""
    with closing(sqlite3.connect(lab.db, autocommit=True, timeout=5)) as db:
        assert db.execute(statement, values).rowcount == 1


# --- a mention waits -----------------------------------------------------------------------------


@pytest.mark.parametrize("changed", ["policy", "task", "lead"])
def test_a_retry_after_an_outage_checks_everything_again(lab, relay, changed):
    """All of it was in order when the turn began. An answer from before the outage counts for nothing."""
    policy = lab.policy.read_bytes()
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before, everything = turns(dsh), from_workers(lab)
        relay.leave_after = LastTurnBegins(lab, task, 1)
        ask(lab, task, "one")
        wait_until(lambda: relay.leave_after is None)
        time.sleep(1)
        assert list(marks(lab, task).values()) == ["queued"], "the mention lost its place"
        if changed == "policy":
            lab.policy.unlink()
        elif changed == "task":
            change_on_the_server(lab, "UPDATE tasks SET status='finished' WHERE task_id=?", task["task_id"])
        else:
            change_on_the_server(lab, "UPDATE tasks SET creator_member_id=? WHERE task_id=?",
                                 launched(lab, task)["member"], task["task_id"])
        relay.up()
        wait_until(lambda: list(marks(lab, task).values()) == ["blocked"], 40)
        assert_redacted(lab, "client")
    if changed == "policy":
        give_back(lab, policy)
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, everything, before)


@pytest.mark.parametrize("withdrawn", ["policy", "membership"])
def test_withdrawn_permission_ends_the_wait_in_silence(lab, relay, withdrawn):
    policy = lab.policy.read_bytes()
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before, everything = turns(dsh), from_workers(lab)
        reads, _ = waiting(lab, relay, task, "one")
        if withdrawn == "policy":
            lab.policy.unlink()  # The Client sees that by itself, although no read is answered.
        else:
            worker = launched(lab, task)["member"]
            with closing(sqlite3.connect(lab.db)) as db:
                (membership,), = db.execute("SELECT membership_id FROM room_members WHERE room_id=? AND member_id=?",
                                            (task["room_id"], worker))
            lab.call("remove_room_member", member_id=worker, membership_id=membership)
            reads.on = False
        wait_until(lambda: list(marks(lab, task).values()) == ["blocked"])
        reads.on = False
        assert_redacted(lab, "client")
    if withdrawn == "policy":
        give_back(lab, policy)
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, everything, before)


@pytest.mark.parametrize("end", ["killed", "stopped"])
def test_the_next_client_starts_waiting_mentions_once_and_in_order(lab, relay, end):
    with client(lab, "client", impatient=True) as proc:
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        reads, _ = waiting(lab, relay, task, "one", "two")
        if end == "killed":
            kill_client(proc, [dsh])
    assert set(marks(lab, task).values()) == {"queued"}, "the end of the Client ended a waiting mention"
    reads.on = False
    with client(lab, "again", impatient=True):
        wait_until(lambda: set(marks(lab, task).values()) == {"sent"}, 40)
        rows = answers(lab, task)
        assert [row["client_message_id"] for row in rows] == [f"wake-{event}" for event in sorted(marks(lab, task))]
        assert all("SECOND" in row["text"] for row in rows)
        assert_nothing_more(lab, "again", dsh, from_workers(lab), before + 2)


def test_a_waiting_turn_does_not_hold_up_another_worker(lab, two, relay):
    reads = hold_back(relay, "mention")
    reads.on = False
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        codex, other = ready_worker(lab, "codex")
        before, at_once = turns(dsh), turns(codex)
        assert reads.lead and task["task_id"] in reads.workers
        reads.only, reads.on = task["task_id"], True
        held_up = ask(lab, task, "one")
        taken(lab, task, held_up, reads)
        free, = ask(lab, other, "two")
        wait_until(lambda: key_of(lab, free) in sent(lab, other))
        assert "SECOND" in sent(lab, other)[key_of(lab, free)]["text"] and turns(codex) == at_once + 1
        assert list(marks(lab, task).values()) == ["queued"] and turns(dsh) == before
        reads.on = False
        wait_until(lambda: key_of(lab, held_up[0]) in sent(lab, task), 40)
        assert "SECOND" in sent(lab, task)[key_of(lab, held_up[0])]["text"]


def test_at_the_limit_the_lead_is_told_and_the_next_mention_has_its_own_time(lab, relay, limits):
    """Both mentions wait equally long, but the second only behind the first."""
    limits(wait=6, first=1)
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        reads, (first, second) = waiting(lab, relay, task, "one", "two")
        wait_until(lambda: key_of(lab, first) in sent(lab, task), 30)
        assert sorted(marks(lab, task).values()) == ["blocked", "queued"], "the first one was not final"
        assert turns(dsh) == before
        time.sleep(2)  # The second one gets no answer either, but its time has only just begun.
        assert list(ended(lab, task)) == [key_of(lab, first)], "waiting behind another turn counted"
        reads.on = False
        wait_until(lambda: key_of(lab, second) in sent(lab, task), 30)
        assert list(ended(lab, task)) == [key_of(lab, first)]
        assert sent(lab, task)[key_of(lab, first)]["text"] == the_end(task)
        assert sent(lab, task)[key_of(lab, first)]["mention_member_id"] == lab.leader
        assert "SECOND" in sent(lab, task)[key_of(lab, second)]["text"]
        wait_until(lambda: sorted(marks(lab, task).values()) == ["blocked", "sent"])
        assert_redacted(lab, "client")
        everything = from_workers(lab)
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, everything, before + 1)


def test_time_offline_does_not_count(lab, relay, limits):
    limits(wait=4, first=1)
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        relay.leave_after = LastTurnBegins(lab, task, 1)
        message, = ask(lab, task, "one")
        wait_until(lambda: relay.leave_after is None)
        time.sleep(8)
        relay.up()
        wait_until(lambda: key_of(lab, message) in sent(lab, task), 40)
        assert "SECOND" in sent(lab, task)[key_of(lab, message)]["text"]
        assert turns(dsh) == before + 1


# --- nothing starts twice ------------------------------------------------------------------------

# Ends the Client as it begins the second of the two writes that record the start of a turn.
_HALF_SAVED = """
import os, re, sqlite3
seen = set()
def watch(statement):
    if re.search(r"UPDATE\\s+launches\\s.*\\bpid\\s*=\\s*\\d", statement, re.I | re.S):
        seen.add("process")
    elif re.search(r"UPDATE\\s+launches\\s.*\\bpid\\s*=\\s*NULL", statement, re.I | re.S):
        seen.clear()  # An earlier turn is over.
    elif re.search(r"UPDATE\\s+replies\\s.*'running'", statement, re.I | re.S):
        seen.add("turn")
    if len(seen) == 2:
        os._exit(9)
connect = sqlite3.connect
def watched(*args, **kwargs):
    db = connect(*args, **kwargs)
    db.set_trace_callback(watch)
    return db
sqlite3.connect = watched
"""


def test_a_half_saved_start_leaves_the_mention_waiting(lab, monkeypatch):
    """The process and the start of the turn are saved together or not at all."""
    normal = recovery._IMPATIENT
    monkeypatch.setattr(recovery, "_IMPATIENT", normal + _HALF_SAVED)
    with client(lab, "crash", impatient=True) as proc:
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        message, = ask(lab, task, "one")
        assert proc.wait(timeout=20) == 9
    assert list(marks(lab, task).values()) == ["queued"] and launched(lab, task)["pid"] is None
    time.sleep(2.5)  # The gate ends by itself.
    assert turns(dsh) == before
    monkeypatch.setattr(recovery, "_IMPATIENT", normal)
    with client(lab, "again", impatient=True):
        wait_until(lambda: key_of(lab, message) in sent(lab, task), 40)
        assert "SECOND" in sent(lab, task)[key_of(lab, message)]["text"] and notices(lab, task) == []
        assert_nothing_more(lab, "again", dsh, from_workers(lab), before + 1)


def test_a_failed_save_is_not_tried_again(lab):
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before, everything = turns(dsh), from_workers(lab)
        with journal(lab) as db:
            db.execute("CREATE TRIGGER refuse BEFORE UPDATE OF pid ON launches WHEN NEW.pid IS NOT NULL "
                       "BEGIN SELECT RAISE(ABORT, 'private-write-failure'); END")
        ask(lab, task, "one")
        wait_until(lambda: list(marks(lab, task).values()) == ["blocked"])
        with journal(lab) as db:
            db.execute("DROP TRIGGER refuse")
        assert_nothing_more(lab, "client", dsh, everything, before)
        assert_redacted(lab, "client", "private-write-failure")


def test_a_turn_that_ran_never_starts_again_after_an_outage(lab, relay):
    """The answer can't be sent. That is #1003; here it only must not start the turn again."""
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        hold_next(dsh)
        ask(lab, task, "one")
        held(dsh)
        relay.down()
        time.sleep(1)
        (dsh / "exit").touch()
        time.sleep(2)
        relay.up()
        wait_until(lambda: not set(marks(lab, task).values()) & {"queued", "running"}, 40)
        settled(lab, "client")
        time.sleep(2)
        assert turns(dsh) == before + 1
    with client(lab, "again", impatient=True):
        settled(lab, "again")
        time.sleep(2)
        assert turns(dsh) == before + 1, "a turn that ran was started again"


# --- the first turn ------------------------------------------------------------------------------


def first_answer(lab, task):
    wait_until(lambda: f"worker-{task['task_id']}" in sent(lab, task), 40)
    return sent(lab, task)[f"worker-{task['task_id']}"]["text"]


def test_a_first_turn_survives_an_outage_as_it_begins(lab, relay):
    dsh = lab.root / "dsh"
    (dsh / "hold").write_text("0")
    relay.leave_after = FirstTurnBegins()
    with client(lab, "client", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: relay.leave_after is None)
        time.sleep(1)
        assert turns(dsh) == 1, "only the probe has run"
        relay.up()
        wait_until(lambda: launched_state(lab, task) in ("active", "blocked"), 40)
        assert launched_state(lab, task) == "active", "the worker was lost"
        assert "FIRST" in first_answer(lab, task)
        assert_nothing_more(lab, "client", dsh, from_workers(lab), 2)
        assert len(from_workers(lab)) == 1


def test_the_next_client_starts_a_waiting_first_turn_before_the_mentions(lab, relay):
    """The probe, the registration and the joining are not repeated."""
    with client(lab, "client", impatient=True) as proc:
        dsh, task, reads = first_turn_waits(lab, relay)
        member = launched(lab, task)["member"]
        early, = ask(lab, task, "early")
        wait_until(lambda: stored(lab).get(early) not in (None, "submitting"))
        kill_client(proc, [dsh])
    assert launched_state(lab, task) == "queued"
    with client(lab, "again", impatient=True):
        late, = ask(lab, task, "late")
        time.sleep(3)  # Both mentions reach the worker, and its first turn still waits.
        assert from_workers(lab) == [] and turns(dsh) == 1
        assert launched_state(lab, task) == "queued"
        reads.on = False
        assert "FIRST" in first_answer(lab, task)
        wait_until(lambda: len(answers(lab, task)) == 2, 40)
        rows = sorted(from_workers(lab), key=lambda row: row["message_id"])
        assert [row["client_message_id"] for row in rows] == [
            f"worker-{task['task_id']}", key_of(lab, early), key_of(lab, late)]
        assert all("SECOND" in row["text"] for row in rows[1:])
        assert launched(lab, task)["member"] == member and launched_state(lab, task) == "active"
        assert_nothing_more(lab, "again", dsh, from_workers(lab), 4)


def test_at_the_limit_of_the_first_turn_the_lead_is_told_and_the_worker_stays(lab, relay, limits):
    limits(wait=4, first=1)
    with client(lab, "client", impatient=True):
        dsh, task, reads = first_turn_waits(lab, relay)
        # The message needs the read that gets no answer, so the state is seen before it.
        wait_until(lambda: launched_state(lab, task) == "active", 30)
        assert from_workers(lab) == []
        reads.on = False
        assert first_answer(lab, task) == (
            f"TeamUp · the worker for task #{task['task_number']} could not start its first turn.")
        assert sent(lab, task)[f"worker-{task['task_id']}"]["mention_member_id"] == lab.leader
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
        assert_redacted(lab, "client")
        assert_nothing_more(lab, "client", dsh, from_workers(lab), 1)
        later, = ask(lab, task, "later")
        wait_until(lambda: key_of(lab, later) in sent(lab, task), 40)
        assert turns(dsh) == 2, "the mention started more than its own turn"
        everything = from_workers(lab)
        assert len(everything) == 2
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, everything, 2)


def test_a_finished_task_ends_a_waiting_first_turn_in_silence(lab, relay):
    with client(lab, "client", impatient=True):
        dsh, task, reads = first_turn_waits(lab, relay)
        lab.call("finish_task", task_id=task["task_id"])
        reads.on = False
        wait_until(lambda: launched_state(lab, task) == "blocked", 30)
        assert_redacted(lab, "client")
        assert_nothing_more(lab, "client", dsh, [], 1)
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, [], 1)


def test_a_first_turn_that_may_have_started_is_never_resumed(lab, relay):
    """Only the state that says it is waiting permits that. Nobody can know here whether the first answer
    went out, so the lead hears once that the worker has ended (#1095), and a further start adds nothing.
    """
    with client(lab, "client", impatient=True):
        dsh, task, reads = first_turn_waits(lab, relay)
    reads.on = False
    with journal(lab) as db:
        db.execute("UPDATE launches SET state='starting' WHERE task=?", (task["task_id"],))
    with client(lab, "again", impatient=True):
        wait_until(lambda: from_workers(lab))
        everything = from_workers(lab)
        message, = everything
        assert message["client_message_id"] == f"ended-{task['task_id']}"
        assert (message["sender_member_id"], message["mention_member_id"]) == (launched(lab, task)["member"], lab.leader)
        assert message["text"] == (
            f"TeamUp · the worker for task #{task['task_number']} ended when its Client stopped. If its answer isn't "
            "above, it will not come. It can't answer further messages. Please create a new task.")
        assert_nothing_more(lab, "again", dsh, everything, 1)
        assert launched_state(lab, task) == "ended"
    with client(lab, "once more", impatient=True):
        assert_nothing_more(lab, "once more", dsh, everything, 1)


# --- a mention that waited behind a turn -------------------------------------------------------


def test_a_mention_that_waited_behind_a_turn_survives_an_outage_past_its_end(lab, relay):
    """The Server goes away while the mention waits behind another turn, and is still away when
    that turn ends. The mention keeps its place and is answered once when the Server is back."""
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        hold_next(dsh)
        first, = ask(lab, task, "one")
        held(dsh)
        second, = ask(lab, task, "two")
        wait_until(lambda: len(marks(lab, task)) == 2)
        assert list(marks(lab, task).values()) == ["running", "queued"]
        relay.down()  # The Server goes away while "two" waits behind the turn of "one".
        (dsh / "exit").touch()  # That turn ends while the Server is away.
        wait_until(lambda: marks(lab, task)[int(key_of(lab, first)[5:])] == "blocked", 30)
        time.sleep(3)  # The turn of "two" begins now, and the Server is still away.
        assert list(marks(lab, task).values()) == ["blocked", "queued"], marks(lab, task)
        relay.up()
        wait_until(lambda: key_of(lab, second) in sent(lab, task), 40)
        assert "SECOND" in sent(lab, task)[key_of(lab, second)]["text"]
        assert turns(dsh) == before + 2, "a turn started twice"
        wait_until(lambda: list(marks(lab, task).values()) == ["blocked", "sent"])
        assert key_of(lab, first) not in sent(lab, task)
        everything = from_workers(lab)
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, everything, before + 2)


# --- a check before the turn that cannot be repeated ------------------------------------------------


class ClosedByTheQueue:
    """What happens to the requests of a turn that is still in its checks.

    A marker that closes: the relay drops that request, and the Server's generation turns before
    the Client can ask again. The queue then closes the request as unknown without a retry.
    A marker that notes: the journal is read when a request with it goes out.
    """

    def __init__(self, lab, task, *steps):
        self.lab, self.task, self.steps, self.seen = lab, task, list(steps), []

    def search(self, data):
        if not (data.startswith(b"POST") and self.steps and self.steps[0][0] in data):
            return False
        marker, closes = self.steps.pop(0)
        self.seen.append((marker, dict(marks(self.lab, self.task))))
        if not closes:
            return False
        with closing(sqlite3.connect(self.lab.db, autocommit=True, timeout=5)) as db:
            rotate_generation(db)
        return True


@pytest.mark.parametrize("notice", ["told", "closed"], ids=["notice goes out", "notice is closed too"])
def test_a_check_that_cannot_be_repeated_ends_the_turn_with_its_notice(lab, relay, notice):
    """The queue closes a check before the turn as unknown without a retry. The turn ends at
    once, is final first, and the lead gets the usual notice once under the original key. If the
    queue closes the notice itself too, its attempts end and the next mention is answered."""
    with client(lab, "client", impatient=True):
        dsh, task = ready_worker(lab)
        before = turns(dsh)
        steps = [(b'"acknowledge_board"', True),
                 (b"will not answer this mention", notice == "closed")]
        closed = ClosedByTheQueue(lab, task, *steps)
        relay.drop = closed
        message, = ask(lab, task, "one")
        wait_until(lambda: len(marks(lab, task)) == 1, 30)
        (event,) = marks(lab, task)
        wait_until(lambda: marks(lab, task)[event] == "blocked", 30)
        if notice == "told":
            wait_until(lambda: key_of(lab, message) in sent(lab, task), 30)
            assert closed.seen[-1][1][event] == "blocked", "the notice went out before the turn was final"
            assert sent(lab, task)[key_of(lab, message)]["text"] == the_end(task)
            assert sent(lab, task)[key_of(lab, message)]["mention_member_id"] == lab.leader
            assert turns(dsh) == before, "a turn ran"
            everything = from_workers(lab)
            assert len(ended(lab, task)) == 1
        else:
            wait_until(lambda: len(closed.seen) == 2, 30)
            assert closed.seen[-1][1][event] == "blocked", "the notice went out before the turn was final"
            # The attempts end, so the next mention is not left waiting behind them. Its own turn
            # acknowledges the Board with a new request (#1068), so it is answered.
            later, = ask(lab, task, "later")
            wait_until(lambda: len(marks(lab, task)) == 2, 30)
            wait_until(lambda: key_of(lab, later) in sent(lab, task), 30)
            assert "SECOND" in sent(lab, task)[key_of(lab, later)]["text"]
            assert key_of(lab, message) not in sent(lab, task)
            assert turns(dsh) == before + 1, "the ended turn ran after all"
            everything = from_workers(lab)
            assert ended(lab, task) == {}
        relay.drop = None
        assert_nothing_more(lab, "client", dsh, everything, turns(dsh))
    with client(lab, "again", impatient=True):
        assert_nothing_more(lab, "again", dsh, everything, turns(dsh))
