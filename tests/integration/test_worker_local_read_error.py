"""The Client's own journal can't be read or written for a moment while a new worker waits (#1143, F33).

docs/modules/managed-workers.md, "The first task turn". A local I/O or database error is no refusal:
the launch stays `queued` and is tried again under the same checks and the same time limit, with and
without a restart, and one worker's error doesn't hold up another worker. A real refusal still ends
the launch at once and silently, and a turn whose start was recorded never starts again.

The Client, the Server and the journal are real, and only the native CLI is a stand-in. The lead is
also the controller, and another member of the same account asks for the workers, so that every
launch has an approval in the journal. A hook in the Client takes SQLite's own exclusive lock on the
journal around one chosen statement, so the statement fails as it does next to another program.

The last part is about the process proof (F44): what the system says about a leftover process can't
be read for a moment either.
"""

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
import time
from hashlib import sha256
from uuid import uuid4

import pytest
import test_worker_notice_recovery as recovery
from teamup_client._config import owner_key, read_config
from teamup_client.ipc import ClientError, call
from test_worker_client_loss import kill_client
from test_worker_client_loss import lab as _lab_fixture
from test_worker_early_mentions import key_of, settled, stored, unrestored
from test_worker_early_mentions import limits as _limits_fixture
from test_worker_early_mentions import reads as _reads_fixture
from test_worker_launch_outage import (
    BOARD,
    JOIN_TASK,
    Kept,
    Lost,
    LostLater,
    could_not_start,
    restore_server,
)
from test_worker_notice_recovery import (
    alive,
    assert_gone,
    assert_kept,
    assert_no_notice_while,
    assert_nothing_ran_again,
    assert_one_notice,
    assert_redacted,
    client,
    journal,
    launched,
    launched_state,
    leave_a_group,
    lines,
    marks,
    mention,
    messages,
    notices,
    said,
    sent,
    turns,
    wait_until,
)
from test_worker_notice_recovery import relay as _relay_fixture

from tests import _process_answers
from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture
reads = _reads_fixture
limits = _limits_fixture
relay = _relay_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

# The statements that can fail, as they stand in the code with single spaces.
APPROVAL = "SELECT requester, membership, scope FROM worker_consents"
MEMBER = "UPDATE launches SET member="
STARTED = "UPDATE launches SET state='starting' WHERE task=? AND state='queued'"
ACTIVE = "UPDATE launches SET state='active' WHERE task=?"

_FAULT = '''
import json, sqlite3
from pathlib import Path
fault = Path({fault!r})
connect = sqlite3.connect


class Journal(sqlite3.Connection):
    """Fails the statement that the test names, for as often and for the worker that it names."""

    recorded = False

    def execute(self, sql, parameters=()):
        text = " ".join(sql.split())
        try:
            want = json.loads(fault.read_text())
        except (OSError, ValueError):
            want = None
        if want and want["left"]:
            if want["after"]:
                # The commit that holds this statement goes through, and then an error follows.
                if text.startswith(want["sql"]):
                    self.recorded = True
                elif text == "COMMIT" and self.recorded:
                    super().execute(sql, parameters)
                    self.count(want)
                    raise sqlite3.OperationalError("disk I/O error")
            elif text.startswith(want["sql"]) and (want["only"] is None or want["only"] in parameters):
                return self.locked(want, sql, parameters)
        return super().execute(sql, parameters)

    def count(self, want):
        want["left"] -= 1
        want["seen"] += 1
        new = fault.with_suffix(".new")
        new.write_text(json.dumps(want))
        new.replace(fault)

    def locked(self, want, sql, parameters):
        other = connect(path, autocommit=True, timeout=5)
        try:
            other.execute("BEGIN EXCLUSIVE")
            super().execute("PRAGMA busy_timeout = 0")
            self.count(want)
            return super().execute(sql, parameters)
        finally:
            other.close()
            super().execute("PRAGMA busy_timeout = 5000")


def instrument(name, *args, **kwargs):
    global path
    base = str(name).partition("?")[0]
    if base.endswith(".workers.sqlite3") and "mode=ro" not in str(name):
        path = base.removeprefix("file://")
        kwargs["factory"] = Journal
    return connect(name, *args, **kwargs)


sqlite3.connect = instrument
'''


