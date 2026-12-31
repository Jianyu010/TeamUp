"""The Server gives no answer while a new worker registers and joins (#1062).

docs/modules/managed-workers.md, "The first task turn". Once the worker's session is approved, its
registration, joining the room, the Board and joining the task are the first checks of its first
turn: they wait like that turn (#1057), and each unanswered call is itself repeated. The Client,
the Server and the journal are real; the relay loses the answers, and only the native CLI is a
stand-in.
"""

import asyncio
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest
from teamup_client.ipc import call
from test_worker_client_loss import kill_client
from test_worker_client_loss import lab as _lab_fixture
from test_worker_early_mentions import from_workers, settled
from test_worker_early_mentions import limits as _limits_fixture
from test_worker_notice_recovery import (
    assert_redacted,
    client,
    journal,
    launched,
    launched_state,
    said,
    turns,
    wait_until,
)
from test_worker_notice_recovery import relay as _relay_fixture

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture
limits = _limits_fixture
relay = _relay_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

REGISTER = b"Local worker for task"
JOIN_ROOM, INVITE, BOARD, JOIN_TASK = (
    b'"join_room"', b'"invite"', b'"acknowledge_board"', b'"join_task"')


class Lost:
    """The Server carries these writes out, and the answer gets lost: once for each, in this order,
    or for ``every`` such write until ``on`` is switched off."""

    def __init__(self, relay, *writes, every=False):
        self.writes, self.every, self.on, self.count = list(writes), every, True, 0
        self.passed_on = relay._request
        relay._request = self.request

    def request(self, pair, state, target, data):
        if self.on and self.writes and data.startswith(b"POST") and self.writes[0] in data:
            self.count += 1
            state["lost"] = True
            if not self.every:
                self.writes.pop(0)
        return self.passed_on(pair, state, target, data)


def in_the_room(lab):
    with closing(sqlite3.connect(lab.db)) as db:
        return {member for (member,) in db.execute(
            "SELECT member_id FROM room_members WHERE room_id=? AND member_id!=?", (lab.room, lab.leader))}


def members(lab):
    with closing(sqlite3.connect(lab.db)) as db:
        return db.execute("SELECT count(*) FROM members WHERE member_id!=?", (lab.leader,)).fetchone()[0]


def launch(lab):
    dsh = lab.root / "dsh"
    (dsh / "hold").write_text("0")
    lab.others = members(lab)
    task = lab.create("dsh")
    lab.room = task["room_id"]
    return dsh, task


def assert_one_worker_answered(lab, name, dsh, task):
    """One member, one probe, one place in the budget and one answer, however often it was asked."""
    wait_until(lambda: launched_state(lab, task) in ("active", "blocked"), 40)
    assert launched_state(lab, task) == "active", said(lab, name)
    wait_until(lambda: from_workers(lab))
    settled(lab, name)
    time.sleep(2)  # A retry comes after a second here.
    answer, = from_workers(lab)
    assert "FIRST" in answer["text"] and answer["client_message_id"] == f"worker-{task['task_id']}"
    member = launched(lab, task)["member"]
    assert answer["sender_member_id"] == member
    assert lab.call("get_task", task_id=task["task_id"])["participant_member_ids"] == [member]
    assert members(lab) == lab.others + 1 and in_the_room(lab) == {member}
    assert turns(dsh) == 2, "the probe or the first turn ran again"
    with journal(lab) as db:
        assert db.execute("SELECT count(*) FROM launches").fetchone()[0] == 1


def assert_over(lab, name, dsh, task, room):
    """The launch has ended for good, and nothing follows."""
    settled(lab, name)
    time.sleep(2)
    assert launched_state(lab, task) == "blocked"
    assert turns(dsh) == 1, "only the probe has run"
    assert lab.call("read_messages", limit=100)["messages"] == room


def make_private(lab):
    """The lead's workers now belong to a private room, and the Client may invite them."""
    def lead(method, **params):
        return asyncio.run(call(lab.dev.socket_path, lab.dev.binding_key, method, params))

    with lab.dev.daemon():
        room = lead("create_room", name="Private workers", visibility="private", rules="Review only.")["room_id"]
        lead("ack_board", room_id=room, version=lead("get_board", room_id=room)["version"])
        lab.policy.unlink()
        subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "workers", "authorize",
             "--config", lab.dev.config_path, "--install", "workers", "--lead", "desktop", "test-agent",
             "--room", room, "--workspace", lab.root / "workspace", "--quota", "1",
             "--homes", lab.root, "--allow", "dsh", "--output", lab.policy, "--invite"],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(lab.root / "bin")},
                            home=lab.dev.config_path.parent),
            stdout=subprocess.DEVNULL, timeout=30, check=True,
        )
    lab.call = lambda method, **params: lead(method, room_id=room, **params)
    lab.create = lambda kind: lab.call(
        "create_task", title=f"[spawn:{kind}] Review", description="test task marker",
        client_task_id=secrets.token_hex(8))


