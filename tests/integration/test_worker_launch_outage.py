"""The Server gives no answer while a new worker registers and joins (#1062).

docs/modules/managed-workers.md, "The first task turn". Once the worker's session is approved, its
registration, joining the room, the Board and joining the task are the first checks of its first
turn: they wait like that turn (#1057), and each unanswered call is itself repeated. The Client,
the Server and the journal are real; the relay loses the answers, keeps requests from the Server
and takes the Server away, and only the native CLI is a stand-in.
"""

import asyncio
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

import pytest
from teamup_client.ipc import call
from teamup_core.collaboration import Collaboration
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


class NeverArrived:
    """The Server never gets the first of these writes, in this order, or none of them with
    ``every``. The next time the Client asks for one, the relay waits until the test has looked
    at the Server, so that the first request can be shown to have left no trace."""

    def __init__(self, relay, *writes, every=False):
        self.writes, self.every = list(writes), every
        self.count = 0  # requests that never arrived
        self.again = threading.Event()  # the Client asks a second time
        self.looked = threading.Event()  # the test has seen the Server without the first request
        self.dropped, self.held = set(), set()
        self.passed_on = relay._request
        relay._request = self.request

    def request(self, pair, state, target, data):
        if data.startswith(b"POST"):
            for index, write in enumerate(self.writes):
                if write in data:
                    if self.every or index not in self.dropped:
                        self.dropped.add(index)
                        self.count += 1
                        return False
                    if index not in self.held:
                        self.held.add(index)
                        self.again.set()
                        self.looked.wait(30)
                    break
        return self.passed_on(pair, state, target, data)


class LostLater:
    """The Server carries this write out, and the answer gets lost, for every such request after
    the first ``skip``."""

    def __init__(self, relay, write, skip):
        self.write, self.skip, self.seen, self.count = write, skip, 0, 0
        self.passed_on = relay._request
        relay._request = self.request

    def request(self, pair, state, target, data):
        if data.startswith(b"POST") and self.write in data:
            self.seen += 1
            if self.seen > self.skip:
                self.count += 1
                state["lost"] = True
        return self.passed_on(pair, state, target, data)


class Kept:
    """Every request the Client makes, and the place of each one whose answer gets lost."""

    def __init__(self, relay):
        self.asked, self.unanswered = [], []
        self.passed_on = relay._request
        relay._request = self.request

    def request(self, pair, state, target, data):
        self.asked.append(data)
        result = self.passed_on(pair, state, target, data)
        if state.get("lost"):
            self.unanswered.append(len(self.asked) - 1)
        return result


class BoardChanges:
    """The lead publishes a new Board while the worker waits for the answer to its
    acknowledgement of the old one. The worker then reads the new Board and still has the old
    one acknowledged."""

    def __init__(self, relay):
        self.acknowledged = threading.Event()  # the worker is about to hear of its acknowledgement
        self.changed = threading.Event()  # the lead has published a new Board
        self.held = False
        self.passed_on_request, self.passed_on_answer = relay._request, relay._answer
        relay._request, relay._answer = self.request, self.answer

    def request(self, pair, state, target, data):
        if data.startswith(b"POST") and BOARD in data:
            state["board"] = True
        return self.passed_on_request(pair, state, target, data)

    def answer(self, pair, state, target, data):
        if state.pop("board", False) and not self.held:
            self.held = True
            self.acknowledged.set()
            self.changed.wait(30)
        return self.passed_on_answer(pair, state, target, data)


def the_same_call(first, again):
    """Whether ``again`` repeats ``first``: the same request line, the same credential and the
    same key, or, for a call that carries none, the same parameters."""
    def parts(request):
        head, _, body = request.partition(b"\r\n\r\n")
        line, *headers = head.split(b"\r\n")
        credential = next((header.partition(b":")[2].strip() for header in headers
                           if header.lower().startswith(b"authorization:")), b"")
        return line, credential, json.loads(body)

    line, credential, body = parts(first)
    other_line, other_credential, other = parts(again)
    if (line, credential, body["kind"]) != (other_line, other_credential, other["kind"]):
        return False
    key = body["parameters"].get("client_request_id")
    if key is not None:
        return key == other["parameters"].get("client_request_id")
    return body["parameters"] == other["parameters"]


def name_of(request):
    """A room command by its kind and key, without the private parts of the request."""
    body = json.loads(request.partition(b"\r\n\r\n")[2])
    return f"{body['kind']} {body['parameters'].get('client_request_id', '(no key)')}"