class Fault:
    """What fails in every Client that runs from now on; ``seen`` is how often it really did."""

    def __init__(self, lab):
        self.path = lab.root / "fault.json"

    def fail(self, statement, *, times=10**6, only=None, after=False):
        self._write({"sql": statement, "left": times, "seen": 0, "after": after, "only": only})

    def _write(self, value):
        new = self.path.with_suffix(".test")
        new.write_text(json.dumps(value))
        new.replace(self.path)

    def end(self):
        self._write(None)

    @property
    def seen(self):
        return (json.loads(self.path.read_text()) or {"seen": 0})["seen"]


@pytest.fixture
def fault(lab, monkeypatch):
    path = lab.root / "fault.json"
    monkeypatch.setattr(recovery, "_IMPATIENT", recovery._IMPATIENT + _FAULT.format(fault=str(path)))
    return Fault(lab)


def approved_workers(lab, kinds):
    """Another member may ask for these workers, and the owner has said yes to all of them."""
    key = secrets.token_urlsafe(32)
    config = json.loads(lab.dev.config_path.read_text())
    config["bindings"].append({"harness_instance_id": "peer", "session_key": "other", "binding_key": key,
                               "member_token": secrets.token_urlsafe(32)})
    lab.dev.config_path.write_text(json.dumps(config))

    def peer(method, **params):
        return asyncio.run(call(lab.dev.socket_path, key, method, params))

    room = json.loads(lab.policy.read_text())["room_id"]
    with lab.dev.daemon():
        lab.asker = peer("register", name="Asker", description="Asks for workers.")["member_id"]
        peer("join_room", room_id=room, client_request_id="join")
        peer("ack_board", room_id=room, version=peer("get_board", room_id=room)["version"])
        roster = lab.call("list_room_members")["members"]
        lab.policy.unlink()
        subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "workers", "authorize",
             "--config", lab.dev.config_path, "--install", "workers", "--ask",
             "--receiver", "desktop", "test-agent", "--room", room, "--workspace", lab.root / "workspace",
             "--quota", str(len(kinds)), "--homes", lab.root, "--allow", *kinds, "--output", lab.policy],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(lab.root / "bin")},
                            home=lab.dev.config_path.parent),
            stdout=subprocess.DEVNULL, timeout=30, check=True,
        )
    with client(lab, "approve", impatient=True):
        pass
    membership, = [row["membership_id"] for row in roster if row["member_id"] == lab.asker]
    with journal(lab) as db:
        for kind in kinds:
            db.execute("INSERT INTO worker_consents VALUES (?, ?, ?, ?, ?, 'allow')", (
                str(uuid4()), sha256(lab.policy.read_bytes()).hexdigest(), kind, lab.asker, membership))
    lab.ask = lambda task, key: peer(
        "send_message", room_id=room, client_message_id=key, text="follow-up marker",
        mention_member_id=launched(lab, task)["member"])["message_id"]
    lab.create = lambda kind: peer(
        "create_task", room_id=room, title=f"[ask:{kind}@{lab.leader}] Review",
        description="test task marker", client_task_id=secrets.token_hex(8))


@pytest.fixture
def one(lab, fault):
    approved_workers(lab, ["dsh"])
    (lab.root / "dsh" / "hold").write_text("0")


@pytest.fixture
def pair(lab, fault):
    kinds = ["dsh", "codex"]
    approved_workers(lab, kinds)
    for kind in kinds:
        (lab.root / kind / "hold").write_text("0")


@pytest.fixture
def three(lab, fault):
    kinds = ["dsh", "codex", "claude-code"]
    approved_workers(lab, kinds)
    for kind in kinds:
        (lab.root / kind / "hold").write_text("0")


