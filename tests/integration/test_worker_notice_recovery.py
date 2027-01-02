"""What the lead hears about an interrupted turn when the journal or the Server is in the way.

docs/modules/managed-workers.md, "When the Client ends", and the decisions on #970. The Client,
the Server and the journal are real. A relay in front of the Server loses connections, requests
and answers, and only the native CLI is a stand-in. The plain cases are in
test_worker_client_loss.py.
"""

import asyncio
import errno
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, contextmanager

import pytest
from teamup_client.ipc import ClientError, call, review_worker_request, share_workers
from test_loop import (
    available_port,
    client_is_ready,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_worker_client_loss import (
    alive,
    assert_groups_stopped,
    held,
    journal,
    kill_client,
    lab,  # noqa: F401 - the fixture
    mention,
    messages,
    turns,
    wait_until,
)

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

NOTICE = b"was interrupted when its Client"
RETIRED = "running_without_process"
IDENTITY = ("pid", "pgid", "started")
# The column a journal has had since the Client linked a process to its answer.
LINK = "reply_event"
# The columns a journal has had since a notice goes only to the origin of its entry.
ORIGIN = ("install_id", "room_id", "lead_id")
# The supervisor waits 30 seconds before it tries again. Only its own long waits get shorter.
_IMPATIENT = """
import asyncio, sys
sleep = asyncio.sleep
def shorter(delay, *args, **kwargs):
    own = sys._getframe(1).f_code.co_filename.endswith("_workers.py")
    return sleep(1 if own and delay >= 10 else delay, *args, **kwargs)
asyncio.sleep = shorter
"""
# A Client that may not signal one group: its second check fails to stop that leftover group.
_REFUSE_STOP = """
import os, signal
_real = os.killpg
def killpg(pgid, sig):
    if sig == signal.SIGKILL and pgid == {pgid}:
        raise PermissionError(1, "Operation not permitted")
    return _real(pgid, sig)
os.killpg = killpg
"""

_STREAM = re.compile(rb"^GET \S*/events[ ?]")


def _pieces(source):
    while data := source.recv(65536):
        yield data


def _requests(source):
    """Whole requests, however the network cuts them up. The Client gives every body a length."""
    data = b""
    for piece in _pieces(source):
        data += piece
        while (end := data.find(b"\r\n\r\n") + 4) > 3:
            length = re.search(rb"\r\ncontent-length: *(\d+)", data[:end], re.IGNORECASE)
            end += int(length[1]) if length else 0
            if len(data) < end:
                break
            yield data[:end]
            data = data[end:]


def _listen(port, patience=5):
    """A listening socket on the port of something that has just stopped there.

    A free port of this range is also given to outgoing connections, so one that was let go can
    be taken for a moment (#1085). A port that stays taken is still an error.
    """
    deadline = time.monotonic() + patience
    while True:
        try:
            # A Client start opens many connections at once; a backlog of 5 loses the excess.
            return socket.create_server(("127.0.0.1", port), backlog=128)
        except OSError as error:
            if error.errno != errno.EADDRINUSE or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


class Relay:
    """Stands at the Server's address and passes everything on, except what a test takes away."""

    def __init__(self, port, server):
        self.port, self.server = port, server
        self.lock = threading.RLock()
        self.pairs, self.listener = set(), None
        self.lose = None  # "request" or "answer": what gets lost of each interruption notice.
        self.leave_after = None  # The Server goes away once it has answered this read.
        self.keep_streams = False  # Open event streams outlive that; only new requests fail.
        self.streams = set()
        self.drop = None  # Reads that get no answer.
        self.refuse_once = None  # The next such read is refused.
        self.swallow = None  # The next request with this in it gets lost, and nobody hears of it.
        self.swallowed = threading.Event()
        self.spoil = None  # The next task that is read like this comes back without its title.
        self.spoiled = None  # The first line of that request.
        self.reads, self.dropped = [], 0  # The first line of each request that went through.
        self.notices = 0  # How often a Client tried to send one.
        self.lost = 0  # How often one, or its answer, really got lost.
        self.up()

    def up(self):
        with self.lock:
            self.listener = _listen(self.port)
            threading.Thread(target=self._accept, args=(self.listener,), daemon=True).start()

    def down(self, keep=None):
        with self.lock:
            if self.listener:
                # shutdown wakes the thread in accept; close alone leaves the port open.
                try:
                    self.listener.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.listener.close()
                self.listener = None
            kept = self.streams if self.keep_streams else set()
            for pair in [pair for pair in self.pairs if pair is not keep and pair not in kept]:
                self._end(pair)

    def end_streams(self):
        """The event streams break, and the Clients connect again."""
        with self.lock:
            for pair in self.streams & self.pairs:
                self._end(pair)

    def _end(self, pair):
        with self.lock:
            self.pairs.discard(pair)
        for side in pair:
            try:
                side.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _accept(self, listener):
        while True:
            try:
                near, _ = listener.accept()
            except OSError:
                return
            try:
                far = socket.create_connection(("127.0.0.1", self.server), timeout=5)
            except OSError:
                near.close()
                continue
            far.settimeout(None)
            pair, state = (near, far), {"lost": False, "last": False}
            with self.lock:
                if self.listener is not listener:
                    near.close()
                    far.close()
                    return
                self.pairs.add(pair)
            for source, target, read, forward in (
                (near, far, _requests, self._request), (far, near, _pieces, self._answer),
            ):
                threading.Thread(
                    target=self._pump, args=(pair, state, read(source), target, forward), daemon=True).start()

    def _pump(self, pair, state, source, target, forward):
        try:
            for data in source:
                if not forward(pair, state, target, data):
                    break
        except OSError:
            pass
        self._end(pair)

    def _request(self, pair, state, target, data):
        if NOTICE in data:
            lose = self.lose
            self.notices += 1
            if lose == "request":
                self.lost += 1
                return False
            state["lost"] = lose == "answer"
        if _STREAM.search(data):
            self.streams.add(pair)
        if self.swallow and self.swallow.search(data):
            self.swallow = None
            self.swallowed.set()
            return True
        if self.drop and self.drop.search(data):
            self.dropped += 1
            return False
        self.reads.append(data.split(b"\r\n", 1)[0])
        if self.refuse_once and self.refuse_once.search(data):
            self.refuse_once = None
            body = b'{"error":{"code":"forbidden","message":"Refused"}}'
            pair[0].sendall(b"HTTP/1.1 403 Forbidden\r\ncontent-type: application/json\r\n"
                            b"connection: close\r\ncontent-length: %d\r\n\r\n%s" % (len(body), body))
            return False
        if self.spoil and self.spoil.search(data):
            state["spoil"], self.spoil, self.spoiled = True, None, self.reads[-1]
        if self.leave_after and self.leave_after.search(data):
            state["last"], self.leave_after = True, None
        target.sendall(data)
        return True

    def _answer(self, pair, state, target, data):
        if state["lost"]:
            self.lost += 1
            return False
        if state["last"]:
            # Nobody is there any more before the Client has read this answer, and the header
            # keeps it from sending the next request on this connection.
            self.down(keep=pair)
            target.sendall(data.replace(b"\r\n", b"\r\nconnection: close\r\n", 1))
            while not re.search(rb"\r\n\r\n.*\}\s*\Z", data, re.DOTALL):
                data += (more := pair[1].recv(65536))
                if not more:
                    break
                target.sendall(more)
            return False
        if state.get("spoil") and (title := re.search(rb'"title": ?"[^"]*"', data)):
            state["spoil"] = False
            # The same length, so that the header still fits.
            data = data.replace(title[0], b'"title":null'.ljust(len(title[0])), 1)
        target.sendall(data)
        return True


@pytest.fixture
def relay(lab):  # noqa: F811
    """The Server moves to another port, so the Client's address leads to the relay."""
    # The other port is picked while this one is still taken, and the relay takes this one as
    # soon as the Server has let it go: a free port of this range is given to outgoing
    # connections, and starting the Server on the other one takes long enough for that (#1085).
    port = available_port()
    lab.server.terminate()
    lab.server.wait(timeout=5)
    relay = Relay(lab.port, port)
    try:
        with process("teamup_server.main", "server/src", ["--db", lab.db, "--port", port],
                     lab.root / "moved.log") as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            yield relay
    finally:
        relay.down()


@pytest.fixture
def two(lab):  # noqa: F811
    """Two places: one for the interrupted task and one for a task that must not notice."""
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["dsh", "codex"])