def in_the_room(lab):
    with closing(sqlite3.connect(lab.db)) as db:
        return {member for (member,) in db.execute(
            "SELECT member_id FROM room_members WHERE room_id=? AND member_id!=?", (lab.room, lab.leader))}


def members(lab):
    with closing(sqlite3.connect(lab.db)) as db:
        return db.execute("SELECT count(*) FROM members WHERE member_id!=?", (lab.leader,)).fetchone()[0]


def invitations(lab):
    with closing(sqlite3.connect(lab.db)) as db:
        return db.execute("SELECT issuer_member_id, invitee_member_id FROM room_invitations WHERE room_id=?",
                          (lab.room,)).fetchall()


def participants(lab, task):
    with closing(sqlite3.connect(lab.db)) as db:
        return db.execute("SELECT count(*) FROM task_participants WHERE task_id=?",
                          (task["task_id"],)).fetchone()[0]


def acknowledged(lab, member):
    with closing(sqlite3.connect(lab.db)) as db:
        row = db.execute("SELECT acked_board_version FROM room_members WHERE room_id=? AND member_id=?",
                         (lab.room, member)).fetchone()
    return row[0] if row else None


def could_not_launch(task):
    return f"TeamUp · the worker for task #{task['task_number']} could not launch. No answer will come."


def could_not_start(task):
    return f"TeamUp · the worker for task #{task['task_number']} could not start its first turn."


def restore_server(lab):
    """The Server comes back from a restore: its data generation is another one. The Server's own
    ``rotate-sync-generation`` refuses while it serves, so this is the same core call."""
    core = Collaboration(lab.db, {})
    core.rotate_server_generation()
    core.close()


def assert_no_trace(lab, task, write, member, private=False):
    """What the Server shows while the Client's second request is held: nothing of the first."""
    if write == REGISTER:
        assert members(lab) == lab.others, "the worker was enrolled by a request that never arrived"
    elif write in (JOIN_ROOM, INVITE):
        assert in_the_room(lab) == set() and (not private or invitations(lab) == []), \
            "the worker is in the room, or invited, by a request that never arrived"
    elif write == BOARD:
        assert acknowledged(lab, member) is None, \
            "the Board was acknowledged by a request that never arrived"
    else:
        assert participants(lab, task) == 0, \
            "the worker joined the task by a request that never arrived"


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


# --- The additions asked for after the review, and the case for a changed Board ----------------


def test_an_unanswered_call_is_repeated_as_itself(lab, relay):
    """With the same credential and the same keys, and exactly one invitation.

    Registration is left out: it carries no key and holds no place in the queue, and the Client
    answers it by reading the member back.
    """
    make_private(lab)
    kept = Kept(relay)
    lost = Lost(relay, REGISTER, INVITE, JOIN_ROOM, BOARD, JOIN_TASK)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert_one_worker_answered(lab, "client", dsh, task)
        assert lost.writes == [], "not every step was asked"
        assert len(kept.unanswered) == 5, "not every step lost its answer"
        for place in kept.unanswered:
            first = kept.asked[place]
            if b'"kind"' not in first:
                continue
            assert any(the_same_call(first, again) for again in kept.asked[place + 1:]
                       if b'"kind"' in again), \
                f"this call was not repeated as itself: {name_of(first)}"
        assert invitations(lab) == [(lab.leader, launched(lab, task)["member"])], \
            "not exactly one invitation"


def test_the_controller_reports_a_failure_in_the_words_of_the_contract(lab, relay, limits):
    """The sentence, word for word. The reason stays on stderr."""
    limits(wait=4, first=1)
    Lost(relay, JOIN_ROOM, every=True)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        room = assert_the_controller_said_so(lab, dsh, task)
        assert [row["text"] for row in room] == [could_not_launch(task)]


@pytest.mark.parametrize("write", [REGISTER, JOIN_ROOM, BOARD, JOIN_TASK],
                         ids=["register", "join the room", "the Board", "join the task"])
def test_a_request_that_never_reaches_the_server_is_asked_again(lab, relay, write):
    never = NeverArrived(relay, write)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert never.again.wait(30), "the Client did not ask again"
        try:
            assert_no_trace(lab, task, write, launched(lab, task)["member"])
        finally:
            never.looked.set()
        assert_one_worker_answered(lab, "client", dsh, task)


def test_an_invitation_that_never_reaches_the_server_is_asked_again(lab, relay):
    """The lead's invitation is asked again under the same key, and there is one invitation."""
    make_private(lab)
    never = NeverArrived(relay, INVITE)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert never.again.wait(30), "the Client did not ask again"
        try:
            assert_no_trace(lab, task, INVITE, launched(lab, task)["member"], private=True)
        finally:
            never.looked.set()
        assert_one_worker_answered(lab, "client", dsh, task)
        assert invitations(lab) == [(lab.leader, launched(lab, task)["member"])], \
            "not exactly one invitation"