def answers(lab, task):
    return [row["text"] for row in messages(lab) if row["client_message_id"] == f"worker-{task['task_id']}"]


def once_connected(ask):
    """A Client that has just started answers only when it has reached the Server."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return ask()
        except ClientError as error:
            if error.code != "unavailable" or time.monotonic() > deadline:
                raise
            time.sleep(0.1)


def looks_for_new_tasks(lab, name):
    """The Client has dealt with what it found at its start, and takes the tasks that come from now on."""
    wait_until(lambda: ("ready", None, None) in said(lab, name), 20)


def assert_answered_once(lab, name, task, kind="dsh"):
    """One probe, one first turn, one answer, and the journal knows the worker."""
    wait_until(lambda: launched_state(lab, task) in ("active", "blocked"), 40)
    assert launched_state(lab, task) == "active", said(lab, name)
    wait_until(lambda: answers(lab, task))
    settled(lab, name)
    time.sleep(2)  # A retry comes after a second here.
    answer, = answers(lab, task)
    assert "FIRST" in answer
    assert turns(lab.root / kind) == 2, "the probe or the first turn ran again"
    row = launched(lab, task)
    member, = lab.call("get_task", task_id=task["task_id"])["participant_member_ids"]
    assert row["member"] == member and row["epoch"], "the journal doesn't know the worker's member"


def assert_over(lab, name, task):
    """The launch has ended for good, and nobody in the room hears of it."""
    wait_until(lambda: launched_state(lab, task) == "blocked", 40)
    settled(lab, name)
    time.sleep(2)
    assert launched_state(lab, task) == "blocked"
    assert turns(lab.root / "dsh") == 1, "only the probe has run"
    assert messages(lab) == []


def leave_waiting(lab, relay, kinds=("dsh",)):
    """A Client is killed while the first turns still wait for the answer to a task join."""
    lost = Lost(relay, JOIN_TASK, every=True)
    with client(lab, "before", impatient=True) as proc:
        tasks = [lab.create(kind) for kind in kinds]
        wait_until(lambda: lost.count and all(
            launched_state(lab, task) == "queued" and launched(lab, task)["member"] for task in tasks), 40)
        kill_client(proc, [lab.root / kind for kind in kinds])
    assert [launched_state(lab, task) for task in tasks] == ["queued"] * len(tasks)
    lost.on = False
    return tasks


# --- The error is no refusal ---------------------------------------------------------------------


@pytest.mark.parametrize("statement", [APPROVAL, MEMBER], ids=["read the approval", "save the member"])
def test_a_locked_journal_does_not_end_a_waiting_launch(lab, fault, one, statement):
    fault.fail(statement, times=3)
    with client(lab, "client", impatient=True):
        task = lab.create("dsh")
        assert_answered_once(lab, "client", task)
        assert fault.seen == 3, "the journal was not locked as often as planned"


@pytest.mark.parametrize("times", [1, 3])
def test_a_locked_journal_does_not_end_a_launch_that_waited_for_the_next_client(lab, relay, fault, one, times):
    """The first read belongs to the restoration, and a later one can belong to the turn's checks."""
    task, = leave_waiting(lab, relay)
    fault.fail(APPROVAL, times=times)
    with client(lab, "again", impatient=True, ready=None):
        once_connected(lambda: messages(lab))
        assert_answered_once(lab, "again", task)
        assert fault.seen == times, "the journal was not locked as often as planned"


def test_an_outage_right_after_the_failed_read_does_not_forget_the_launch(lab, relay, fault, pair):
    """The Server doesn't answer this one worker when it is tried again. A later task doesn't wait for it."""
    kept = Kept(relay)
    task, = leave_waiting(lab, relay)
    joined = next(data for data in kept.asked if JOIN_TASK in data)
    worker = re.search(rb"(?i)\r\nauthorization: ([^\r]+)", joined)[1]  # Only its own requests carry this.
    fault.fail(APPROVAL, times=1)
    relay.drop = re.compile(re.escape(worker))
    with client(lab, "again", impatient=True, ready=None):
        looks_for_new_tasks(lab, "again")
        assert fault.seen == 1
        before = relay.dropped
        wait_until(lambda: relay.dropped > before, 20)
        later = lab.create("codex")
        wait_until(lambda: answers(lab, later), 40)
        assert launched_state(lab, task) == "queued", said(lab, "again")
        relay.drop = None
        assert_answered_once(lab, "again", task)
        assert_answered_once(lab, "again", later, "codex")