@contextmanager
def client(lab, name, *, impatient=False, ready=True, refuse_stop=None):  # noqa: F811
    log, source = lab.root / f"{name}.log", CLIENT_PYTHONPATH
    if impatient:
        hook = lab.root / "impatient"
        hook.mkdir(exist_ok=True)
        (hook / "sitecustomize.py").write_text(_IMPATIENT)
        source = str(hook) + os.pathsep + source
    if refuse_stop is not None:
        hook = lab.root / f"{name}-hooks"
        hook.mkdir(exist_ok=True)
        (hook / "sitecustomize.py").write_text(_REFUSE_STOP.format(pgid=refuse_stop))
        source = str(hook) + os.pathsep + source
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": source}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            marker = {True: '"ready"', False: '"waiting"', None: ""}[ready]
            wait_for_start(lambda: client_is_ready(lab.dev.socket_path, child) and marker in log.read_text(), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def launched(lab, task):  # noqa: F811
    """The journal's whole entry for a task, whatever columns it has."""
    with journal(lab) as db:
        cursor = db.execute("SELECT * FROM launches WHERE task=?", (task["task_id"],))
        return dict(zip([column[0] for column in cursor.description], cursor.fetchone(), strict=True))


def marks(lab, task):  # noqa: F811
    with journal(lab) as db:
        return dict(db.execute("SELECT event, state FROM replies WHERE task=?", (task["task_id"],)))


def age(lab, *without):  # noqa: F811
    """Take columns away from the journal, as a Client that did not write them left it."""
    with journal(lab) as db:
        for column in without:
            db.execute(f"ALTER TABLE launches DROP COLUMN {column}")


def sent(lab, task):  # noqa: F811
    """What the worker of a task wrote, by the key of each message."""
    member = launched(lab, task)["member"]
    rows = [m for m in messages(lab) if m["sender_member_id"] == member]
    assert len({m["client_message_id"] for m in rows}) == len(rows)
    return {m["client_message_id"]: m for m in rows}


def notice(task):
    return (f"TeamUp · the worker for task #{task['task_number']} was interrupted when its Client "
            "stopped. This answer will not come.")


def notices(lab, task):  # noqa: F811
    """The keys under which a task's interruption was reported, each with the exact text."""
    found = {key: m["text"] for key, m in sent(lab, task).items() if "interrupted" in m["text"]}
    assert set(found.values()) <= {notice(task)}
    return sorted(found)


def answered(lab, home, kind):  # noqa: F811
    """A task whose first answer is in the room."""
    (home / "hold").write_text("0")
    task = lab.create(kind)
    key = f"worker-{task['task_id']}"
    # The journal marks the worker active when it saves the finished answer, before anything
    # is sent (docs/modules/managed-workers.md, "A finished answer is delivered").
    wait_until(lambda: launched_state(lab, task) == "active" and key in sent(lab, task))
    assert "FIRST" in sent(lab, task)[key]["text"]
    return task


def launched_state(lab, task):  # noqa: F811
    with journal(lab) as db:
        return (db.execute("SELECT state FROM launches WHERE task=?", (task["task_id"],)).fetchone() or [None])[0]


def ask(lab, task, key):  # noqa: F811
    """A new mention for the worker; the event that its answer belongs to."""
    before = set(marks(lab, task))
    mention(lab, launched(lab, task)["member"], key)
    wait_until(lambda: set(marks(lab, task)) - before)
    (event,) = set(marks(lab, task)) - before
    return event


def hold_next(home):
    """Keep the CLI of the next turn running, and forget an earlier one."""
    for role in ("cli", "child"):
        (home / role).unlink(missing_ok=True)
        (home / f"{role}.ready").unlink(missing_ok=True)
    (home / "hold").write_text(str(turns(home) + 1))


def interrupted_answer(lab, home, task, key, proc=None):  # noqa: F811
    """Ask, wait until the CLI works on it, and kill the Client."""
    hold_next(home)
    event = ask(lab, task, key)
    held(home)
    if proc:
        kill_client(proc, [home])
    return event


def said(lab, name):  # noqa: F811
    """The supervisor's lines on stderr as (state, task number, reason)."""
    rows = [json.loads(line) for line in (lab.root / f"{name}.log").read_text().splitlines()
            if '"worker_supervisor"' in line]
    return [(row["worker_supervisor"], row.get("task_number"), row.get("reason")) for row in rows]


def assert_redacted(lab, name, *values):  # noqa: F811
    log = (lab.root / f"{name}.log").read_text()
    for value in (lab.root, lab.dev.binding_key, *values):
        assert str(value) not in log


def lose_client_and_keeper(proc, keeper):
    """End the Client and one keeper before either can clean up: that turn's group is left running."""
    os.kill(keeper, signal.SIGSTOP)
    try:
        proc.kill()
        proc.wait(timeout=2)
    finally:
        os.kill(keeper, signal.SIGKILL)


def assert_no_notice_while(lab, seconds, *tasks):  # noqa: F811
    """No task's interruption is reported while this much time passes."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for task in tasks:
            assert notices(lab, task) == []
        time.sleep(0.02)


def assert_nothing_ran_again(lab, name, expected):  # noqa: F811
    """No turn started twice, and every place that was used is still used."""
    with journal(lab) as db:
        used = db.execute("SELECT count(*) FROM launches").fetchone()[0]
    assert used == len(expected)
    extra = lab.create("dsh")
    wait_until(lambda: ("duplicate_or_quota", extra["task_number"], None) in said(lab, name))
    assert {home.name: turns(home) for home in expected} == {home.name: n for home, n in expected.items()}


# --- A and B: marks that an older Client left ----------------------------------------------------


def test_several_old_marks_are_never_guessed_at(lab, two):  # noqa: F811
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        unclear = answered(lab, dsh, "dsh")
        first = ask(lab, unclear, "one")
        wait_until(lambda: f"wake-{first}" in sent(lab, unclear))
        (codex / "hold").write_text("2")
        clear = lab.create("codex")
        held(codex)
        second = interrupted_answer(lab, dsh, unclear, "two")
        kill_client(proc, [dsh, codex])
    pid = launched(lab, unclear)["pid"]
    assert pid
    with journal(lab) as db:
        db.execute("UPDATE replies SET state='running' WHERE event=?", (first,))
    age(lab, LINK)
    with client(lab, "after"):
        wait_until(lambda: notices(lab, clear) == [f"worker-{clear['task_id']}"])
        wait_until(lambda: "running" not in marks(lab, unclear).values())
        assert set(marks(lab, unclear)) == {first, second}
        assert launched(lab, unclear)["pid"] is None
        assert notices(lab, unclear) == []
        lines = [row for row in said(lab, "after") if "interrupt" in row[0] and row[1] != clear["task_number"]]
        assert len(lines) == 1, lines
        assert_redacted(lab, "after", pid)
        assert_nothing_ran_again(lab, "after", {dsh: 4, codex: 2})


def test_a_journal_from_before_the_ids_is_settled_in_silence(lab, two):  # noqa: F811
    """A journal from before a notice named the origin of its entry. Nobody is told, the
    group that can be proved is still stopped, and the entry is settled, so that the worker
    answers a new question."""
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        unclear = answered(lab, dsh, "dsh")
        first = ask(lab, unclear, "one")
        wait_until(lambda: f"wake-{first}" in sent(lab, unclear))
        (codex / "hold").write_text("2")
        clear = lab.create("codex")
        keeper = held(codex)
        second = interrupted_answer(lab, dsh, unclear, "two")
        lose_client_and_keeper(proc, keeper)
    assert_groups_stopped([dsh], time.monotonic() + 2)
    assert alive(codex / "cli") and alive(codex / "child")
    pid = launched(lab, unclear)["pid"]
    assert pid
    with journal(lab) as db:
        db.execute("UPDATE replies SET state='running' WHERE event=?", (first,))
    age(lab, LINK, *ORIGIN)
    with client(lab, "after"):
        # The process proof applies to every entry, also to one that gets no notice.
        wait_until(lambda: ("leftover_stopped", clear["task_number"], None) in said(lab, "after"))
        assert not alive(codex / "cli") and not alive(codex / "child")
        wait_until(lambda: "running" not in marks(lab, unclear).values())
        assert_no_notice_while(lab, 2, unclear, clear)
        assert set(marks(lab, unclear)) == {first, second}
        wait_until(lambda: launched(lab, unclear)["pid"] is None and launched(lab, clear)["pid"] is None)
        assert_redacted(lab, "after", pid)
        assert_nothing_ran_again(lab, "after", {dsh: 4, codex: 2})
        # The worker is no longer held: a new question gets its answer.
        following = ask(lab, unclear, "three")
        wait_until(lambda: f"wake-{following}" in sent(lab, unclear))
        assert turns(dsh) == 5


def test_a_group_that_could_not_be_stopped_keeps_its_record(lab):  # noqa: F811
    """An entry without the three IDs is settled only after its group was stopped. When the
    stop fails, the record and the mark stay, so that the next start can try again."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        hold_next(dsh)
        event = ask(lab, task, "one")
        keeper = held(dsh)
        lose_client_and_keeper(proc, keeper)
    assert alive(dsh / "cli") and alive(dsh / "child")
    record = launched(lab, task)
    assert record["pid"]
    age(lab, LINK, *ORIGIN)
    with client(lab, "after", refuse_stop=record["pgid"]):
        wait_until(lambda: ("leftover_stop_failed", task["task_number"], None) in said(lab, "after"))
        assert_no_notice_while(lab, 2, task)
        assert {field: launched(lab, task)[field] for field in IDENTITY} == {
            field: record[field] for field in IDENTITY}
        assert marks(lab, task) == {event: "running"}
        assert alive(dsh / "cli") and alive(dsh / "child")
    with client(lab, "again"):
        wait_until(lambda: ("leftover_stopped", task["task_number"], None) in said(lab, "again"))
        assert not alive(dsh / "cli") and not alive(dsh / "child")
        wait_until(lambda: "running" not in marks(lab, task).values())
        assert_no_notice_while(lab, 2, task)
        wait_until(lambda: launched(lab, task)["pid"] is None)
        assert_nothing_ran_again(lab, "again", {dsh: 3})
        following = ask(lab, task, "two")
        wait_until(lambda: f"wake-{following}" in sent(lab, task))
        assert turns(dsh) == 4


def test_an_old_mark_without_a_process_is_retired_in_silence(lab):  # noqa: F811
    """A mark from before the link existed, without a process. The IDs of the entry would
    allow a notice, so the missing process is the only reason for the silence."""
    dsh = lab.root / "dsh"
    with client(lab, "before"):
        task = answered(lab, dsh, "dsh")
        event = ask(lab, task, "one")
        wait_until(lambda: marks(lab, task)[event] == "sent")
    with journal(lab) as db:
        db.execute("UPDATE replies SET state='running' WHERE event=?", (event,))
        db.execute("UPDATE launches SET pid=NULL, pgid=NULL, started=NULL")
    age(lab, LINK)
    before = messages(lab_reader(lab))
    with client(lab, "after"):
        wait_until(lambda: marks(lab, task)[event] != "running")
        assert_nothing_ran_again(lab, "after", {dsh: 3})
        assert messages(lab) == before
        # The mark is out of the way: the next question gets its answer.
        following = ask(lab, task, "two")
        wait_until(lambda: f"wake-{following}" in sent(lab, task))
        assert turns(dsh) == 4


def lab_reader(lab):  # noqa: F811
    """The room as it is while no supervisor runs."""
    with lab.dev.daemon():
        page = lab.call("read_messages", limit=100)
    return type("Room", (), {"call": staticmethod(lambda *_args, **_params: page)})


# --- C and D: the notice has to wait -------------------------------------------------------------


def test_a_queued_answer_waits_for_the_notice_of_the_interrupted_one(lab, relay):  # noqa: F811
    """The Server comes back: the queued answer could start long before the next try."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        interrupted = interrupted_answer(lab, dsh, task, "one")
        queued = ask(lab, task, "two")
        assert marks(lab, task) == {interrupted: "running", queued: "queued"}
        kill_client(proc, [dsh])
    relay.down()
    with client(lab, "after", ready=False):
        time.sleep(1)  # The first try to send the notice fails, too.
        relay.up()
        wait_until(lambda: {f"wake-{interrupted}", f"wake-{queued}"} <= set(sent(lab, task)), 60)
        rows = sent(lab, task)
        assert notices(lab, task) == [f"wake-{interrupted}"]
        assert "SECOND" in rows[f"wake-{queued}"]["text"]
        assert rows[f"wake-{interrupted}"]["message_id"] < rows[f"wake-{queued}"]["message_id"]
        assert_nothing_ran_again(lab, "after", {dsh: 4})


def test_a_new_mention_waits_for_the_notice_and_other_tasks_go_on(lab, two, relay):  # noqa: F811
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        task, other = answered(lab, dsh, "dsh"), answered(lab, codex, "codex")
        interrupted = interrupted_answer(lab, dsh, task, "one", proc)
    relay.lose = "request"
    with client(lab, "after", impatient=True):
        wait_until(lambda: relay.notices)
        mention(lab, launched(lab, task)["member"], "two")
        going_on = ask(lab, other, "other")
        wait_until(lambda: f"wake-{going_on}" in sent(lab, other))
        tried = relay.notices
        wait_until(lambda: relay.notices > tried + 1)  # It's still being tried.
        assert turns(dsh) == 3, "the new answer started before the notice was settled"
        assert notices(lab, task) == []
        relay.lose = None
        wait_until(lambda: len(sent(lab, task)) == 3, 60)
        rows = sorted(sent(lab, task).values(), key=lambda m: m["message_id"])
        assert notices(lab, task) == [f"wake-{interrupted}"] == [rows[1]["client_message_id"]]
        assert "SECOND" in rows[2]["text"]
        assert_nothing_ran_again(lab, "after", {dsh: 4, codex: 3})


# --- F: the Server goes away at the worst moment -------------------------------------------------


@pytest.mark.parametrize("lost", ["connection", "request", "answer"])
@pytest.mark.parametrize("turn", ["first", "later"])
def test_a_notice_lost_on_its_way_arrives_exactly_once(lab, relay, turn, lost):  # noqa: F811
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        if turn == "first":
            (dsh / "hold").write_text("2")
            task = lab.create("dsh")
            held(dsh)
            key = f"worker-{task['task_id']}"
            kill_client(proc, [dsh])
        else:
            task = answered(lab, dsh, "dsh")
            key = f"wake-{interrupted_answer(lab, dsh, task, 'one', proc)}"
    ran = turns(dsh)
    if lost == "connection":
        # The Client has checked the task; then nobody answers when it wants to send.
        relay.leave_after = re.compile(rb"^GET \S*/tasks/" + task["task_id"].encode() + rb"[ ?]")
    else:
        relay.lose = lost
    # Without a Server the Client can't get ready, and it may be gone before that.
    with client(lab, "after", impatient=True, ready=None if lost == "connection" else True):
        if lost == "connection":
            wait_until(lambda: relay.listener is None)
            assert relay.notices == 0
            time.sleep(1.5)
            relay.up()
        else:
            wait_until(lambda: relay.lost)
            relay.lose = None
        wait_until(lambda: room(lab) and notices(lab, task) == [key], 40)
        mentioned = sent(lab, task)[key]["mention_member_id"]
        assert mentioned == lab.leader
        # Settled: the entry is free, and nothing more is sent.
        wait_until(lambda: launched(lab, task)["pid"] is None, 40)
        assert "running" not in marks(lab, task).values()
        tries = relay.notices
        time.sleep(2.5)
        assert relay.notices == tries and notices(lab, task) == [key]
        assert_nothing_ran_again(lab, "after", {dsh: ran})


# --- F, continued: the queue answers that the notice is blocked ----------------------------------

CAPABILITIES = re.compile(rb"^GET \S*/sync/capabilities[ ?]")
ROOMS = re.compile(rb"^GET \S*/rooms\?include_membership")
MEMBERSHIP = re.compile(rb"^GET \S*/membership-state[ ?]")
ONE_MESSAGE = re.compile(rb"^GET \S*/messages\?\S*limit=1[ &]")


def task_read(task):
    return re.compile(rb"^GET \S*/tasks/" + task["task_id"].encode() + rb"[ ?]")


def tries(relay, task):
    """How often the Client has checked the task and gone on to send the notice."""
    return sum(bool(task_read(task).match(line + b" ")) for line in relay.reads)


def waiting(lab):  # noqa: F811
    """How many messages the queue has stored and never sent."""
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".rooms.sqlite3")) as db:
        return db.execute("SELECT count(*) FROM room_commands WHERE attempts=0 AND receipt IS NULL "
                          "AND blocked=0 AND rejection IS NULL").fetchone()[0]


def given_up(lab, task):  # noqa: F811
    return [row for row in said(lab, "after") if row[:2] == ("interrupted_not_sent", task["task_number"])]


@contextmanager
def unsent(lab, relay, *, keep_streams=True):  # noqa: F811
    """A notice that is in the queue and never left: nobody listened when it was to be sent."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        key = f"wake-{interrupted_answer(lab, dsh, task, 'one', proc)}"
    relay.reads.clear()
    # The queue reads the rooms last, right before it sends.
    relay.leave_after, relay.keep_streams = ROOMS, keep_streams
    with client(lab, "after", impatient=True, ready=None):
        wait_until(lambda: relay.listener is None)
        wait_until(lambda: waiting(lab) == 1)
        assert relay.notices == 0
        yield task, key


def assert_next_answer(lab, task):  # noqa: F811
    """The task is free again: a new question gets its answer."""
    wait_until(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values())
    assert "running" not in marks(lab, task).values()
    following = ask(lab, task, f"two-{task['task_number']}")
    wait_until(lambda: marks(lab, task)[following] in ("sent", "blocked"))
    assert "SECOND" in sent(lab, task).get(f"wake-{following}", {"text": "no answer"})["text"]


def test_a_notice_blocked_by_a_short_outage_arrives_exactly_once(lab, relay):  # noqa: F811
    with unsent(lab, relay) as (task, key):
        before = tries(relay, task)
        relay.drop = CAPABILITIES  # The checks work again, but not yet the queue's own read.
        relay.up()
        # The second try begins once the first was blocked.
        wait_until(lambda: tries(relay, task) >= before + 2 or given_up(lab, task))
        relay.drop = None
        wait_until(lambda: notices(lab, task) == [key] or given_up(lab, task))
        assert notices(lab, task) == [key]
        assert sent(lab, task)[key]["mention_member_id"] == lab.leader
        assert_next_answer(lab, task)
        assert notices(lab, task) == [key] and relay.notices == 1
        assert given_up(lab, task) == []
        assert_nothing_ran_again(lab, "after", {lab.root / "dsh": 4})


def give_up(lab, relay, task):  # noqa: F811
    """The notice is blocked five times, then there is one line and no message."""
    before = tries(relay, task)
    relay.up()
    wait_until(lambda: given_up(lab, task), 30)
    assert tries(relay, task) == before + 5
    time.sleep(2.5)
    assert tries(relay, task) == before + 5, "it goes on after it gave up"
    assert len(given_up(lab, task)) == 1
    assert_redacted(lab, "after")
    assert notices(lab, task) == [] and relay.notices == 0


def test_a_notice_whose_membership_read_is_refused_once_is_delivered_afterwards(lab, relay):  # noqa: F811
    """A single refused membership read is temporary under #1001, not final: nothing is given
    up, and once the read works the notice is delivered once, without a reconnect."""
    with unsent(lab, relay) as (task, key):
        relay.refuse_once = MEMBERSHIP  # the queue keeps that read; everything else works
        relay.up()
        wait_until(lambda: notices(lab, task) == [key] or given_up(lab, task), 60)
        assert given_up(lab, task) == [], "a temporary refusal was counted as final"
        assert notices(lab, task) == [key] and relay.notices == 1
        assert sent(lab, task)[key]["mention_member_id"] == lab.leader
        if relay.listener is None:
            relay.up()  # the queue's room read let the relay go; the next question needs it back
        assert_next_answer(lab, task)
        assert notices(lab, task) == [key]
        assert_nothing_ran_again(lab, "after", {lab.root / "dsh": 4})


def test_a_notice_whose_capability_read_fails_more_than_five_times_is_not_given_up(lab, relay):  # noqa: F811
    """The decisive case of #1001 for the queue: the supervisor's checks work and only the
    queue's capability read fails, more than five times. An outage never counts toward the
    old limit; when the read works again the notice is delivered once, without a reconnect,
    and the next answer is accepted."""
    with unsent(lab, relay) as (task, key):
        relay.drop = CAPABILITIES  # the checks work again, but not yet the queue's own read
        relay.up()
        # Each failed capability read leaves one retry line on stderr; the relay sees none of them.
        def failed_reads():
            return sum(1 for row in said(lab, "after") if row[0] == "interrupted_retry" and row[1] == task["task_number"])

        wait_until(lambda: failed_reads() >= 6 or given_up(lab, task), 90)
        assert given_up(lab, task) == [], "an outage was counted toward the limit"
        assert failed_reads() >= 6
        relay.drop = None
        if relay.listener is None:
            relay.up()
        wait_until(lambda: notices(lab, task) == [key] or given_up(lab, task), 60)
        assert given_up(lab, task) == []
        assert notices(lab, task) == [key] and relay.notices == 1
        assert sent(lab, task)[key]["mention_member_id"] == lab.leader
        if relay.listener is None:
            relay.up()  # the queue's room read let the relay go; the next question needs it back
        assert_next_answer(lab, task)
        assert notices(lab, task) == [key]
        assert_nothing_ran_again(lab, "after", {lab.root / "dsh": 4})


@contextmanager
def plain_client(lab, name):  # noqa: F811
    """The owner's Client without the worker option: it serves the lead's calls and starts
    no worker, so a queued notice stays where it is."""
    log = lab.root / f"{name}.log"
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        def answers():
            try:
                return lab.call("get_board") is not None
            except ClientError:  # the killed Client's stale socket, or not up yet
                return False

        try:
            wait_until(answers)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def test_a_notice_refused_for_good_by_a_lost_scope_is_given_up_once(lab, relay):  # noqa: F811
    """A real final block: the worker's member is removed from the room while its notice is
    unsent. Then the notice is given up: one redacted line on stderr, no further try, nothing
    in the room, and the task is settled."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        key = f"wake-{interrupted_answer(lab, dsh, task, 'one', proc)}"
    worker = launched(lab, task)["member"]
    with closing(sqlite3.connect(lab.db)) as db:  # the Server's own record of the membership
        (membership_id,) = db.execute(
            "SELECT membership_id FROM room_members WHERE room_id=? AND member_id=?", (task["room_id"], worker)
        ).fetchone()
    # The lead removes the worker while the relay still stands: the scope is truly lost. A
    # plain owner Client serves the lead's calls; it has no supervisor, so nothing is sent yet.
    with plain_client(lab, "lead"):
        lab.call("remove_room_member", member_id=worker, membership_id=membership_id)
    # The relay stays up: with the member gone the queue never reaches the room read that
    # would make it let go, and the Client meets the final block on its next try.
    with client(lab, "after", impatient=True):  # its second check settles the turn
        wait_until(lambda: given_up(lab, task), 60)
        tries_before = tries(relay, task)
        time.sleep(3)
        assert len(given_up(lab, task)) == 1, "a final block is reported in one line"
        assert tries(relay, task) == tries_before, "the Client went on after the final block"
        assert notices(lab, task) == [] and relay.notices == 0
        assert_redacted(lab, "after")
        assert "running" not in marks(lab, task).values()
        assert sent(lab, task).get(key) is None


def test_a_full_outage_does_not_use_up_a_try(lab, relay):  # noqa: F811
    with unsent(lab, relay, keep_streams=False) as (task, key):
        # Without a Server, the checks fail before the queue is asked.
        time.sleep(8)  # More than five tries, one second apart.
        assert given_up(lab, task) == []
        relay.up()
        wait_until(lambda: room(lab) and (notices(lab, task) == [key] or given_up(lab, task)), 40)
        assert sent(lab, task)[key]["mention_member_id"] == lab.leader
        assert_next_answer(lab, task)
        assert notices(lab, task) == [key] and relay.notices == 1
        assert given_up(lab, task) == []
        assert_nothing_ran_again(lab, "after", {lab.root / "dsh": 4})


@pytest.mark.parametrize("then", ["back", "out_again"])
def test_other_errors_do_not_use_up_a_try(lab, relay, then):  # noqa: F811
    with unsent(lab, relay) as (task, key):
        before = tries(relay, task)
        relay.drop = CAPABILITIES
        relay.up()
        wait_until(lambda: tries(relay, task) >= before + 4 or given_up(lab, task), 30)
        assert not given_up(lab, task)
        # Four were blocked. Now the check before the send gets no answer either.
        relay.drop = re.compile(CAPABILITIES.pattern + b"|" + task_read(task).pattern)
        time.sleep(0.5)  # The fourth ends; the next one starts after a second.
        checks = relay.dropped
        wait_until(lambda: relay.dropped >= checks + 4 or given_up(lab, task), 30)
        assert not given_up(lab, task) and tries(relay, task) == before + 4
        if then == "back":
            relay.drop = None
            wait_until(lambda: notices(lab, task) == [key] or given_up(lab, task), 30)
            assert notices(lab, task) == [key]
            assert_next_answer(lab, task)
            assert relay.notices == 1 and given_up(lab, task) == []
        else:
            # Out again, more than five failed reads in all: an outage never counts toward the
            # old limit (#1001), so nothing is given up, and once the read works the notice is
            # delivered exactly once.
            relay.drop = CAPABILITIES
            wait_until(lambda: tries(relay, task) >= before + 6 or given_up(lab, task), 30)
            assert given_up(lab, task) == [] and notices(lab, task) == []
            relay.drop = None
            wait_until(lambda: notices(lab, task) == [key] or given_up(lab, task), 30)
            assert notices(lab, task) == [key] and given_up(lab, task) == []
            if relay.listener is None:
                relay.up()
            assert_next_answer(lab, task)
            assert relay.notices == 1


def test_a_notice_whose_result_cannot_be_read_counts_as_sent(lab, relay):  # noqa: F811
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        task = answered(lab, dsh, "dsh")
        key = f"wake-{interrupted_answer(lab, dsh, task, 'one', proc)}"
    relay.drop = ONE_MESSAGE  # The queue reads the message that it has just sent.
    with client(lab, "after", impatient=True):
        wait_until(lambda: launched(lab, task)["pid"] is None)
        time.sleep(2.5)  # Nothing more comes, neither a message nor a line.
        assert notices(lab, task) == [key]
        lines = [row for row in said(lab, "after")
                 if row[1] == task["task_number"] and row[0].startswith("interrupted")]
        assert lines and not any("not_sent" in str(row) for row in lines), lines
        assert_redacted(lab, "after")
        relay.drop = None
        assert_next_answer(lab, task)
        assert notices(lab, task) == [key] and relay.notices == 1
        assert_nothing_ran_again(lab, "after", {dsh: 4})


# --- One interrupted task must not harm another ---------------------------------------------------


@pytest.mark.parametrize("turn", ["first", "later"])
def test_a_client_killed_while_it_sends_an_answer_claims_nothing(lab, two, relay, turn):  # noqa: F811
    """The answer never reached the Server, and the Client can't know that. After the restart the
    Client sends the saved answer once and nothing in its place, and the other task is not harmed.
    The name is from before #1003, when such an answer was given up."""
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        other = answered(lab, codex, "codex")
        waiting_event = interrupted_answer(lab, codex, other, "other")
        text = rb'"text": ?"#\d+ '
        if turn == "first":
            (dsh / "hold").write_text("0")
            relay.swallow = re.compile(text + b"FIRST")
            task = lab.create("dsh")
            key = f"worker-{task['task_id']}"
        else:
            task = answered(lab, dsh, "dsh")
            relay.swallow = re.compile(text + b"SECOND")
            key = f"wake-{ask(lab, task, 'one')}"
        assert relay.swallowed.wait(15), "the answer was never sent"
        ran = turns(dsh)
        kill_client(proc, [dsh, codex])

    def reported():
        return [row[0] for row in said(lab, "after")
                if row[1] == task["task_number"] and row[0].startswith("interrupted")]

    with client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, other) == [f"wake-{waiting_event}"])
        wait_until(lambda: key in sent(lab, task) or reported())
        assert key in sent(lab, task), "the Client reported an interruption instead of sending the answer"
        assert ("FIRST" if turn == "first" else "SECOND") in sent(lab, task)[key]["text"]
        assert sent(lab, task)[key]["mention_member_id"] == lab.leader
        wait_until(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values())
        time.sleep(2.5)  # Nothing more comes, neither a message nor a line.
        assert notices(lab, task) == []
        assert relay.notices == 1
        assert reported() == []
        assert_redacted(lab, "after")
        assert_nothing_ran_again(lab, "after", {dsh: ran, codex: 3})


