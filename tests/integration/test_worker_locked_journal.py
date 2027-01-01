"""A Client whose worker journal is locked by another program (#1084).

docs/modules/managed-workers.md. The Client starts without workers, everything else works, and the
workers come back without a restart once the journal opens. The Client, the Server, the journal
and its lock are real. Only the worker's CLI and the DSH app of the other chat are stand-ins.
"""

import asyncio
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from uuid import uuid4

import pytest
from _worker_answers import (
    answer_text,
    assert_delivered_once,
    finished,
    held_in,
    key,
    kill,
    lab,  # noqa: F401 - the fixture
    relay,  # noqa: F401 - the fixture
    release,
    save_a_lease_of_its_app,
    swallow,
    wait_for,
    worker_client,
)
from teamup_client.ipc import ClientError, call
from test_dsh_wake import DSH_INSTANCE, bridge_records, running_bridge
from test_worker_client_loss import alive, held, journal, mention, messages, turns
from test_worker_client_loss import lab as _lab  # noqa: F401 - the fixture behind lab
from test_worker_notice_recovery import (
    answered,
    ask,
    hold_next,
    launched,
    lose_client_and_keeper,
    said,
    sent,
)

from tests._env import allow, minimal_env
from tests._source import CLIENT_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

#: Long enough for several tries to open the journal.
LOCKED_FOR = 8


def journal_path(lab):  # noqa: F811
    return lab.dev.socket_path.with_name(lab.dev.socket_path.name + ".workers.sqlite3")


@contextmanager
def locked(lab):  # noqa: F811
    """Another program holds the whole journal. Until the end, this test can't read it either."""
    journal_path(lab).touch(mode=0o600)
    with journal(lab) as db:
        db.execute("BEGIN EXCLUSIVE")
        yield
        db.execute("ROLLBACK")


def answers(lab):  # noqa: F811
    """A Client that has just started may still turn a chat away."""
    try:
        return bool(lab.call("get_board"))
    except ClientError:
        return False


@contextmanager
def client_without_journal(lab, name="locked"):  # noqa: F811
    """A Client with the worker option that started while the journal was locked."""
    with worker_client(lab, name, impatient=True, ready=False) as proc:
        wait_for(lambda: proc.poll() is not None or answers(lab), "the Client answers nobody", 20)
        yield proc
        assert proc.poll() is None, "the Client ended"


@contextmanager
def client_without_journal_until(lab):  # noqa: F811
    """The same Client before and after the lock. Yields what ends the lock."""
    with locked_until(lab) as unlock, client_without_journal(lab):
        yield unlock


@contextmanager
def locked_until(lab):  # noqa: F811
    lock = locked(lab)
    lock.__enter__()
    held_now = [lock]

    def unlock():
        while held_now:
            held_now.pop().__exit__(None, None, None)

    try:
        yield unlock
    finally:
        unlock()


def is_ready(lab, name="locked"):  # noqa: F811
    return any(state == "ready" for state, _, _ in said(lab, name))


def assert_no_worker_ran(lab, home, ran, seconds=3):  # noqa: F811
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        assert turns(home) == ran, "a worker started while the journal was locked"
        assert not is_ready(lab)
        time.sleep(0.05)


def spoken_by_others(lab):  # noqa: F811
    """What anybody but the lead said, without the Server's own lines."""
    return [row["text"] for row in messages(lab)
            if row["sender_member_id"] not in (lab.leader, "00000000-0000-4000-8000-000000000000")]


# --- Everything else works ------------------------------------------------------------------------


@pytest.fixture
def other(lab):  # noqa: F811
    """Another chat of the same Client, in a DSH app that is running."""
    state = lab.root / "app" / "wake.state.json"
    session, binding_key = str(uuid4()), secrets.token_urlsafe(32)
    config = json.loads(lab.dev.config_path.read_text())
    config["bindings"].append({
        "harness_instance_id": DSH_INSTANCE, "session_key": session, "harness": "dsh",
        "binding_key": binding_key, "member_token": secrets.token_urlsafe(32),
    })
    lab.dev.config_path.write_text(json.dumps(config | {"dsh_state": str(state)}))

    def chat(method, **params):
        return asyncio.run(call(lab.dev.socket_path, binding_key, method, params, {"kind": "dsh", "id": session}))

    with running_bridge(state) as capture:
        chat.texts = lambda: [row["content"][0]["text"] for row in bridge_records(capture)]
        yield chat


def assert_said_once(lines):
    """The clean-up of old answers may add its own line, once (#1079)."""
    own = [line for line in lines if line[0] != "answer_journal_unavailable"]
    assert len(own) == 1, lines
    assert len(lines) <= 2, lines


def reach_other_chat(lab, other):  # noqa: F811
    """It registers, gets a mention in its app and answers."""
    member = other("register", name="Reviewer", description="Reviews changes.")["member_id"]
    room = lab.call("get_board")["room_id"]
    other("join_room", room_id=room)
    other("ack_board", room_id=room, version=other("get_board", room_id=room)["version"])
    wait_for(lambda: other("binding_status")["wake_readiness"]["state"] == "ready",
             "the other chat is not ready", 20)
    mention(lab, member, "one")
    wait_for(lambda: any("follow-up marker" in text for text in other.texts()),
             "the mention did not reach the other chat", 30)
    other("send_message", room_id=room, client_message_id="answer", text="Done.")
    assert "Done." in spoken_by_others(lab)