@pytest.mark.parametrize("restart", [False, True], ids=["no restart", "restart"])
def test_one_row_that_stays_unreadable_holds_up_nobody_else(lab, relay, fault, three, restart):
    """Another worker that waits gets its turn, and so does a task that comes later."""
    if restart:
        stuck, other = leave_waiting(lab, relay, ("dsh", "codex"))
    fault.fail(APPROVAL, only="dsh")
    with client(lab, "client", impatient=True, ready=None if restart else True):
        once_connected(lambda: messages(lab))
        if not restart:
            stuck, other = lab.create("dsh"), lab.create("codex")
        wait_until(lambda: fault.seen, 20)
        looks_for_new_tasks(lab, "client")
        later = lab.create("claude-code")
        for task in (other, later):
            wait_until(lambda task=task: answers(lab, task), 40)
            assert "FIRST" in answers(lab, task)[0]
        assert launched_state(lab, stuck) == "queued", said(lab, "client")
        assert turns(lab.root / "dsh") == 1, "a turn started without its approval"
        fault.end()
        assert_answered_once(lab, "client", stuck)
        assert_answered_once(lab, "client", other, "codex")
        assert_answered_once(lab, "client", later, "claude-code")


def test_a_damaged_approval_holds_up_nobody_else(lab, relay, three):
    """Nothing is staged in this Client: SQLite itself can't read the saved value, now or later."""
    damaged, other = leave_waiting(lab, relay, ("dsh", "codex"))
    with journal(lab) as db:
        db.execute("UPDATE worker_consents SET scope=CAST(x'ff' AS TEXT) WHERE task=?", (damaged["task_id"],))
    with client(lab, "client", impatient=True, ready=None):
        once_connected(lambda: messages(lab))
        looks_for_new_tasks(lab, "client")
        later = lab.create("claude-code")
        for task in (other, later):
            wait_until(lambda task=task: answers(lab, task), 40)
            assert "FIRST" in answers(lab, task)[0]
        assert turns(lab.root / "dsh") == 1, "a turn started without its approval"


def test_an_error_that_stays_ends_the_launch_at_the_limit(lab, fault, one, limits):
    limits(wait=6, first=1)
    fault.fail(APPROVAL)
    with client(lab, "client", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: fault.seen, 40)
        begin = time.monotonic()
        wait_until(lambda: launched_state(lab, task) == "blocked", 40)
        assert time.monotonic() - begin > 3, "the launch ended at the first error"
        fault.end()
        settled(lab, "client")
        time.sleep(2)
        assert launched_state(lab, task) == "blocked"
        assert turns(lab.root / "dsh") == 1, "only the probe has run"


@pytest.mark.parametrize("times", [1, 6], ids=["once", "for a while"])
def test_a_question_that_waits_for_its_worker_survives_a_failed_read(lab, fault, one, reads, times):
    """The Server says nothing about the worker at first, and then the approval can't be read."""
    with client(lab, "before", impatient=True):
        task = lab.create("dsh")
        assert_answered_once(lab, "before", task)
        wait_until(lambda: reads.lead)
    with lab.dev.daemon():  # A Client without workers: the question waits for the next one.
        question = lab.ask(task, "question")
        wait_until(lambda: question in stored(lab))
    with unrestored(lab, reads, "after", task):
        wait_until(lambda: stored(lab)[question] == "waiting")
        fault.fail(APPROVAL, times=times)
        wait_until(lambda: fault.seen, 20)
        reads.lost = lambda: False
        key = key_of(lab, question)
        wait_until(lambda: [row for row in messages(lab) if row["client_message_id"] == key], 40)
        answer, = [row["text"] for row in messages(lab) if row["client_message_id"] == key]
        assert "SECOND" in answer, answer
        assert fault.seen == times
        assert turns(lab.root / "dsh") == 3, "the question ran more than once"