def test_an_unexpected_error_with_one_task_does_not_stop_the_others(lab, two, relay):  # noqa: F811
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        tasks = {dsh: answered(lab, dsh, "dsh"), codex: answered(lab, codex, "codex")}
        events = {home: interrupted_answer(lab, home, task, f"one-{home.name}") for home, task in tasks.items()}
        kill_client(proc, [dsh, codex])
    reads = {home: task_read(task) for home, task in tasks.items()}
    relay.spoil = re.compile(b"|".join(pattern.pattern for pattern in reads.values()))
    with client(lab, "after", impatient=True):
        wait_until(lambda: relay.spoiled)
        (first,) = [home for home, pattern in reads.items() if pattern.match(relay.spoiled + b" ")]
        (second,) = set(tasks) - {first}
        wait_until(lambda: notices(lab, tasks[second]) == [f"wake-{events[second]}"])
        assert_next_answer(lab, tasks[first])
        assert_next_answer(lab, tasks[second])
        assert notices(lab, tasks[first]) == [] and relay.notices == 1
        lines = [row for row in said(lab, "after")
                 if row[1] == tasks[first]["task_number"] and row[0].startswith("interrupted")]
        assert [line[0] for line in lines] == ["interrupted_error"], lines
        assert_redacted(lab, "after")
        assert_nothing_ran_again(lab, "after", {dsh: 4, codex: 4})


