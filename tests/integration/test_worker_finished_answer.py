"""A worker's finished answer survives the end of the Client (#1003).

Contract: docs/modules/managed-workers.md, "A finished answer is delivered, an unfinished
one is reported" and its table of states (pull request 1005). The cases that do not depend
on wording, in the task's order, with a real Client, a real Server and a real kill:

1. The Client is killed while it sends a finished answer, once when the Server never received
   it and once when it had; then the next answer on that task.
2. The connection breaks while the answer is sent, and the Client keeps running.
3. Killed before the answer is finished: only the notice, and the turn never runs again.
4. Every reason for which nothing may be sent any more.
5. Two restarts during an outage, then recovery.
6. The text appears in no log, on no stderr and in no status.

The stand-in harness answers ``FIRST <session>`` to a task and ``SECOND <session>`` to a
follow-up. The relay of test_worker_notice_recovery stands between Client and Server: a
swallowed request never reaches the Server, and nobody hears of it. Every count of what the
lead got is exact. There is no code for the contract yet, so the cases that need the saved
answer fail today; the counts say why.
"""

from __future__ import annotations

import os
import re
import signal
import time

import pytest
from test_worker_client_loss import held, mention, messages, turns, wait_until
from test_worker_client_loss import lab as _lab_fixture
from test_worker_notice_recovery import client as worker_client
from test_worker_notice_recovery import relay as _relay_fixture

lab = _lab_fixture
relay = _relay_fixture  # the fixture that moves the Server behind a relay
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def key(task) -> str:
    return f"worker-{task['task_id']}"


def swallow_answers(relay):
    """Make the relay lose the next worker answer; the Server never receives it. Set before
    the task exists, because the answer follows the task within a second."""
    relay.swallow = re.compile(rb'"client_message_id": ?"worker-')


def worker_of(lab, task) -> str:
    """The member that works on the task; the task row names it once the worker has joined."""
    def member():
        row = lab.call("get_task", task_id=task["task_id"])
        return row["participant_member_ids"][0] if row["participant_member_ids"] else None
    wait_until(lambda: member())
    return member()


def texts(lab, worker) -> dict[str, str]:
    """Every message the worker put in the room, by key; each key exactly once."""
    rows = [m for m in messages(lab) if m["sender_member_id"] == worker]
    keys = [m["client_message_id"] for m in rows]
    assert len(keys) == len(set(keys)), "a key was sent twice"
    return {m["client_message_id"]: m["text"] for m in rows}


def notice_keys(lab, task, worker) -> list[str]:
    """The keys under which the task's interruption was reported."""
    text = f"the worker for task #{task['task_number']} was interrupted"
    return sorted(k for k, t in texts(lab, worker).items() if text in t)


import subprocess
import sys
from contextlib import contextmanager

from test_worker_client_loss import client_is_ready

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH


@contextmanager
def plain_client(lab, name, **_):
    """The owner's Client without the worker option; it takes the same calls."""
    log = lab.root / f"{name}.log"
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_until(lambda: client_is_ready(lab.dev.socket_path))
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def kill(proc):
    assert proc.poll() is None
    proc.kill()
    assert proc.wait(timeout=2) == -signal.SIGKILL


def a_task(lab, home) -> dict:
    (home / "hold").write_text("0")  # answers come at once
    return lab.create("dsh")


def second_answer(lab, worker, home, expected_turns):
    mention(lab, worker, "next")
    wait_until(lambda: any("SECOND" in m["text"] and m["sender_member_id"] == worker for m in messages(lab)), 60)
    assert turns(home) == expected_turns


# --- 1. Killed while it sends a finished answer ----------------------------------------------------


def test_the_answer_the_server_never_received_is_delivered_once_after_a_restart(lab, relay):
    home = lab.root / "dsh"
    swallow_answers(relay)
    with worker_client(lab, "before") as proc:
        task = a_task(lab, home)
        worker = worker_of(lab, task)
        relay.swallowed.wait(30)
        assert key(task) not in texts(lab, worker)
        kill(proc)
    with worker_client(lab, "after", impatient=True) as proc:
        wait_until(lambda: key(task) in texts(lab, worker), 45)
        assert list(texts(lab, worker)) == [key(task)], texts(lab, worker)
        assert "FIRST" in texts(lab, worker)[key(task)]
        assert notice_keys(lab, task, worker) == [], "an interruption was reported for a finished answer"
        second_answer(lab, worker, home, 3)  # probe, first turn, follow-up


def test_the_answer_the_server_had_received_is_not_sent_again(lab, relay):
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task = a_task(lab, home)
        worker = worker_of(lab, task)
        wait_until(lambda: key(task) in texts(lab, worker))
        before = texts(lab, worker)
        kill(proc)  # the Server has it; whether the Client settled it is not the point
    with worker_client(lab, "after", impatient=True) as proc:
        time.sleep(3)
        assert texts(lab, worker) == before, "something more was sent"
        assert notice_keys(lab, task, worker) == []
        second_answer(lab, worker, home, 3)  # probe, first turn, follow-up