def test_an_admitted_worker_stays_active_when_that_is_hard_to_save(lab, relay, fault, one):
    """Its first turn can't start any more. The outcome is saved once the journal can be written."""
    lost = LostLater(relay, BOARD, skip=1)
    fault.fail(ACTIVE, times=2)
    with client(lab, "client", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: lost.count and lab.call("get_task", task_id=task["task_id"])["participant_member_ids"], 30)
        restore_server(lab)
        wait_until(lambda: launched_state(lab, task) in ("active", "blocked"), 30)
        assert launched_state(lab, task) == "active", said(lab, "client")
        assert fault.seen == 2
        wait_until(lambda: messages(lab), 30)
        assert answers(lab, task) == [could_not_start(task)]
        assert turns(lab.root / "dsh") == 1, "the first turn ran"


# --- Unchanged: nothing starts twice -------------------------------------------------------------


@pytest.mark.parametrize("moment", ["before the start", "after the answer"])
def test_an_error_after_the_recorded_start_never_leads_to_a_second_start(lab, fault, one, moment):
    """The start is in the journal, then an error follows: the CLI has not run yet, or it has answered."""
    early = moment == "before the start"
    fault.fail(STARTED if early else ACTIVE, times=1, after=early)
    with client(lab, "client", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: fault.seen, 40)
        settled(lab, "client")
        time.sleep(3)
        ran = turns(lab.root / "dsh")
        assert ran == (1 if early else 2)
        assert launched_state(lab, task) != "queued"
    with client(lab, "again", impatient=True):
        settled(lab, "again")
        time.sleep(3)
        assert turns(lab.root / "dsh") == ran, "the first turn started again"
        assert len([text for text in answers(lab, task) if "FIRST" in text]) == ran - 1


# --- Unchanged: a refusal ------------------------------------------------------------------------


@pytest.mark.parametrize("restart", [False, True], ids=["no restart", "restart"])
@pytest.mark.parametrize("refusal", ["malformed approval", "no approval", "binding"])
def test_a_refusal_ends_a_waiting_launch_at_once_and_silently(lab, relay, one, refusal, restart):
    def refuse(task):
        if refusal == "binding":
            owner = owner_key(read_config(lab.dev.config_path, load_trust=False))
            asyncio.run(call(lab.dev.socket_path, owner, "decide_session", {
                "harness_instance_id": "workers", "session_key": launched(lab, task)["session"],
                "state": "rejected"}))
            return
        with journal(lab) as db:
            db.execute("UPDATE worker_consents SET scope='junk' WHERE task=?" if refusal == "malformed approval"
                       else "DELETE FROM worker_consents WHERE task=?", (task["task_id"],))

    if restart:
        task, = leave_waiting(lab, relay)
        if refusal == "binding":
            with lab.dev.daemon():
                once_connected(lambda: refuse(task))
        else:
            refuse(task)
    else:
        lost = Lost(relay, JOIN_TASK, every=True)
    with client(lab, "client", impatient=True):
        if not restart:
            task = lab.create("dsh")
            wait_until(lambda: lost.count and launched_state(lab, task) == "queued", 40)
            refuse(task)
            lost.on = False
        assert_over(lab, "client", task)


# --- Unchanged: an error that has nothing to do with the Client's saved data ---------------------


@pytest.mark.parametrize("missing", ["program", "working folder"])
def test_a_missing_program_or_folder_ends_a_waiting_launch(lab, relay, one, missing):
    lost = Lost(relay, JOIN_TASK, every=True)
    with client(lab, "client", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: lost.count and launched_state(lab, task) == "queued", 40)
        if missing == "program":
            (lab.root / "harness").unlink()
        else:
            (lab.root / "workspace").rmdir()
        lost.on = False
        assert_over(lab, "client", task)