@pytest.mark.parametrize("table", ["launches", "replies"])
def test_a_task_that_cannot_be_settled_waits_for_the_next_start(lab, two, table):  # noqa: F811
    """The journal refuses one of the two writes that settle an interruption, for one task only."""
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        stuck, other = answered(lab, dsh, "dsh"), answered(lab, codex, "codex")
        interrupted = interrupted_answer(lab, dsh, stuck, "one")
        others = interrupted_answer(lab, codex, other, "other")
        kill_client(proc, [dsh, codex])
    with journal(lab) as db:
        settles = {"launches": "NEW.pid IS NULL", "replies": "NEW.state='blocked'"}[table]
        db.execute(f"CREATE TRIGGER refuse BEFORE UPDATE ON {table} WHEN OLD.task='{stuck['task_id']}' "
                   f"AND {settles} BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
    with client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, other) == [f"wake-{others}"])
        told = {task["task_id"]: sent(lab, task)[key]["message_id"]
                for task, key in ((stuck, f"wake-{interrupted}"), (other, f"wake-{others}"))}
        assert told[stuck["task_id"]] < told[other["task_id"]], "the task that is stuck has to come first"
        assert_next_answer(lab, other)
        queued = ask(lab, stuck, "queued")
        time.sleep(2.5)
        assert marks(lab, stuck)[queued] == "queued" and turns(dsh) == 3
        assert said(lab, "after").count(
            ("interrupted_settlement_failed", stuck["task_number"], "IntegrityError")) == 1
        assert notices(lab, stuck) == [f"wake-{interrupted}"]
        assert_redacted(lab, "after", "private-journal-value")
    with journal(lab) as db:
        db.execute("DROP TRIGGER refuse")
    with client(lab, "again", impatient=True):
        # The answer that had to wait comes now, and the lead isn't told a second time.
        wait_until(lambda: f"wake-{queued}" in sent(lab, stuck))
        assert "SECOND" in sent(lab, stuck)[f"wake-{queued}"]["text"]
        wait_until(lambda: launched(lab, stuck)["pid"] is None and "running" not in marks(lab, stuck).values())
        assert "running" not in marks(lab, stuck).values()
        assert notices(lab, stuck) == [f"wake-{interrupted}"]
        assert notices(lab, other) == [f"wake-{others}"]
        assert_nothing_ran_again(lab, "again", {dsh: 4, codex: 4})