def test_a_refused_join_that_never_reached_the_server_ends_the_launch(lab, relay):
    """The Client asks again, and the Server refuses for real. After an attempt whose outcome it
    does not know, the queue stops the join for good, and the launch ends at once like a worker
    that was never admitted. No invitation follows."""
    make_private(lab)
    never = NeverArrived(relay, JOIN_ROOM)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert never.again.wait(30), "the Client did not ask again"
        try:
            assert_no_trace(lab, task, JOIN_ROOM, launched(lab, task)["member"], private=True)
        finally:
            never.looked.set()
        room = assert_the_controller_said_so(lab, dsh, task)
        assert [row["text"] for row in room] == [could_not_launch(task)]
        assert in_the_room(lab) == set() and invitations(lab) == [], "an invitation followed"


def test_a_server_that_is_away_for_a_while_does_not_stop_the_launch(lab, relay, limits):
    """Reads fail too, and the Server is back before the limit: nobody has to do anything, and
    nothing happens twice. A disconnect pauses the clock, so the Server is away for longer than
    the limit itself."""
    limits(wait=6, first=1)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        wait_until(lambda: launched_state(lab, task) and launched(lab, task)["member"], 30)
        relay.down()
        time.sleep(9)
        assert launched_state(lab, task) == "queued", "the launch ended while the Server was away"
        assert in_the_room(lab) == set() and turns(dsh) == 1
        relay.up()
        assert_one_worker_answered(lab, "client", dsh, task)


def test_a_lost_task_join_under_a_changed_board_ends_the_launch_at_once(lab, relay):
    """Nobody refused the worker, and it can't be admitted: the controller says so at once. The
    limit is the real 30 minutes here, and the launch ends within seconds."""
    board = BoardChanges(relay)
    never = NeverArrived(relay, JOIN_TASK, every=True)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        assert board.acknowledged.wait(30), "the worker never acknowledged the Board"
        lab.call("publish_board", expected_version=lab.call("get_board")["version"], rules="New rules",
                 protocol="New protocol")
        lab.call("ack_board", version=lab.call("get_board")["version"])
        earlier = lab.call("read_messages", limit=100)["messages"]  # what the new Board wrote
        board.changed.set()
        wait_until(lambda: never.count, 30)
        wait_until(lambda: launched_state(lab, task) == "blocked", 40)
        wait_until(lambda: len(lab.call("read_messages", limit=100)["messages"]) > len(earlier), 30)
        room = lab.call("read_messages", limit=100)["messages"]
        assert room[:len(earlier)] == earlier
        assert [(row["sender_member_id"], row["client_message_id"], row["text"])
                for row in room[len(earlier):]] == [
            (lab.leader, f"worker-{task['task_id']}", could_not_launch(task))]
        assert any(row[1] == task["task_number"] and row[2] for row in said(lab, "client")), "no reason on stderr"
        assert_redacted(lab, "client")
        assert_over(lab, "client", dsh, task, room)
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"


def test_a_check_that_cannot_be_repeated_after_admission_keeps_the_worker(lab, relay):
    """The launch is active, the first turn stays closed, and the lead is told once."""
    lost = LostLater(relay, BOARD, skip=1)
    with client(lab, "client", impatient=True):
        dsh, task = launch(lab)
        wait_until(lambda: lost.count and participants(lab, task) == 1, 30)
        restore_server(lab)
        wait_until(lambda: launched_state(lab, task) in ("active", "blocked"), 30)
        assert launched_state(lab, task) == "active", said(lab, "client")
        wait_until(lambda: lab.call("read_messages", limit=100)["messages"], 30)
        room = lab.call("read_messages", limit=100)["messages"]
        member = launched(lab, task)["member"]
        assert [(row["sender_member_id"], row["client_message_id"], row["text"],
                 row["mention_member_id"]) for row in room] == [
            (member, f"worker-{task['task_id']}", could_not_start(task), lab.leader)]
        assert turns(dsh) == 1, "the first turn ran"
        settled(lab, "client")
        time.sleep(2)
        assert lab.call("read_messages", limit=100)["messages"] == room
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
    with client(lab, "again", impatient=True):
        settled(lab, "again")
        time.sleep(2)
        assert lab.call("read_messages", limit=100)["messages"] == room, "the lead was told twice"
        assert turns(dsh) == 1 and launched_state(lab, task) == "active"
