"""What the cases for a worker's finished answer share (#1003).

docs/modules/managed-workers.md, "A finished answer is delivered", and docs/modules/room-sync.md,
"Giving up a worker's answer". A relay in front of the Server reads every request. It counts what
a Client really sends, which the room can't show: a repeated or refused request leaves no message.
A test can also take the reply away, answer in the Server's place or act at the moment a request
arrives. The Client, the Server and both of the Client's databases are real. Only the worker's CLI
is a stand-in.

Nothing here names a table or a call of the implementation. The answer is found by its own text,
and the Client's own files are read as they are.
"""

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import SHUT_RDWR
from threading import RLock, Thread

import pytest
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError, call
from test_loop import (
    available_port,
    client_is_ready,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_worker_client_loss import journal, mention, messages, turns, wait_until
from test_worker_client_loss import lab as _lab  # noqa: F401 - the fixture behind lab
from test_worker_notice_recovery import _IMPATIENT, _listen, launched, marks, sent

from tests._env import minimal_env
from tests._old_release import V0_5_3, client_paths, unpack
from tests._source import CLIENT_PYTHONPATH

# --- Between the Client and the Server -----------------------------------------------------------


class Seen:
    """One request, and what became of it."""

    def __init__(self, handler, raw):
        self.method, self.path = handler.command, handler.path
        self.token = handler.headers.get("Authorization", "").removeprefix("Bearer ")
        self.raw = raw
        self.body = json.loads(raw) if raw else {}
        self.kind = self.body.get("kind")
        fields = self.body.get("parameters") or self.body
        self.key, self.text = fields.get("client_message_id"), fields.get("text") or ""
        self.board = fields.get("expected_board_version", fields.get("version"))
        self.operation = self.body.get("operation_id")
        self.status = self.error = self.reply = None

    @property
    def message(self):
        """A chat message, by the queue's route or by the direct one."""
        return self.method == "POST" and (
            self.kind == "send_message" or self.path.partition("?")[0].endswith("/messages"))

    @property
    def answer(self):
        """The text of a finished answer, whatever route and key it takes."""
        return self.message and ("FIRST" in self.text or "SECOND" in self.text)

    def reads(self, pattern):
        return self.method == "GET" and re.search(pattern + r"(?:\?|$)", self.path) is not None


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        relay = self.server.relay
        seen = Seen(self, self.rfile.read(int(self.headers.get("Content-Length", 0))))
        with relay.lock:
            relay.seen.append(seen)
            relay.open[self] = [self.connection]
            rule = next((rule for rule in relay.rules if rule[0](seen)), None)
            if rule and rule[2] is not None:
                rule[2] -= 1
                if not rule[2]:
                    relay.rules.remove(rule)
        try:
            (rule[1] if rule else forward)(self, seen)
        except (OSError, ValueError, HTTPException):
            pass  # One of the two sides has gone.
        finally:
            with relay.lock:
                relay.open.pop(self, None)
            self.close_connection = True

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

    def ask(self, seen):
        """The Server's response, not read yet."""
        upstream = HTTPConnection("127.0.0.1", self.server.relay.server, timeout=60)
        headers = {name: value for name, value in self.headers.items()
                   if name.lower() not in {"host", "connection", "content-length"}}
        upstream.request(self.command, self.path, seen.raw or None, headers)
        with self.server.relay.lock:
            self.server.relay.open.get(self, []).append(upstream.sock)
        return upstream, upstream.getresponse()

    def fetch(self, seen):
        """The Server's whole answer. The Client doesn't have it yet."""
        upstream, response = self.ask(seen)
        with closing(upstream):
            seen.reply, seen.status = json.loads(response.read() or b"{}"), response.status
        seen.error = seen.reply.get("error")
        return seen.reply

    def give(self, seen, status, body):
        seen.status, seen.reply, seen.error = status, body, body.get("error")
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def forward(handler, seen):
    if handler.command == "POST":
        body = handler.fetch(seen)
        handler.give(seen, seen.status, body)
        return
    upstream, response = handler.ask(seen)
    seen.status = response.status
    with closing(upstream):
        handler.send_response(response.status)
        for name, value in response.getheaders():
            if name.lower() not in {"connection", "transfer-encoding", "date", "server"}:
                handler.send_header(name, value)
        handler.end_headers()
        while chunk := response.read1(65536):
            handler.wfile.write(chunk)
            handler.wfile.flush()


def cut(handler, seen):
    """The Server never gets it, and the connection breaks."""


def swallow(handler, seen):
    """The Server never gets it, and nobody hears of it."""
    while handler.connection.recv(65536):
        pass


def lose_reply(handler, seen):
    """The Server gets it, and the connection breaks before the reply."""
    handler.fetch(seen)


def hold_reply(handler, seen):
    """The Server gets it, and its reply never comes."""
    handler.fetch(seen)
    swallow(handler, seen)


def refuse(code, status=409, reason=None):
    def act(handler, seen):
        error = {"code": code, "message": "Refused", **({"reason": reason} if reason else {})}
        handler.give(seen, status, {"error": error})
    return act


def first(step, act):
    """Do something at the moment the request arrives, then treat it like ``act``."""
    def both(handler, seen):
        step()
        act(handler, seen)
    return both


class Relay:
    def __init__(self, port, server, leader_token):
        self.port, self.server, self.leader = port, server, leader_token
        self.lock = RLock()
        self.seen, self.rules, self.open, self.http = [], [], {}, None
        self.up()

    def up(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler, bind_and_activate=False)
        self.http.socket.close()
        self.http.socket = _listen(self.port)
        self.http.daemon_threads, self.http.block_on_close, self.http.relay = True, False, self
        Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()

    def down(self, keep=None):
        """New connections are refused and open ones break, except the one of ``keep``."""
        if self.http:
            self.http.shutdown()
            self.http.server_close()
            self.http = None
        self.break_off(keep)

    def break_off(self, keep=None):
        """Every open connection breaks, also the event streams. The Client can connect again."""
        with self.lock:
            sides = [side for handler, pair in self.open.items() if handler is not keep for side in pair]
        for side in sides:
            try:
                side.shutdown(SHUT_RDWR)
            except (OSError, AttributeError):
                pass

    def on(self, match, act, times=1):
        rule = [match, act, times]
        with self.lock:
            self.rules.append(rule)
        return rule

    def clear(self):
        with self.lock:
            self.rules.clear()

    def now(self):
        return len(self.seen)

    def by_worker(self, seen):
        return bool(seen.token) and seen.token != self.leader

    def answers(self, since=0):
        return [seen for seen in self.seen[since:] if seen.answer]

    def said(self, since=0):
        """Every chat message a worker's member tried to send: answers and notices."""
        return [seen for seen in self.seen[since:] if seen.message and self.by_worker(seen)]

    def others(self, since=0):
        """The worker's messages that are no answer."""
        return [seen for seen in self.said(since) if not seen.answer]


class Server:
    """The Server behind the relay. It can stop and come back with the same data."""

    def __init__(self, lab, port):
        self.lab, self.port, self.running, self.starts = lab, port, None, 0
        self.start()

    def start(self):
        self.starts += 1
        self.running = process("teamup_server.main", "server/src", ["--db", self.lab.db, "--port", self.port],
                               self.lab.root / f"moved-{self.starts}.log")
        child = self.running.__enter__()
        wait_for_start(lambda: tcp_is_ready(self.port), child)

    def stop(self):
        if self.running:
            self.running.__exit__(None, None, None)
            self.running = None


# The CLI has its answer ready and waits, so that a test can prepare what happens to it.
_GATE = """
import time
if (home / "gate").exists() and (home / "gate").read_text() == str(len(path.read_text().splitlines()) - 1):
    (home / "waiting").touch()
    deadline = time.monotonic() + 60
    while (home / "gate").exists() and time.monotonic() < deadline:
        time.sleep(.01)
"""


@pytest.fixture
def lab(request):
    base = request.getfixturevalue("_lab")
    program = base.root / "harness"
    program.write_text(program.read_text().replace("def emit", _GATE + "\ndef emit"))
    for kind in ("dsh", "codex"):
        (base.root / kind / "hold").write_text("0")
    # The permission names the program as it was, so the changed one needs a new permission.
    with base.dev.daemon():
        base.policy.unlink()
        base.authorize(["dsh"])
    return base


@pytest.fixture
def relay(lab):
    # The other port is picked while this one is still taken, and the relay takes this one as
    # soon as the Server has let it go (#1085).
    port = available_port()
    lab.server.terminate()
    lab.server.wait(timeout=5)
    config = json.loads(lab.dev.config_path.read_text())
    line = Relay(lab.port, port, config["bindings"][0]["member_token"])
    server = None
    try:
        server = Server(lab, port)
        yield line
    finally:
        line.down()
        if server:
            server.stop()


# --- The two sides of the Server without the Client ----------------------------------------------


def request(relay, method, path, body=None, token=None):
    """The lead, or another member, reaches the Server from elsewhere."""
    with closing(HTTPConnection("127.0.0.1", relay.server, timeout=30)) as line:
        line.request(method, "/v1" + path, None if body is None else json.dumps(body),
                     {"Authorization": f"Bearer {token or relay.leader}", "Content-Type": "application/json"})
        response = line.getresponse()
        answer = json.loads(response.read() or b"{}")
    assert response.status < 300, (path, response.status, answer)
    return answer


def new_board(relay, task):
    """The lead publishes the next Board. The worker hasn't seen it."""
    room = f"/rooms/{task['room_id']}/board"
    board = request(relay, "GET", room)
    version = request(relay, "POST", room, {"version": board["version"], "rules": "Changed.",
                                            "protocol": board["protocol"]})["version"]
    request(relay, "GET", room)
    request(relay, "POST", room + "/ack", {"version": version})
    return version


SYSTEM = "00000000-0000-4000-8000-000000000000"


def spoken(lab):
    """What members said in the room, without the Server's own lines about the Board."""
    return [row for row in messages(lab) if row["sender_member_id"] != SYSTEM]


def messages_at(relay, task):
    """The room as the Server has it, without a Client."""
    return request(relay, "GET", f"/rooms/{task['room_id']}/messages?limit=100")["messages"]


def worker_token(lab, task):
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".notices.sqlite3")) as db:
        return db.execute("SELECT member_token FROM sessions WHERE session_key=?",
                          (launched(lab, task)["session"],)).fetchone()[0]