def test_a_task_that_still_cannot_be_settled_does_not_stop_the_next_start(lab, two):  # noqa: F811
    """The answers of one task can't be written for two starts. The other task is interrupted before each."""
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        stuck, other = answered(lab, dsh, "dsh"), answered(lab, codex, "codex")
        interrupted = interrupted_answer(lab, dsh, stuck, "one")
        others = [interrupted_answer(lab, codex, other, "other")]
        kill_client(proc, [dsh, codex])
    with journal(lab) as db:
        db.execute(f"CREATE TRIGGER refuse BEFORE UPDATE ON replies WHEN OLD.task='{stuck['task_id']}' "
                   "AND NEW.state='blocked' BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
    failed = ("interrupted_settlement_failed", stuck["task_number"], "IntegrityError")
    with client(lab, "after", impatient=True) as proc:
        wait_until(lambda: failed in said(lab, "after"))
        assert_next_answer(lab, other)
        queued = ask(lab, stuck, "queued")
        others.append(interrupted_answer(lab, codex, other, "other again", proc))
    keys = sorted(f"wake-{event}" for event in others)
    ran = turns(codex)
    with client(lab, "again", impatient=True):
        wait_until(lambda: notices(lab, other) == keys)
        (codex / "hold").write_text("0")
        following = ask(lab, other, "following")
        wait_until(lambda: f"wake-{following}" in sent(lab, other))
        assert "SECOND" in sent(lab, other)[f"wake-{following}"]["text"]
        wait_until(lambda: failed in said(lab, "again"))
        time.sleep(2.5)
        assert said(lab, "again").count(failed) == 1
        assert marks(lab, stuck)[queued] == "queued" and turns(dsh) == 3
        assert notices(lab, stuck) == [f"wake-{interrupted}"]
        assert_redacted(lab, "again", "private-journal-value")
    with journal(lab) as db:
        db.execute("DROP TRIGGER refuse")
    with client(lab, "writable", impatient=True):
        # The answer that had to wait comes now, and the lead isn't told a second time.
        wait_until(lambda: f"wake-{queued}" in sent(lab, stuck))
        assert "SECOND" in sent(lab, stuck)[f"wake-{queued}"]["text"]
        wait_until(lambda: launched(lab, stuck)["pid"] is None and "running" not in marks(lab, stuck).values())
        assert "running" not in marks(lab, stuck).values()
        assert notices(lab, stuck) == [f"wake-{interrupted}"]
        assert notices(lab, other) == keys
        assert_nothing_ran_again(lab, "writable", {dsh: 4, codex: ran + 1})


def test_a_mark_without_a_process_that_cannot_be_retired_holds_up_only_its_task(lab, two, relay):  # noqa: F811
    """An older Client was killed after it took up an answer and before a process existed.

    Nobody can know whether that answer was sent, so the lead gets no message about it. A Client
    since #1057 writes `running` only together with the process, so the test writes the old mark.
    """
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        stuck, other = answered(lab, dsh, "dsh"), answered(lab, codex, "codex")
        others = interrupted_answer(lab, codex, other, "other")
        relay.swallow = task_read(stuck)  # The last thing the worker reads before it starts a process.
        stale = ask(lab, stuck, "stale")
        assert relay.swallowed.wait(15)
        kill_client(proc, [codex])
    with journal(lab) as db:
        db.execute("UPDATE replies SET state='running' WHERE event=?", (stale,))
    assert marks(lab, stuck) == {stale: "running"} and launched(lab, stuck)["pid"] is None
    with journal(lab) as db:
        db.execute(f"CREATE TRIGGER refuse BEFORE UPDATE ON replies WHEN OLD.task='{stuck['task_id']}' "
                   "AND NEW.state='blocked' BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
    with client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, other) == [f"wake-{others}"])
        assert_next_answer(lab, other)
        queued = ask(lab, stuck, "queued")
        time.sleep(2.5)
        assert marks(lab, stuck) == {stale: "running", queued: "queued"} and turns(dsh) == 2
        assert said(lab, "after").count(
            ("interrupted_settlement_failed", stuck["task_number"], "IntegrityError")) == 1
        assert_redacted(lab, "after", "private-journal-value")
    with journal(lab) as db:
        db.execute("DROP TRIGGER refuse")
    with client(lab, "writable", impatient=True):
        wait_until(lambda: f"wake-{queued}" in sent(lab, stuck))
        assert "SECOND" in sent(lab, stuck)[f"wake-{queued}"]["text"]
        wait_until(lambda: marks(lab, stuck) == {stale: "blocked", queued: "sent"})
        assert said(lab, "writable").count((RETIRED, stuck["task_number"], None)) == 1
        assert_no_notice_while(lab, 2, stuck)
        assert f"wake-{stale}" not in sent(lab, stuck)
        assert notices(lab, other) == [f"wake-{others}"]
        assert_nothing_ran_again(lab, "writable", {dsh: 3, codex: 4})