def test_another_chat_gets_its_mention_while_the_journal_is_locked(lab, other):  # noqa: F811
    with locked(lab), client_without_journal(lab):
        reach_other_chat(lab, other)
        assert not is_ready(lab)


def test_the_client_answers_at_once_while_it_tries_to_open_the_journal(lab):  # noqa: F811
    """SQLite waits five seconds for a lock by default. Nobody else may wait with it."""
    with locked(lab), client_without_journal(lab):
        slowest, deadline = 0.0, time.monotonic() + LOCKED_FOR
        while time.monotonic() < deadline:
            before = time.monotonic()
            lab.call("get_board")
            slowest = max(slowest, time.monotonic() - before)
            time.sleep(0.02)
        assert slowest < allow(2), f"a chat waited {slowest:.1f} s"


def test_the_client_says_once_that_it_has_no_workers(lab):  # noqa: F811
    """One line for all tries, and none of the journal's details in it."""
    with locked(lab), client_without_journal(lab):
        wait_for(lambda: said(lab, "locked"), "no line says that the journal can't be opened", 15)
        time.sleep(LOCKED_FOR)
        lines = said(lab, "locked")
    assert_said_once(lines)
    log = (lab.root / "locked.log").read_text()
    for private in (lab.root, lab.dev.binding_key, "database is locked", "Traceback"):
        assert str(private) not in log
    assert journal_path(lab).name not in json.dumps(lines)


def test_the_client_stops_cleanly_while_the_journal_is_locked(lab):  # noqa: F811
    with locked(lab), client_without_journal(lab) as proc:
        time.sleep(2)
        before = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        try:
            assert proc.wait(timeout=allow(5)) in (0, -signal.SIGTERM)
        except subprocess.TimeoutExpired:
            pytest.fail(f"the Client still runs after {time.monotonic() - before:.0f} s")
        assert "Traceback" not in (lab.root / "locked.log").read_text()
        # The context expects a Client that runs to its end.
        proc.poll = lambda: None
        proc.terminate = proc.kill = lambda: None


# --- The workers come back ------------------------------------------------------------------------


def test_a_task_from_that_time_gets_its_worker_without_a_restart(lab):  # noqa: F811
    """The journal is empty here: this Client never had a worker."""
    home = lab.root / "dsh"
    with client_without_journal_until(lab) as unlock:
        task = lab.create("dsh")
        assert_no_worker_ran(lab, home, 0)
        assert spoken_by_others(lab) == [], "the request was refused"
        unlock()
        wait_for(lambda: any("FIRST" in text for text in spoken_by_others(lab)), "the task got no answer", 45)
        assert list(sent(lab, task)) == [key(task)]
        assert turns(home) == 2  # the check of the CLI and the task


def test_a_mention_for_a_worker_waits_and_is_answered_once(lab):  # noqa: F811
    home = lab.root / "dsh"
    with worker_client(lab, "before"):
        task = answered(lab, home, "dsh")
        worker = launched(lab, task)["member"]
        ran, said_before = turns(home), spoken_by_others(lab)
    with client_without_journal_until(lab) as unlock:
        mention(lab, worker, "while-locked")
        assert_no_worker_ran(lab, home, ran)
        assert spoken_by_others(lab) == said_before, "the mention was refused"
        unlock()
        wait_for(lambda: len(spoken_by_others(lab)) > len(said_before), "the mention got no answer", 45)
        time.sleep(3)
        assert len(new := spoken_by_others(lab)[len(said_before):]) == 1, new
        assert "SECOND" in new[0]
        assert turns(home) == ran + 1


def test_a_mention_for_a_worker_never_goes_to_its_app_before_the_journal_opens(lab, other):  # noqa: F811
    """An earlier Client saved the worker's chat as an ordinary one of its app, and that app is
    running (#1108). Until the journal says whose chat it is, the mention waits."""
    home = lab.root / "dsh"
    with worker_client(lab, "before"):
        task = answered(lab, home, "dsh")
        worker = launched(lab, task)["member"]
        ran, said_before = turns(home), spoken_by_others(lab)
    save_a_lease_of_its_app(lab, task)
    with client_without_journal_until(lab) as unlock:
        mention(lab, worker, "while-locked")
        assert_no_worker_ran(lab, home, ran)
        assert other.texts() == [], "the worker's mention went to the app"
        unlock()
        wait_for(lambda: len(spoken_by_others(lab)) > len(said_before), "the mention got no answer", 45)
        time.sleep(3)
        assert len(new := spoken_by_others(lab)[len(said_before):]) == 1, new
        assert "SECOND" in new[0]
        assert turns(home) == ran + 1 and other.texts() == []