# --- Clients -------------------------------------------------------------------------------------


def _answering(lab):
    """The socket belongs to a Client that serves the lead's own binding."""
    try:
        asyncio.run(call(lab.dev.socket_path, lab.dev.binding_key, "binding_status", {}))
    except (OSError, ClientError, ValueError):
        return False
    return True


@contextmanager
def _serve(lab, name, args, source, ready):
    log = lab.root / f"{name}.log"
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path, *args],
            env=minimal_env({"PYTHONPATH": source}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_for_start(lambda: client_is_ready(lab.dev.socket_path, child) and ready(lab, log), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def _marker(marker):
    return lambda lab, log: marker in log.read_text(errors="replace")


def _impatient(lab, name):
    hook = lab.root / f"{name}-impatient"
    hook.mkdir(exist_ok=True)
    (hook / "sitecustomize.py").write_text(_IMPATIENT)
    return str(hook) + ":" + CLIENT_PYTHONPATH


def worker_client(lab, name, *, impatient=False, ready=True):
    """The owner's Client with the worker option. The supervisor's long waits take one second
    with ``impatient``; ``ready=False`` waits only for the socket, for a start without a Server."""
    source = _impatient(lab, name) if impatient else CLIENT_PYTHONPATH
    marker = {True: '"ready"', False: ""}[ready]
    return _serve(lab, name, ["--worker-policy", lab.policy], source, _marker(marker))


def plain_client(lab, name):
    """The owner's Client without the worker option."""
    return _serve(lab, name, [], CLIENT_PYTHONPATH, lambda lab, log: _answering(lab))


def older_client(lab, name, commit=V0_5_3):
    """A Client from before this work, with the same option and the same files."""
    release = lab.root / f"release-{commit[:8]}"
    if not release.exists():
        release.mkdir()
        unpack(commit, release)
    return _serve(lab, name, ["--worker-policy", lab.policy], ":".join(map(str, client_paths(release))),
                  _marker('"ready"'))


def kill(proc):
    """Like a crash: no cleanup of any kind."""
    assert proc.poll() is None
    proc.kill()
    proc.wait(timeout=5)


# --- What the Client keeps -----------------------------------------------------------------------


def _queue(lab):
    return closing(sqlite3.connect(str(lab.dev.socket_path) + ".rooms.sqlite3"))


def drafts(lab):
    """Every stored request that holds the text of an answer, as (operation, attempts)."""
    with _queue(lab) as db:
        return db.execute("SELECT operation_id, attempts FROM room_commands "
                          "WHERE request LIKE '%FIRST%' OR request LIKE '%SECOND%'").fetchall()


def save_a_lease_of_its_app(lab, task):
    """What a Client leaves behind when it ends after it took the worker's chat for an ordinary
    one. Clients before this repair did that, so their files can still hold it."""
    session = launched(lab, task)["session"]
    with closing(sqlite3.connect(f"{lab.dev.socket_path}.notices.sqlite3")) as db, db:
        ((install,),) = db.execute("SELECT harness_instance_id FROM sessions WHERE session_key=?", (session,)).fetchall()
        db.execute("INSERT OR REPLACE INTO session_leases VALUES (?, ?, 'dsh', ?)", (install, session, session))


def confirm(lab, seen):
    """The Server's receipt reaches the queue on another way than the caller's reply."""
    with open_room_store(lab.dev.socket_path) as store:
        store.save_command_receipt(seen.operation, seen.reply["receipt"])


def answer_text(lab, task, word):
    """What the stand-in CLI answers for this worker: a word and the worker's session."""
    return f"{word} {launched(lab, task)['session']}"


def held_in(lab, text):
    """Which of the Client's two private files still hold this text, byte for byte."""
    found = []
    for label, name in (("queue", "rooms"), ("journal", "workers")):
        base = Path(f"{lab.dev.socket_path}.{name}.sqlite3")
        for path in (base, base.with_name(base.name + "-wal"), base.with_name(base.name + "-journal")):
            if path.exists() and text.encode() in path.read_bytes():
                found.append(label)
                break
    return found


def assert_no_text_kept(lab, *tasks):
    """No copy of an answer in the queue or in the worker's journal.

    The Client empties its queue before it settles the journal, so the journal gets the same
    limited wait as the queue. A text that stays is still an error.
    """
    wait_for(lambda: drafts(lab) == [], "the queue still holds the text of an answer", 30)
    for task in tasks:
        for word in ("FIRST", "SECOND"):
            text = answer_text(lab, task, word)
            deadline = time.monotonic() + 30
            while held_in(lab, text) and time.monotonic() < deadline:
                time.sleep(0.02)
            kept = held_in(lab, text)
            assert kept == [], f"{kept} still holds the {word} answer of task #{task['task_number']}"


def tables(lab):
    with journal(lab) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _moved_back(db, table, rowid, column, value, now, seconds):
    """One column's new value if it is a time near now, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and abs(value - now) < 30 * 86400:
        return value - seconds
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        if abs(parsed.timestamp() - now) < 30 * 86400:
            return (parsed - timedelta(seconds=seconds)).isoformat()
    return None


def _make_older(db, word, seconds):
    """The journal's saved answer gets a time that lies ``seconds`` in the past.

    The table and its columns are the implementation's. The row is found by the answer's own
    text, and every value in it that is a time near now is moved back, so the seven days pass
    without waiting for them.
    """
    now, moved = time.time(), 0
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        columns = [row[1] for row in db.execute(f'PRAGMA table_info("{table}")')]
        try:
            rows = db.execute(f'SELECT rowid, * FROM "{table}"').fetchall()
        except sqlite3.OperationalError:  # a table without a rowid
            continue
        for rowid, *values in rows:
            if not any(isinstance(value, str) and word in value for value in values):
                continue
            for column, value in zip(columns, values, strict=True):
                older = _moved_back(db, table, rowid, column, value, now, seconds)
                if older is not None:
                    db.execute(f'UPDATE "{table}" SET "{column}"=? WHERE rowid=?', (older, rowid))
                    moved += 1
    assert moved, f"the journal holds no time for the saved {word} answer"


def make_older(lab, word, seconds):
    with journal(lab) as db:
        _make_older(db, word, seconds)


@contextmanager
def older_and_unwritable(lab, word, seconds):
    """The saved answer becomes older, and from then on the journal cannot be written."""
    with journal(lab) as db:
        _make_older(db, word, seconds)
        db.execute("BEGIN IMMEDIATE")
        yield


def key(task):
    return f"worker-{task['task_id']}"


def settled(lab, task):
    """The turn is over: nothing is left to recover, and the worker can take the next mention."""
    with journal(lab) as db:
        row = db.execute("SELECT state, pid FROM launches WHERE task=?", (task["task_id"],)).fetchone()
    return row == ("active", None) and "running" not in marks(lab, task).values()


# --- Turns ---------------------------------------------------------------------------------------


def finished(lab, kind="dsh"):
    """A task whose first answer is ready and waits at the gate. ``release`` lets it go."""
    home = lab.root / kind
    (home / "gate").write_text("2")
    task = lab.create(kind)
    wait_until(lambda: (home / "waiting").exists(), 30)
    return task


def release(lab, kind="dsh"):
    (lab.root / kind / "gate").unlink()


def later(lab, task, name, kind="dsh", timeout=30):
    """The same for the answer to a new mention. Returns its event."""
    home = lab.root / kind
    (home / "waiting").unlink(missing_ok=True)
    (home / "gate").write_text(str(turns(home) + 1))
    before = set(marks(lab, task))
    mention(lab, launched(lab, task)["member"], name)
    wait_until(lambda: (home / "waiting").exists(), timeout)
    (event,) = set(marks(lab, task)) - before
    return event


def pending_answer(lab, turn):
    """A task with an answer that waits at the gate: the first one, or one to a new mention.
    Returns the task, the key of the answer and the word its text starts with."""
    if turn == "first":
        task = finished(lab)
        return task, key(task), "FIRST"
    task = lab.create("dsh")
    wait_until(lambda: settled(lab, task), 30)
    event = later(lab, task, "one")
    return task, f"wake-{event}", "SECOND"


def after_board_ack(relay):
    """A match for the worker's read of the room's metadata after it acknowledged the Board.

    The acknowledgement reads the same metadata first, so the match follows the requests from the
    moment it is installed: the first read belongs to the acknowledgement, the one after that
    request is the answer's own.
    """
    state = {"acknowledged": False}

    def match(seen):
        if not relay.by_worker(seen):
            return False
        if seen.method == "POST" and (seen.kind == "acknowledge_board"
                                      or seen.path.partition("?")[0].endswith("/board/ack")):
            state["acknowledged"] = True
            return False
        return state["acknowledged"] and seen.reads(r"/rooms\?include_membership=\w+")
    return match


def unsent(lab, relay):
    """A finished answer that is saved and provably never left: nobody listened any more."""
    task = finished(lab)

    def leave(handler, seen):
        body = handler.fetch(seen)
        relay.down(keep=handler)
        handler.give(seen, seen.status, body)

    # The acknowledgement of the Board reads the room's metadata first; the answer's own read
    # of it comes after that request (docs/modules/managed-workers.md, "Send").
    relay.on(after_board_ack(relay), leave)
    release(lab)
    wait_for(lambda: relay.http is None and drafts(lab),
             "the Server was not taken away at the answer's own read of the room", 30)
    wait_for(lambda: [attempts for _, attempts in drafts(lab)] == [0],
             "the queue's draft of the answer was dispatched", 15)
    assert relay.answers() == []
    return task


def arrived(lab, task, name):
    """The lead can't read the room between a new Board and its own confirmation of it."""
    try:
        return name in sent(lab, task)
    except ClientError as exc:
        if exc.code not in ("board_ack_required", "board_read_required"):
            raise
        return False


def wait_for(predicate, what, timeout=30):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out: {what}"
        time.sleep(0.02)


def quiet(seconds=3):
    """Long enough for a second try: the supervisor's long waits take one second here."""
    time.sleep(seconds)


def lines_for(lab, task, name=None):
    """The lines on stderr that name this task by number, in one Client's log or in all of them."""
    logs = [lab.root / f"{name}.log"] if name else sorted(
        log for log in lab.root.glob("*.log") if not log.name.startswith(("server", "moved")))
    found = []
    for log in logs:
        if log.exists():
            found += [line for line in log.read_text(errors="replace").splitlines()
                      if re.search(rf"(?<!\d){task['task_number']}(?!\d)", line)]
    return found


def turn_reports(lab, task):
    """The lines with which a Client reported that a turn of this task failed or was interrupted."""
    found = []
    for log in lab.root.glob("*.log"):
        if log.name.startswith(("server", "moved")):
            continue
        for line in log.read_text(errors="replace").splitlines():
            if '"worker_supervisor"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            state = str(row.get("worker_supervisor"))
            if row.get("task_number") == task["task_number"] and (
                    state.startswith("interrupted") or state in ("reply_blocked", "blocked")):
                found.append(state)
    return found


def mark_log(lab, name):
    """How many lines a Client's log has now."""
    return len((lab.root / f"{name}.log").read_text(errors="replace").splitlines())


def answer_lines(lab, task, name, mark):
    """The lines a Client has written since ``mark`` that are about this task's answer.

    The contract does not name the line, so a line counts when its state is about the answer
    (``answer_discarded`` and the like). A line about anything else is none of a case's business.
    """
    found = []
    for line in (lab.root / f"{name}.log").read_text(errors="replace").splitlines()[mark:]:
        if '"worker_supervisor"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("task_number") == task["task_number"] and "answer" in str(row.get("worker_supervisor")):
            found.append(line)
    return found


def assert_one_operation(posts):
    """Every request was the stored one, unchanged."""
    assert posts, "the answer was never sent"
    assert len({seen.raw for seen in posts}) == 1, "a repeated request differs from the first one"


def sent_now(lab, task):
    """The worker's messages, also while the lead's own session still has a new Board to confirm."""
    deadline = time.monotonic() + 15
    while True:
        try:
            return sent(lab, task)
        except ClientError as exc:
            if exc.code not in ("board_ack_required", "board_read_required") or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def assert_delivered_once(lab, relay, task, name=None, word="FIRST"):
    """The room has the answer once under its key, and nothing was sent in its place."""
    name = name or key(task)
    wait_for(lambda: arrived(lab, task, name) or turn_reports(lab, task),
             f"the lead gets neither the answer {name} nor a word about task #{task['task_number']}", 45)
    rows = sent_now(lab, task)
    assert name in rows, f"the lead got {sorted(rows)} instead of the answer {name}"
    assert word in rows[name]["text"] and rows[name]["mention_member_id"] == lab.leader
    assert [row["text"] for row in rows.values() if word in row["text"]] == [rows[name]["text"]]
    assert relay.others() == [], "a notice was sent for a finished answer"


def given_up(task):
    return (f"TeamUp · the answer for task #{task['task_number']} may not have arrived. "
            "Ask again if you don't see it.")


def assert_given_up_once(lab, relay, task, name, *, absent=()):
    """The lead is told once, under the answer's own key, that the answer may not have arrived.
    ``absent`` names the keys of answers that must not be in the room."""
    wait_for(lambda: name in sent_now(lab, task) or turn_reports(lab, task),
             f"the lead is not told that the answer for task #{task['task_number']} may not have arrived", 45)
    rows = sent_now(lab, task)
    assert name in rows, f"the lead got {sorted(rows)} instead of {name}"
    assert rows[name]["text"] == given_up(task)
    assert rows[name]["mention_member_id"] == lab.leader
    assert [found for found in rows if found.startswith("answer-")] == [name]
    for gone in absent:
        assert gone not in rows, f"the answer {gone} is in the room"


def assert_next_answer(lab, relay, task, kind="dsh"):
    """One new mention, one new turn, one new answer."""
    home = lab.root / kind
    wait_for(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values(),
             "the worker is not free for the next mention", 30)
    ran, before = turns(home), set(marks(lab, task))
    mention(lab, launched(lab, task)["member"], f"next-{ran}")
    wait_for(lambda: set(marks(lab, task)) - before, "the next mention was not taken", 30)
    (event,) = set(marks(lab, task)) - before
    wait_for(lambda: f"wake-{event}" in sent(lab, task), "the next mention got no answer", 60)
    assert "SECOND" in sent(lab, task)[f"wake-{event}"]["text"]
    assert turns(home) == ran + 1


def assert_private(lab, *tasks):
    """No answer and no harness session in a Client's log or on its stderr."""
    secrets = [word for task in tasks for word in ("FIRST", "SECOND")] + [
        launched(lab, task)["session"] for task in tasks]
    for path in lab.root.glob("*.log"):
        if path.name.startswith(("server", "moved")):
            continue
        content = path.read_text(errors="replace")
        for secret in secrets:
            assert secret not in content, path.name