def room(lab):  # noqa: F811
    """Whether the lead can read the room; the Client may still be connecting again."""
    from teamup_client.ipc import ClientError

    try:
        return bool(messages(lab)) or True
    except ClientError:
        return False


# --- G: an entry that names no process -----------------------------------------------------------


@pytest.mark.parametrize("number", ["private-journal-value", 0, -1], ids=["text", "zero", "negative"])
def test_one_bad_entry_does_not_hold_up_the_good_ones(lab, two, number):  # noqa: F811
    dsh, codex = lab.root / "dsh", lab.root / "codex"
    with client(lab, "before") as proc:
        for home in (dsh, codex):
            (home / "hold").write_text("2")
        bad = lab.create("dsh")
        held(dsh)
        good = lab.create("codex")
        held(codex)
        kill_client(proc, [dsh, codex])
    with journal(lab) as db:
        db.execute("UPDATE launches SET pid=?, pgid=? WHERE task=?", (number, number, bad["task_id"]))
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
        env=minimal_env(home=lab.root), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with client(lab, "after") as proc:
            wait_until(lambda: notices(lab, good) == [f"worker-{good['task_id']}"])
            # The line about the bad entry may leave out its number, which could be as bad.
            states = [state for state, number, _ in said(lab, "after")
                      if number != good["task_number"] and state != "ready"]
            assert states, "nothing says that an entry was passed over"
            assert "leftover_stopped" not in states
            assert_redacted(lab, "after", "private-journal-value")
            assert_nothing_ran_again(lab, "after", {dsh: 2, codex: 2})
            assert bystander.poll() is None and proc.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=5)


# --- H: an older version ran in between ----------------------------------------------------------


def worker_call(lab, task, method, **params):  # noqa: F811
    """A call as the worker's member, through whatever Client is running."""
    key = json.loads(lab.dev.config_path.read_text())["installs"][0]["binding_key"]
    entry = launched(lab, task)
    return asyncio.run(call(lab.dev.socket_path, key, method, params, {"kind": entry["kind"], "id": entry["session"]}))


def put_back(lab, entry, states):  # noqa: F811
    with journal(lab) as db:
        columns = ", ".join(f"{column}=:{column}" for column in entry)
        db.execute(f"UPDATE launches SET {columns} WHERE task=:task", entry)
        for event, state in states.items():
            db.execute("INSERT OR REPLACE INTO replies VALUES (?, ?, ?)", (entry["task"], event, state))


def test_an_older_version_that_records_processes_ran_in_between(lab):  # noqa: F811
    """a2b4ad133d4fd4d5a58be19fc0028c91987290a7: it knows no link, and leaves A's mark and link."""
    dsh = lab.root / "dsh"
    with client(lab, "new") as proc:
        task = answered(lab, dsh, "dsh")
        a = interrupted_answer(lab, dsh, task, "a", proc)
    linked = launched(lab, task)
    with client(lab, "older") as proc:
        # The older version reports A as well, then B is interrupted.
        wait_until(lambda: notices(lab, task) == [f"wake-{a}"])
        wait_until(lambda: launched(lab, task)["pid"] is None)
        b = interrupted_answer(lab, dsh, task, "b", proc)
    current = launched(lab, task)
    assert current["pid"] and current["started"] != linked["started"]
    # It writes only the three fields of the process, and never retires A.
    put_back(lab, linked | {field: current[field] for field in IDENTITY}, {a: "running", b: "running"})
    with client(lab, "back"):
        wait_until(lambda: f"wake-{b}" in notices(lab, task))
        assert notices(lab, task) == sorted([f"wake-{a}", f"wake-{b}"])
        wait_until(lambda: "running" not in marks(lab, task).values())
        assert_nothing_ran_again(lab, "back", {dsh: 4})


def test_a_version_that_records_no_process_ran_in_between(lab):  # noqa: F811
    """92e962797aa23ab8c1146dd67a14540579dfc4ff: B leaves a mark, and A's entry is untouched."""
    dsh = lab.root / "dsh"
    with client(lab, "new") as proc:
        task = answered(lab, dsh, "dsh")
        a = interrupted_answer(lab, dsh, task, "a", proc)
    linked = launched(lab, task)
    lab.dev.socket_path.unlink()  # The killed Client left it, and it looks like a Client that is ready.
    with lab.dev.daemon():
        number = mention(lab, linked["member"], "b")["message_id"]
        rows = worker_call(lab, task, "notifications", after=a)["notifications"]
        (b,) = [row["event_id"] for row in rows if row.get("message_id") == number]
    put_back(lab, linked, {a: "running", b: "running"})
    with client(lab, "back"):
        wait_until(lambda: notices(lab, task))
        wait_until(lambda: "running" not in marks(lab, task).values())
        assert notices(lab, task) == [f"wake-{a}"]
        assert f"wake-{b}" not in sent(lab, task)
        about_a = {"ready", "interrupted_told", "leftover_unproven", "leftover_stopped"}
        states = [state for state, _, _ in said(lab, "back")]
        assert set(states) - about_a, f"nothing says that an answer was given up: {states}"
        assert_redacted(lab, "back", linked["pid"])
        assert_nothing_ran_again(lab, "back", {dsh: 3})