def test_a_broken_connection_while_sending_is_recovered_without_a_restart(lab, relay):
    home = lab.root / "dsh"
    swallow_answers(relay)
    with worker_client(lab, "before", impatient=True) as proc:
        task = a_task(lab, home)
        worker = worker_of(lab, task)
        relay.swallowed.wait(30)
        relay.end_streams()  # the connection breaks; the Client keeps running
        wait_until(lambda: key(task) in texts(lab, worker), 45)
        assert proc.poll() is None
        assert list(texts(lab, worker)) == [key(task)]
        assert notice_keys(lab, task, worker) == []
        second_answer(lab, worker, home, 3)  # probe, first turn, follow-up


# --- 3. Killed before the answer is finished --------------------------------------------------------


def test_killed_before_the_answer_is_finished_only_the_notice_goes_out(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with worker_client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        kill(proc)
    with worker_client(lab, "after", impatient=True) as proc:
        worker = worker_of(lab, task)
        wait_until(lambda: notice_keys(lab, task, worker), 60)
        assert notice_keys(lab, task, worker) == [key(task)]
        assert "FIRST" not in str(texts(lab, worker))
        assert turns(home) == 2


# --- 4. Reasons for which nothing may be sent any more ---------------------------------------------


@pytest.mark.parametrize(
    "reason", ["newer_attempt", "task_closed", "room_closed", "permission_taken_back", "requester_left"]
)
def test_nothing_is_sent_once_the_answer_may_no_longer_go_out(lab, relay, reason):
    home = lab.root / "dsh"
    swallow_answers(relay)
    with worker_client(lab, "before") as proc:
        task = a_task(lab, home)
        worker = worker_of(lab, task)
        relay.swallowed.wait(30)
        if reason == "newer_attempt":
            mention(lab, worker, "newer")
            wait_until(lambda: any(m["client_message_id"] == "newer" for m in messages(lab)))
        elif reason == "task_closed":
            lab.call("finish_task", task_id=task["task_id"])
        elif reason == "room_closed":
            lab.call("archive_room")  # the lead's room; room_call adds its id
        elif reason == "permission_taken_back":
            lab.policy.rename(lab.root / "taken-back")
            wait_until(lambda: '"revoked"' in (lab.root / "before.log").read_text())
        else:
            lab.call("leave_room", client_request_id="requester-left")
        kill(proc)
    # A taken-back permission leaves no policy file: the Client starts the normal way, without
    # the worker option, as its owner would start it after taking the permission back.
    # After the requester left, the worker part has no room to be ready for; the Client still
    # serves the owner, so the test waits for its socket only.
    options = {"ready": False} if reason == "requester_left" else {}
    restarter = plain_client if reason == "permission_taken_back" else worker_client
    with restarter(lab, "after", impatient=True, **options) as proc:
        if reason == "requester_left":
            lab.call("join_room", client_request_id="requester-back")
            lab.call("ack_board", version=lab.call("get_board")["version"])
        time.sleep(3)
        assert key(task) not in texts(lab, worker), "the withdrawn answer was sent"
        assert notice_keys(lab, task, worker) == [], "a withdrawal was reported as an interruption"
        log = (lab.root / "after.log").read_text()
        lines = [line for line in log.splitlines()
                 if f'"task_number": {task["task_number"]}' in line and "withdraw" in line.lower()]
        assert len(lines) == 1, lines  # one redacted line names the task and the reason
        assert "FIRST" not in log


# --- 5. Two restarts during an outage, then recovery ------------------------------------------------


def test_two_restarts_during_an_outage_then_recovery_deliver_the_answer_once(lab, relay):
    home = lab.root / "dsh"
    swallow_answers(relay)
    with worker_client(lab, "before") as proc:
        task = a_task(lab, home)
        worker = worker_of(lab, task)
        relay.swallowed.wait(30)
        kill(proc)
    relay.down()  # the outage
    for name in ("offline-1", "offline-2"):
        with worker_client(lab, name, ready=False):  # the Client starts and waits for the Server
            pass
    relay.up()
    with worker_client(lab, "after", impatient=True) as proc:
        wait_until(lambda: key(task) in texts(lab, worker), 45)
        assert list(texts(lab, worker)) == [key(task)]
        second_answer(lab, worker, home, 3)  # probe, first turn, follow-up


# --- 6. The text in no recovery surface ------------------------------------------------------------


def test_the_answer_text_is_in_no_log_or_on_stderr(lab, relay):
    home = lab.root / "dsh"
    swallow_answers(relay)
    with worker_client(lab, "before", impatient=True):
        task = a_task(lab, home)
        worker = worker_of(lab, task)
        relay.swallowed.wait(30)
        relay.end_streams()
        wait_until(lambda: key(task) in texts(lab, worker), 45)
        session = texts(lab, worker)[key(task)].split(" ", 1)[1]
        for path in lab.root.glob("*.log"):
            content = path.read_text(errors="replace")
            assert session not in content, path.name
            assert "FIRST" not in content, path.name