@pytest.mark.parametrize("room", ["public", "private"])
def test_a_launch_survives_the_loss_of_every_answer(lab, relay, room):
    """In a private room the worker is refused, which it hears, and then invited and let in."""
    if room == "private":
        make_private(lab)
        writes = [REGISTER, INVITE, JOIN_ROOM, BOARD, JOIN_TASK]
    else:
        writes = [REGISTER, JOIN_ROOM, BOARD, JOIN_TASK]
    lost = Lost(relay, *writes)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert_one_worker_answered(lab, "client", dsh, task)
        assert lost.writes == [], "not every step was asked"


@pytest.mark.parametrize("step", [REGISTER, JOIN_TASK], ids=["register", "join the task"])
def test_the_next_client_finishes_a_launch_that_was_waiting(lab, relay, step):
    """The killed Client had asked, and nobody knows what became of it."""
    lost = Lost(relay, step, every=True)
    with client(lab, "client", impatient=True) as proc:
        dsh, task = launch(lab)
        wait_until(lambda: lost.count)
        time.sleep(0.5)
        kill_client(proc, [dsh])
    assert launched_state(lab, task) == "queued"
    lost.on = False
    with client(lab, "again", impatient=True):
        assert_one_worker_answered(lab, "again", dsh, task)


def assert_the_controller_said_so(lab, dsh, task):
    """The lead's own Client says it in the room. That wakes nobody, so stderr has the reason too."""
    wait_until(lambda: launched_state(lab, task) == "blocked", 40)
    wait_until(lambda: lab.call("read_messages", limit=100)["messages"], 30)
    room = lab.call("read_messages", limit=100)["messages"]
    assert [(row["sender_member_id"], row["client_message_id"]) for row in room] == [
        (lab.leader, f"worker-{task['task_id']}")]
    assert f"#{task['task_number']} " in room[0]["text"]
    assert any(row[1] == task["task_number"] and row[2] for row in said(lab, "client")), "no reason on stderr"
    assert_redacted(lab, "client")
    assert_over(lab, "client", dsh, task, room)
    assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
    return room


@pytest.mark.parametrize("step", [JOIN_ROOM, JOIN_TASK], ids=["join the room", "join the task"])
def test_a_worker_that_was_never_admitted_is_over_at_the_limit(lab, relay, limits, step):
    """What the Server shows is not enough: the open call holds back the worker's own message."""
    limits(wait=4, first=1)
    Lost(relay, step, every=True)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        room = assert_the_controller_said_so(lab, dsh, task)
    with client(lab, "again", impatient=True):
        assert_over(lab, "again", dsh, task, room)


def test_a_call_that_cannot_be_repeated_ends_the_launch(lab, relay):
    """A private room refuses the first join, and nobody hears that. The Client can't ask again
    under the same key, and it never takes silence for the refusal that permits an invitation."""
    make_private(lab)
    lost = Lost(relay, JOIN_ROOM)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert_the_controller_said_so(lab, dsh, task)
        assert lost.writes == [] and in_the_room(lab) == set()


@pytest.mark.parametrize(("room", "step"), [("public", JOIN_ROOM), ("private", BOARD)],
                         ids=["as it joins", "invited, before the Board"])
def test_a_member_removed_meanwhile_is_never_brought_back(lab, relay, room, step):
    if room == "private":
        make_private(lab)
    lost = Lost(relay, step, every=True)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        wait_until(lambda: lost.count and in_the_room(lab), 30)
        member, = in_the_room(lab)
        with closing(sqlite3.connect(lab.db)) as db:
            (membership,), = db.execute("SELECT membership_id FROM room_members WHERE room_id=? AND member_id=?",
                                        (lab.room, member))
        lab.call("remove_room_member", member_id=member, membership_id=membership)
        lost.on = False
        wait_until(lambda: launched_state(lab, task) == "blocked", 30)
        settled(lab, "client")
        time.sleep(2)
        assert in_the_room(lab) == set(), "the worker is back"
        assert turns(dsh) == 1 and from_workers(lab) == []
        assert_redacted(lab, "client")
    with client(lab, "again", impatient=True):
        settled(lab, "again")
        time.sleep(2)
        assert in_the_room(lab) == set() and turns(dsh) == 1


def test_a_finished_task_ends_a_waiting_launch(lab, relay):
    lost = Lost(relay, BOARD, every=True)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        wait_until(lambda: lost.count)
        lab.call("finish_task", task_id=task["task_id"])
        lost.on = False
        wait_until(lambda: launched_state(lab, task) == "blocked", 30)
        assert_over(lab, "client", dsh, task, [])