# --- a consent belongs to the grant it was given for -----------------------------------------------


# The trusted interactive session that approves a request: a second session of this Client.
RECEIVER = {"kind": "codex", "id": "test-agent"}


async def once(prompt):
    return "once"


async def dsh_only(prompt):
    return ["dsh"]


@contextmanager
def lead_daemon(lab):  # noqa: F811
    """The lead's own Client, for the calls that need one: registering a session, issuing a grant."""
    lab.dev.socket_path.unlink(missing_ok=True)
    with lab.dev.daemon():
        yield


def receiver_session(lab):  # noqa: F811
    """A second session of this Client, in the room: the receiver of an --ask or --on-join grant."""
    config = json.loads(lab.dev.config_path.read_text())
    key = secrets.token_urlsafe(32)
    config["bindings"].append({
        "harness_instance_id": "target", "session_key": RECEIVER["id"], "binding_key": key,
        "member_token": secrets.token_urlsafe(32), "harness": RECEIVER["kind"],
    })
    lab.dev.config_path.write_text(json.dumps(config))
    with lead_daemon(lab):
        room = asyncio.run(call(lab.dev.socket_path, lab.dev.binding_key, "list_rooms", {}))["rooms"][0]["room_id"]
        member = asyncio.run(call(lab.dev.socket_path, key, "register", {
            "name": "Receiver", "description": "Approves worker requests in this test."}))
        asyncio.run(call(lab.dev.socket_path, key, "join_room", {
            "room_id": room, "client_request_id": "join-receiver"}))
        board = asyncio.run(call(lab.dev.socket_path, key, "get_board", {"room_id": room}))
        asyncio.run(call(lab.dev.socket_path, key, "ack_board", {"room_id": room, "version": board["version"]}))
    return key, member["member_id"], room


def grant(lab, room, mode, quota):  # noqa: F811
    """A grant of this installation for the receiver, with --ask or --on-join and this quota."""
    lab.policy.unlink(missing_ok=True)
    subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "authorize",
         "--config", lab.dev.config_path, {"ask": "--ask", "on_join": "--on-join"}[mode],
         "--receiver", "target", RECEIVER["id"], "--install", "workers",
         "--room", room, "--workspace", lab.root / "workspace", "--quota", str(quota),
         "--homes", lab.root, "--allow", "dsh", "--output", lab.policy],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(lab.root / "bin")},
                        home=lab.dev.config_path.parent),
        stdout=subprocess.DEVNULL, timeout=30, check=True,
    )


def until_available(ask):
    """The receiver's answer, once the Client has a request to show."""
    deadline = time.monotonic() + 30
    while True:
        try:
            return ask()
        except ClientError as exc:
            assert exc.code == "unavailable", exc
            assert time.monotonic() < deadline, "the receiver was never asked"
            time.sleep(0.1)


def approved_interruption(lab, mode):  # noqa: F811
    """A first turn that the receiver approved and that the end of its Client interrupted."""
    key, member, room = receiver_session(lab)
    with lead_daemon(lab):
        grant(lab, room, mode, 1)
    dsh = lab.root / "dsh"
    (dsh / "hold").write_text("2")
    with client(lab, "before") as proc:
        if mode == "ask":
            task = lab.call("create_task", title=f"[ask:dsh@{member}] Review",
                            description="test task marker", client_task_id=secrets.token_hex(8))
            assert until_available(lambda: asyncio.run(review_worker_request(
                lab.dev.socket_path, key, RECEIVER, room, task["task_id"], once))) == {"state": "reserved"}
        else:
            assert until_available(lambda: asyncio.run(share_workers(
                lab.dev.socket_path, key, RECEIVER, room, dsh_only, automatic=False)))["state"] == "shared"
            (offer,) = lab.call("list_worker_offers")["offers"]
            task = lab.call("create_task", title=f"[auto:dsh@{offer['offer_id']}] Review",
                            description="test task marker", client_task_id=secrets.token_hex(8))
        held(dsh)
        kill_client(proc, [dsh])
    return task, room


def test_an_on_join_consent_of_the_same_grant_gives_one_notice(lab):  # noqa: F811
    """The consent the receiver gave for this grant still holds: the lead is told once."""
    task, _room = approved_interruption(lab, "on_join")
    dsh = lab.root / "dsh"
    pid = launched(lab, task)["pid"]
    assert pid
    with client(lab, "after"):
        wait_until(lambda: notices(lab, task) == [f"worker-{task['task_id']}"])
        assert sent(lab, task)[f"worker-{task['task_id']}"]["mention_member_id"] == lab.leader
        wait_until(lambda: launched(lab, task)["pid"] is None)
        assert turns(dsh) == 2
        assert_redacted(lab, "after", pid)


@pytest.mark.parametrize("mode", ["ask", "on_join"])
def test_a_consent_of_another_grant_gives_no_notice(lab, mode):  # noqa: F811
    """A consent is not carried over to another grant, also not for the notice. A new grant of
    the same installation, room and lead with another quota: nothing is sent, the entry is
    settled, and one redacted line is written to stderr."""
    task, room = approved_interruption(lab, mode)
    dsh = lab.root / "dsh"
    pid = launched(lab, task)["pid"]
    assert pid
    with lead_daemon(lab):
        grant(lab, room, mode, 2)
    with client(lab, "after"):
        wait_until(lambda: launched(lab, task)["pid"] is None)
        assert_no_notice_while(lab, 2, task)
        assert turns(dsh) == 2
        lines = [row for row in said(lab, "after") if "interrupt" in row[0]]
        assert len(lines) == 1, lines
        assert_redacted(lab, "after", pid)