def test_a_leftover_worker_is_stopped_before_any_worker_starts(lab):  # noqa: F811
    """The CLI of a killed Client still runs. Only the journal can prove whose it is."""
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["dsh", "codex"])
    with worker_client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        hold_next(dsh)
        ask(lab, task, "one")
        lose_client_and_keeper(proc, held(dsh))
    assert alive(dsh / "cli") and alive(dsh / "child")
    ran = turns(codex)
    with client_without_journal_until(lab) as unlock:
        lab.create("codex")
        assert_no_worker_ran(lab, codex, ran)
        assert alive(dsh / "cli"), "the leftover was stopped without the journal's proof"
        unlock()
        wait_for(lambda: turns(codex) > ran, "no worker started", 45)
        assert not alive(dsh / "cli") and not alive(dsh / "child"), "a worker started beside the leftover"
        states = [state for state, _, _ in said(lab, "locked")]
        assert states.index("leftover_stopped") < states.index("ready")
        wait_for(lambda: any("was interrupted" in text for text in spoken_by_others(lab)),
                 "the lead is not told about the interrupted turn", 30)


def test_a_saved_answer_waits_for_the_journal(lab, relay):  # noqa: F811
    relay.on(lambda seen: seen.answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_for(relay.answers, "the answer was never sent", 30)
        kill(proc)
    assert "journal" in held_in(lab, answer_text(lab, task, "FIRST"))
    start = relay.now()
    with client_without_journal_until(lab) as unlock:
        time.sleep(LOCKED_FOR)
        assert relay.said(start) == [], "the answer went out while the journal was locked"
        unlock()
        assert_delivered_once(lab, relay, task)
        assert turns(lab.root / "dsh") == 2


def test_a_permission_withdrawn_meanwhile_starts_no_worker(lab):  # noqa: F811
    home = lab.root / "dsh"
    with client_without_journal_until(lab) as unlock:
        lab.create("dsh")
        lab.policy.unlink()
        unlock()
        time.sleep(LOCKED_FOR)
        assert turns(home) == 0 and not is_ready(lab)
        lab.call("get_board")


# --- A damaged journal is another case ------------------------------------------------------------


def test_a_damaged_journal_still_stops_the_start(lab):  # noqa: F811
    """Unchanged: waiting would not repair it. The file stays as it is."""
    journal_path(lab).touch(mode=0o600)
    journal_path(lab).write_bytes(b"not a database, " * 512)
    before = journal_path(lab).read_bytes()
    done = subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
         "--worker-policy", lab.policy],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
        capture_output=True, text=True, timeout=allow(30), check=False,
    )
    assert done.returncode not in (0, None)
    assert journal_path(lab).read_bytes() == before


def put_in_place(lab, contents):  # noqa: F811
    """Another file takes the journal's place in one step, without the lock of the old one."""
    new = journal_path(lab).with_name("replacement")
    new.touch(mode=0o600)
    new.write_bytes(contents)
    new.replace(journal_path(lab))


def test_workers_return_when_a_journal_that_was_damaged_after_the_lock_is_repaired(lab, other):  # noqa: F811
    """The Client runs already, so it goes on without workers and keeps trying."""
    home, damaged = lab.root / "dsh", b"not a database, " * 512
    with worker_client(lab, "before"):
        task = answered(lab, home, "dsh")
        worker = launched(lab, task)["member"]
        ran, said_before = turns(home), spoken_by_others(lab)
    good = journal_path(lab).read_bytes()
    with client_without_journal_until(lab) as unlock:
        mention(lab, worker, "while-locked")
        assert_no_worker_ran(lab, home, ran)
        lines = said(lab, "locked")
        put_in_place(lab, damaged)
        unlock()
        wait_for(lambda: len(said(lab, "locked")) > len(lines), "no line names the damaged journal", 15)

        # Several more tries, and another chat that works meanwhile.
        reach_other_chat(lab, other)
        assert_no_worker_ran(lab, home, ran, LOCKED_FOR)
        assert_said_once(said(lab, "locked")[len(lines):])
        assert journal_path(lab).read_bytes() == damaged, "the Client changed the damaged file"
        assert spoken_by_others(lab) == [*said_before, "Done."], "the mention was refused"

        put_in_place(lab, good)
        wait_for(lambda: any("SECOND" in text for text in spoken_by_others(lab)),
                 "the waiting mention got no answer after the repair", 45)
        time.sleep(3)
        assert len(answers := spoken_by_others(lab)[len(said_before) + 1:]) == 1, answers
        assert turns(home) == ran + 1
    log = (lab.root / "locked.log").read_text()
    for private in (lab.root, lab.dev.binding_key, "not a database", "Traceback"):
        assert str(private) not in log


def test_the_lock_of_these_tests_is_the_reported_one(lab):  # noqa: F811
    """Neither reading nor writing is possible, as in the report (#1084)."""
    with locked(lab), closing(sqlite3.connect(
        f"file:{journal_path(lab)}?mode=ro", uri=True, timeout=0
    )) as db, pytest.raises(sqlite3.OperationalError, match="locked"):
        db.execute("SELECT count(*) FROM sqlite_master")
