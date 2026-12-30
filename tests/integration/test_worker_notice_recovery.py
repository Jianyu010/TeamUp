"""What the lead hears about an interrupted turn when the journal or the Server is in the way.

docs/modules/managed-workers.md, "When the Client ends", and the decisions on #970. The Client,
the Server and the journal are real. A relay in front of the Server loses connections, requests
and answers, and only the native CLI is a stand-in. The plain cases are in
test_worker_client_loss.py.
"""

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

import pytest
from teamup_client.ipc import call
from test_loop import (
    available_port,
    client_is_ready,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_worker_client_loss import (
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
IDENTITY = ("pid", "pgid", "started")
# The columns of a journal from before the Client linked a process to its answer.
OLD_COLUMNS = {"task", "grant_id", "number", "kind", "session", "member", "epoch", "state", *IDENTITY}
# The supervisor waits 30 seconds before it tries again. Only its own long waits get shorter.
_IMPATIENT = """
import asyncio, sys
sleep = asyncio.sleep
def shorter(delay, *args, **kwargs):
    own = sys._getframe(1).f_code.co_filename.endswith("_workers.py")
    return sleep(1 if own and delay >= 10 else delay, *args, **kwargs)
asyncio.sleep = shorter
"""


class Relay:
    """Stands at the Server's address and passes everything on, except what a test takes away."""

    def __init__(self, port, server):
        self.port, self.server = port, server
        self.lock = threading.RLock()
        self.pairs, self.listener = set(), None
        self.lose = None  # "request" or "answer": what gets lost of each interruption notice.
        self.leave_after = None  # The Server goes away once it has answered this read.
        self.notices = 0  # How often a Client tried to send one.
        self.up()

    def up(self):
        with self.lock:
            self.listener = socket.create_server(("127.0.0.1", self.port))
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
            for pair in [pair for pair in self.pairs if pair is not keep]:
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
            for source, target, forward in ((near, far, self._request), (far, near, self._answer)):
                threading.Thread(target=self._pump, args=(pair, state, source, target, forward), daemon=True).start()

    def _pump(self, pair, state, source, target, forward):
        try:
            while (data := source.recv(65536)) and forward(pair, state, target, data):
                pass
        except OSError:
            pass
        self._end(pair)

    def _request(self, pair, state, target, data):
        if NOTICE in data:
            self.notices += 1
            if self.lose == "request":
                return False
            state["lost"] = self.lose == "answer"
        if self.leave_after and self.leave_after.search(data):
            state["last"], self.leave_after = True, None
        target.sendall(data)
        return True

    def _answer(self, pair, state, target, data):
        if state["lost"]:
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
        target.sendall(data)
        return True


@pytest.fixture
def relay(lab):  # noqa: F811
    """The Server moves to another port, so the Client's address leads to the relay."""
    lab.server.terminate()
    lab.server.wait(timeout=5)
    port = available_port()
    with process("teamup_server.main", "server/src", ["--db", lab.db, "--port", port],
                 lab.root / "moved.log") as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        relay = Relay(lab.port, port)
        try:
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
def client(lab, name, *, impatient=False, ready=True):  # noqa: F811
    log, source = lab.root / f"{name}.log", CLIENT_PYTHONPATH
    if impatient:
        hook = lab.root / "impatient"
        hook.mkdir(exist_ok=True)
        (hook / "sitecustomize.py").write_text(_IMPATIENT)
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


def age(lab):  # noqa: F811
    """Give the journal the columns it had before the link existed."""
    with journal(lab) as db:
        for column in [row[1] for row in db.execute("PRAGMA table_info(launches)")]:
            if column not in OLD_COLUMNS:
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
    wait_until(lambda: launched_state(lab, task) == "active")
    assert "FIRST" in sent(lab, task)[f"worker-{task['task_id']}"]["text"]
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
    age(lab)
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


def test_an_old_mark_without_a_process_is_retired_in_silence(lab):  # noqa: F811
    dsh = lab.root / "dsh"
    with client(lab, "before"):
        task = answered(lab, dsh, "dsh")
        event = ask(lab, task, "one")
        wait_until(lambda: marks(lab, task)[event] == "sent")
    with journal(lab) as db:
        db.execute("UPDATE replies SET state='running' WHERE event=?", (event,))
        db.execute("UPDATE launches SET pid=NULL, pgid=NULL, started=NULL")
    age(lab)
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
            wait_until(lambda: relay.notices)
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