@pytest.mark.parametrize("scope", ["once", str(uuid.UUID(int=1))], ids=["ask", "on_join"])
def test_a_direct_grant_tells_the_lead_whatever_an_older_consent_was(lab, scope):  # noqa: F811
    """A direct grant needs no consent, so an older --ask or --on-join grant of the entry
    doesn't silence the notice. No Client leaves this state today, because the titles of the
    tasks differ between the grants. The test writes the older grant into the journal."""
    dsh = lab.root / "dsh"
    (dsh / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        held(dsh)
        kill_client(proc, [dsh])
    entry = launched(lab, task)
    assert entry["pid"] and entry["lead_id"] == lab.leader
    with journal(lab) as db:
        db.execute("UPDATE launches SET grant_id='older-grant' WHERE task=?", (task["task_id"],))
        db.execute("CREATE TABLE IF NOT EXISTS worker_consents (task TEXT PRIMARY KEY, grant_id TEXT, "
                   "kind TEXT, requester TEXT, membership TEXT, scope TEXT)")
        db.execute("INSERT INTO worker_consents VALUES (?, 'older-grant', 'dsh', ?, ?, ?)",
                   (task["task_id"], lab.leader, str(uuid.UUID(int=2)), scope))
    key = f"worker-{task['task_id']}"
    for name in ("after", "again"):
        with client(lab, name):
            wait_until(lambda: launched(lab, task)["pid"] is None)
            assert notices(lab, task) == [key], "the lead was not told"
            assert sent(lab, task)[key]["mention_member_id"] == lab.leader
            time.sleep(2)  # A second notice would come in this time.
            assert notices(lab, task) == [key] and turns(dsh) == 2
            assert_redacted(lab, name, entry["pid"], "older-grant")


# --- The relay's port is not given up (#1085) ----------------------------------------------------


def taken(monkeypatch, seconds=None):
    """Something else that takes the old port in the instant between the Server and the relay.

    It keeps the port for that many seconds, or to the end of the test without a number.
    """
    real, takers = Relay, []

    def taking_the_old_port(port, server):
        taker = socket.socket()
        taker.bind(("127.0.0.1", port))
        takers.append(taker)
        if seconds:
            threading.Timer(seconds, taker.close).start()
        return real(port, server)

    monkeypatch.setattr(sys.modules[__name__], "Relay", taking_the_old_port)
    return takers


def test_the_relay_waits_for_a_port_that_is_taken_for_a_moment(lab, monkeypatch):  # noqa: F811
    """The port of a Server that has just stopped is free, and a free port of this range is given
    to outgoing connections. The relay takes it at once, and waits for one that is taken briefly."""
    taken(monkeypatch, 1)
    # The fixture itself, so that a failure in its setup is the result of this test.
    setup = relay.__wrapped__(lab)
    try:
        next(setup)
        assert tcp_is_ready(lab.port)
    finally:
        setup.close()


def test_the_relay_reports_a_port_that_stays_taken(lab, monkeypatch):  # noqa: F811
    takers = taken(monkeypatch)
    try:
        with pytest.raises(OSError, match="Address already in use"):
            next(relay.__wrapped__(lab))
    finally:
        for taker in takers:
            taker.close()
# --- A group that can't be stopped (#1143, F44) --------------------------------------------------
#
# While a group that is proven to be the Client's own can't be stopped, its process record, its
# reply link and its running mark all stay, the worker takes no new turn and the lead hears nothing.
# The next start tries again, and the start that settles the record sends the one notice. Neither
# the end of the Client nor a withdrawn policy clears such a record. The case of an older record,
# without the three IDs, is test_a_group_that_could_not_be_stopped_keeps_its_record. A process proof
# that can't be read is in test_worker_local_read_error.py.

# The stop goes through and is reported as failed: the system says that the group is gone, or only
# the process proof shows it afterwards.
_STOPPED_BUT = """
import os, signal, time
_real = os.killpg
def killpg(pgid, sig):
    _real(pgid, sig)
    if sig == signal.SIGKILL and pgid == {{pgid}}:
        time.sleep(1)
        raise {error}
os.killpg = killpg
"""


def leave_a_group(lab, turn):  # noqa: F811
    """A turn of a Client that is gone: its CLI still runs, and its record is complete."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        if turn == "first":
            (dsh / "hold").write_text("2")
            task, event = lab.create("dsh"), None
        else:
            task = answered(lab, dsh, "dsh")
            hold_next(dsh)
            event = ask(lab, task, "one")
        keeper = held(dsh)
        lose_client_and_keeper(proc, keeper)
    assert alive(dsh / "cli") and alive(dsh / "child")
    record = launched(lab, task)
    assert all(record[field] for field in (*IDENTITY, "install_id", "room_id", "lead_id", "member"))
    return task, event, record


def assert_kept(lab, task, event, record):  # noqa: F811
    now = launched(lab, task)
    for field in (*IDENTITY, LINK, "state"):
        assert now[field] == record[field], f"the record lost its {field}"
    if event is not None:
        assert marks(lab, task)[event] == "running"


def lines(lab, name, task, state):  # noqa: F811
    return said(lab, name).count((state, task["task_number"], None))


def assert_failed_start(lab, name, task, event, record, seconds=3):  # noqa: F811
    """One start whose stop fails: nothing is lost, and nobody hears of it."""
    wait_until(lambda: lines(lab, name, task, "leftover_stop_failed"))
    assert_no_notice_while(lab, seconds, task)
    assert_kept(lab, task, event, record)
    assert lines(lab, name, task, "leftover_stop_failed") == 1
    assert_redacted(lab, name, record["pid"])


def assert_one_notice(lab, task, event):  # noqa: F811
    key = f"wake-{event}" if event else f"worker-{task['task_id']}"
    wait_until(lambda: notices(lab, task))
    wait_until(lambda: launched(lab, task)["pid"] is None)
    time.sleep(1)
    assert notices(lab, task) == [key]
    assert launched(lab, task)[LINK] is None and "running" not in marks(lab, task).values()


def assert_gone(dsh):
    wait_until(lambda: not alive(dsh / "cli") and not alive(dsh / "child"), 5)


@pytest.mark.parametrize("turn", ["first", "later"])
def test_a_complete_record_is_kept_until_its_group_is_stopped(lab, turn):  # noqa: F811
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, turn)
    ran = turns(dsh)
    for name in ("after", "after-2"):
        with client(lab, name, refuse_stop=record["pgid"]):
            assert_failed_start(lab, name, task, event, record)
            assert alive(dsh / "cli") and alive(dsh / "child")
        # The ordinary end of the Client clears nothing either.
        assert_kept(lab, task, event, record)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_stopped"))
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
        assert_nothing_ran_again(lab, "again", {dsh: ran})
    with client(lab, "last"):
        assert_nothing_ran_again(lab, "last", {dsh: ran})
        assert len(notices(lab, task)) == 1


def test_a_worker_takes_no_new_turn_while_its_old_group_may_run(lab):  # noqa: F811
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "later")
    with client(lab, "after", refuse_stop=record["pgid"]):
        wait_until(lambda: lines(lab, "after", task, "leftover_stop_failed"))
        mention(lab, record["member"], "two")
        assert_failed_start(lab, "after", task, event, record, seconds=5)
        assert turns(dsh) == 3, "a turn started next to the old group"
        before = {*sent(lab, task), f"wake-{event}"}
    with client(lab, "again"):
        assert_gone(dsh)
        wait_until(lambda: notices(lab, task) == [f"wake-{event}"])
        # The question that waited is answered now, in one new turn with a record of its own.
        wait_until(lambda: set(sent(lab, task)) - before, 30)
        # The process record goes when the answer is saved, and the mark once it has arrived.
        wait_until(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values())
        assert notices(lab, task) == [f"wake-{event}"] and turns(dsh) == 4
        assert marks(lab, task)[event] == "blocked"
        following = ask(lab, task, "three")
        wait_until(lambda: f"wake-{following}" in sent(lab, task), 30)
        assert launched_state(lab, task) == "active"


@pytest.mark.parametrize("turn", ["first", "later"])
def test_a_group_that_ended_between_two_starts_is_settled_with_one_notice(lab, turn):  # noqa: F811
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, turn)
    ran = turns(dsh)
    with client(lab, "after", refuse_stop=record["pgid"]):
        assert_failed_start(lab, "after", task, event, record)
    (dsh / "stop").touch()
    assert_gone(dsh)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_unproven"))
        assert_one_notice(lab, task, event)
        assert_nothing_ran_again(lab, "again", {dsh: ran})


@pytest.mark.parametrize("error", ["ProcessLookupError(3, 'No such process')",
                                   "PermissionError(1, 'Operation not permitted')"],
                         ids=["the system says so", "the proof no longer holds"])
def test_a_group_that_is_gone_after_the_failed_stop_is_settled_in_the_same_start(lab, monkeypatch, error):  # noqa: F811
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "later")
    monkeypatch.setattr(sys.modules[__name__], "_REFUSE_STOP", _STOPPED_BUT.format(error=error))
    with client(lab, "after", refuse_stop=record["pgid"]):
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
        following = ask(lab, task, "two")
        wait_until(lambda: f"wake-{following}" in sent(lab, task))
        assert turns(dsh) == 4


@pytest.mark.parametrize("turn", ["first", "later", "later, and a question waits"])
def test_a_withdrawn_policy_does_not_clear_the_record(lab, turn):  # noqa: F811
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, turn)
    policy = lab.policy.read_bytes()
    with client(lab, "after", refuse_stop=record["pgid"]):
        wait_until(lambda: lines(lab, "after", task, "leftover_stop_failed"))
        if turn.endswith("waits"):
            mention(lab, record["member"], "two")
            time.sleep(1)
        lab.policy.unlink()
        wait_until(lambda: any(row[0] == "revoked" for row in said(lab, "after")))
        time.sleep(1)
        assert_kept(lab, task, event, record)
        before = {*sent(lab, task), f"wake-{event}"}
    assert_kept(lab, task, event, record)
    # The same permission is back: the next start still knows the group and stops it.
    lab.policy.touch(mode=0o600)
    lab.policy.write_bytes(policy)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_stopped"))
        assert_gone(dsh)
        if not turn.endswith("waits"):
            assert_one_notice(lab, task, event)
            return
        # The question that waited is answered now, in one new turn with a record of its own.
        wait_until(lambda: notices(lab, task) == [f"wake-{event}"])
        wait_until(lambda: set(sent(lab, task)) - before, 30)
        # The process record goes when the answer is saved, and the mark once it has arrived.
        wait_until(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values())
        assert notices(lab, task) == [f"wake-{event}"] and turns(dsh) == 4
        assert marks(lab, task)[event] == "blocked"