# --- What the system says about a leftover process can't be read (#1143, F44) --------------------
#
# "The second check" and "A stop that failed": a proof that couldn't be read is no answer. The
# process record, the reply link and the running mark stay, the worker takes no new turn, the lead
# hears nothing, and the next start tries again. Only a real "no" settles the entry. The leftover
# group is real, and so is the whole path from ``open`` and libproc up to the journal: a hook in the
# Client replaces only the system's answers about that one group (tests/_process_answers.py). The
# cases for each system's own answers are in test_keeper_proof.py.

AT = pytest.mark.parametrize("when", ["first", "second"], ids=["first proof", "second proof"])


@pytest.fixture
def other_answers(lab, monkeypatch):
    """Starts a Client to which the system answers differently about one group."""
    def start(name, group, answer, when):
        log = lab.root / f"{name}-answers"
        text = _process_answers.hook(group, answer, when, log)
        monkeypatch.setattr(recovery, "_REFUSE_STOP", text.replace("{", "{{").replace("}", "}}"))
        return client(lab, name, refuse_stop=group), lambda: log.read_text().split() if log.exists() else []
    return start


def leftover_lines(lab, name, task):
    return [row for row in said(lab, name) if row[0].startswith("leftover") and row[1] == task["task_number"]]


@AT
@pytest.mark.parametrize("answer", _process_answers.UNREADABLE)
def test_a_proof_that_cannot_be_read_keeps_everything_until_the_next_start(lab, other_answers, answer, when):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "later")
    ran = turns(dsh)
    start, asked = other_answers("after", record["pgid"], answer, when)
    with start:
        wait_until(lambda: set(asked()) & {"process", "group"})
        mention(lab, record["member"], "two")
        assert_no_notice_while(lab, 4, task)
        assert_kept(lab, task, event, record)
        assert turns(dsh) == ran, "a turn started next to the old group"
        assert alive(dsh / "cli") and alive(dsh / "child")
        assert asked().count("stop") == (when == "second"), "a group was stopped without a proof"
        assert len(leftover_lines(lab, "after", task)) == 1
        assert_redacted(lab, "after", record["pid"], record["started"])
    # The ordinary end of the Client clears nothing either.
    assert_kept(lab, task, event, record)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_stopped"))
        assert_gone(dsh)
        wait_until(lambda: notices(lab, task) == [f"wake-{event}"])
        # The question that waited is answered now, in one new turn.
        wait_until(lambda: len(set(sent(lab, task)) & {f"wake-{number}" for number in marks(lab, task)}) == 2, 30)
        # The process record goes when the answer is saved, and the mark once it has arrived.
        wait_until(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values())
        assert notices(lab, task) == [f"wake-{event}"] and turns(dsh) == ran + 1
        assert marks(lab, task)[event] == "blocked"


def test_a_first_turn_whose_proof_cannot_be_read_is_kept_too(lab, other_answers):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "first")
    ran = turns(dsh)
    start, asked = other_answers("after", record["pgid"], "too many open files", "first")
    with start:
        wait_until(asked)
        assert_no_notice_while(lab, 4, task)
        assert_kept(lab, task, event, record)
        assert alive(dsh / "cli") and "stop" not in asked()
    with client(lab, "again"):
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
        assert_nothing_ran_again(lab, "again", {dsh: ran})


@AT
@pytest.mark.parametrize("answer", _process_answers.DENIED)
def test_a_real_no_settles_the_entry_in_the_same_start(lab, other_answers, answer, when):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "later")
    start, asked = other_answers("after", record["pgid"], answer, when)
    with start:
        assert_one_notice(lab, task, event)
        assert set(asked()) & {"process", "group"}
        # It is not ours by now, so nothing stops it.
        assert asked().count("stop") == (when == "second")
        assert alive(dsh / "cli") and alive(dsh / "child")
    with client(lab, "again"):
        time.sleep(2)  # A second notice would come in this time.
        assert len(notices(lab, task)) == 1 and alive(dsh / "cli")
