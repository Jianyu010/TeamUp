"""What the cases for a worker's finished answer share (#1003).

A relay in front of the Server reads every request. It counts what a Client really sends, which
the room can't show: a repeated or refused request leaves no message. A test can also take the
reply away, answer in the Server's place or act at the moment a request arrives. The Client, the
Server and both of the Client's databases are real. Only the worker's CLI is a stand-in.
"""

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from test_worker_notice_recovery import launched, marks, sent

from tests._env import minimal_env
from tests._old_release import V0_5_3, client_paths, unpack
from tests._source import CLIENT_PYTHONPATH

LINE = "recovery_ended"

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
        self.http = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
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

    def confirmed_boards(self, since=0):
        return [seen.board for seen in self.seen[since:] if self.by_worker(seen) and seen.method == "POST"
                and (seen.kind == "acknowledge_board" or seen.path.endswith("/board/ack"))]

    def checked(self, task, since, until):
        """Whether the task was read between two requests: the turn is still current. The Server
        refuses this read to a worker that hasn't confirmed the Board, so its lead's may count."""
        return any(seen.reads(rf"/tasks/{task['task_id']}") for seen in self.seen[since:until])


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
    lab.server.terminate()
    lab.server.wait(timeout=5)
    port = available_port()
    server = Server(lab, port)
    config = json.loads(lab.dev.config_path.read_text())
    line = Relay(lab.port, port, config["bindings"][0]["member_token"])
    line.backend = server
    try:
        yield line
    finally:
        line.down()
        server.stop()


@pytest.fixture
def two(lab):
    """Two places: one for dsh and one for codex."""
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["dsh", "codex"])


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


def forget_receipts(lab):
    with closing(sqlite3.connect(lab.db)) as db, db:
        db.execute("DELETE FROM room_command_receipts")


def as_worker(lab, task, name, text, **more):
    """The worker's session sends something of its own through the Client."""
    install = json.loads(lab.dev.config_path.read_text())["installs"][0]["binding_key"]
    row = launched(lab, task)
    return asyncio.run(call(lab.dev.socket_path, install, "send_message", {
        "room_id": task["room_id"], "client_message_id": name, "text": text, **more,
    }, {"kind": row["kind"], "id": row["session"]}))


def worker_token(lab, task):
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".notices.sqlite3")) as db:
        return db.execute("SELECT member_token FROM sessions WHERE session_key=?",
                          (launched(lab, task)["session"],)).fetchone()[0]


# --- Clients -------------------------------------------------------------------------------------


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
            wait_for_start(lambda: client_is_ready(lab.dev.socket_path, child) and ready in log.read_text(), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def plain_client(lab, name):
    """The owner's Client without the worker option."""
    return _serve(lab, name, [], CLIENT_PYTHONPATH, "")


def older_client(lab, name):
    """The last release before this work, with the same option and the same files."""
    release = lab.root / "release"
    if not release.exists():
        release.mkdir()
        unpack(V0_5_3, release)
    return _serve(lab, name, ["--worker-policy", lab.policy], ":".join(map(str, client_paths(release))), '"ready"')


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


def operation(lab, identifier):
    with _queue(lab) as db:
        cursor = db.execute("SELECT * FROM room_commands WHERE operation_id=?", (identifier,))
        return dict(zip([column[0] for column in cursor.description], cursor.fetchone(), strict=True))


def copy(source, target):
    """All of one database, in place of all of another."""
    with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(target)) as new:
        old.backup(new)


@contextmanager
def unreadable(lab, identifier):
    """The queue's row for this operation is damaged, and whole again afterwards."""
    def write(value):
        with _queue(lab) as db, db:
            db.execute("UPDATE room_commands SET request_fingerprint=? WHERE operation_id=?", (value, identifier))

    whole = operation(lab, identifier)["request_fingerprint"]
    write("damaged")
    try:
        yield
    finally:
        write(whole)


def confirm(lab, seen):
    """The Server's receipt reaches the queue on another way than the caller's reply."""
    with open_room_store(lab.dev.socket_path) as store:
        store.save_command_receipt(seen.operation, seen.reply["receipt"])


def assert_no_text_kept(lab):
    """No copy of an answer in the queue, in the worker's journal or in anything next to them."""
    for name in ("rooms", "workers"):
        with closing(sqlite3.connect(f"{lab.dev.socket_path}.{name}.sqlite3")) as db:
            kept = [line for line in db.iterdump() if "FIRST" in line or "SECOND" in line]
        assert kept == [], f"{name} still holds an answer"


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


def later(lab, task, name, kind="dsh"):
    """The same for the answer to a new mention. Returns its event."""
    home = lab.root / kind
    (home / "waiting").unlink(missing_ok=True)
    (home / "gate").write_text(str(turns(home) + 1))
    before = set(marks(lab, task))
    mention(lab, launched(lab, task)["member"], name)
    wait_until(lambda: (home / "waiting").exists(), 30)
    (event,) = set(marks(lab, task)) - before
    return event


def unsent(lab, relay):
    """A finished answer that is saved and provably never left: nobody listened any more."""
    task = finished(lab)

    def leave(handler, seen):
        body = handler.fetch(seen)
        relay.down(keep=handler)
        handler.give(seen, seen.status, body)

    # The queue reads the rooms last, right before it sends.
    relay.on(lambda seen: relay.by_worker(seen) and seen.reads(r"/rooms\?include_membership=\w+"), leave)
    release(lab)
    wait_until(lambda: relay.http is None and drafts(lab), 30)
    wait_until(lambda: [attempts for _, attempts in drafts(lab)] == [0])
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


def assert_delivered_once(lab, relay, task, name=None, word="FIRST"):
    """The room has the answer once, and nobody was told that it won't come."""
    name = name or key(task)
    wait_until(lambda: arrived(lab, task, name), 60)
    rows = sent(lab, task)
    assert word in rows[name]["text"] and rows[name]["mention_member_id"] == lab.leader
    assert [row["text"] for row in rows.values() if word in row["text"]] == [rows[name]["text"]]
    assert relay.others() == [], "a notice was sent for a finished answer"


def assert_next_answer(lab, relay, task, kind="dsh"):
    """One new mention, one new turn, one new answer."""
    home = lab.root / kind
    wait_until(lambda: launched(lab, task)["pid"] is None and "running" not in marks(lab, task).values(), 30)
    ran, before = turns(home), set(marks(lab, task))
    mention(lab, launched(lab, task)["member"], f"next-{ran}")
    wait_until(lambda: set(marks(lab, task)) - before, 30)
    (event,) = set(marks(lab, task)) - before
    wait_until(lambda: f"wake-{event}" in sent(lab, task), 60)
    assert "SECOND" in sent(lab, task)[f"wake-{event}"]["text"]
    assert turns(home) == ran + 1


# --- What the owner sees -------------------------------------------------------------------------


def status(lab):
    """``teamup-client workers status``, as its owner runs it."""
    result = subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "status", "--config", lab.dev.config_path],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, f"`workers status` doesn't answer: {result.stderr.strip().splitlines()[-1:]}"
    answer = json.loads(result.stdout)
    assert {"endings", "endings_total"} <= answer.keys()
    return answer


def lines(lab, task=None):
    """The one-time lines on stderr, over every start of the Client."""
    found = []
    for log in sorted(lab.root.glob("*.log")):
        for line in log.read_text(errors="replace").splitlines():
            if LINE in line:
                found.append(json.loads(line))
    return [line for line in found if task is None or line.get("task_number") == task["task_number"]]


def last_words(lab, task):
    """Every line that closes a turn of this task, over every start of the Client. A line about
    another try closes nothing."""
    found = []
    for log in sorted(lab.root.glob("*.log")):
        for line in log.read_text(errors="replace").splitlines():
            if '"worker_supervisor"' in line:
                row = json.loads(line)
                if row.get("task_number") == task["task_number"]:
                    found.append(row["worker_supervisor"])
    return [name for name in found if name in (LINE, "running_without_process")
            or name.startswith("interrupted_") and name != "interrupted_retry"]


def endings(lab, task):
    return [entry for entry in status(lab)["endings"] if entry["task_id"] == task["task_id"]]


def assert_ended(lab, task, *, delivery, reason, notice=None, event=None, kind="answer", line=LINE):
    """Exactly one entry and exactly one line name how this turn's recovery ended."""
    expected = {"room_id": task["room_id"], "task_id": task["task_id"], "task_number": task["task_number"],
                "event": event, "kind": kind, "delivery": delivery, "reason": reason, "notice": notice}
    deadline = time.monotonic() + 45
    while True:
        found = endings(lab, task)
        if [{name: entry[name] for name in expected} for entry in found] == [expected]:
            break
        if time.monotonic() > deadline:
            assert found == [expected], "the owner doesn't see how the recovery ended"
        time.sleep(0.2)
    (entry,) = found
    assert entry.keys() == expected.keys() | {"turn", "ended_at"}
    assert isinstance(entry["turn"], str) and entry["turn"]
    assert entry["turn"] != launched(lab, task)["session"], "a harness session is no turn identifier"
    assert datetime.fromisoformat(entry["ended_at"]).tzinfo is not None
    assert last_words(lab, task) == [line]
    if line == LINE:
        assert lines(lab, task) == [
            {"worker_supervisor": LINE, "kind": kind, "task_number": task["task_number"], "reason": reason}]
    return entry


def assert_private(lab, *tasks):
    """No answer and no harness session in a log, on stderr or in the owner's status."""
    surfaces = {path.name: path.read_text(errors="replace") for path in lab.root.glob("*.log")}
    surfaces["status"] = json.dumps(status(lab))
    for name, content in surfaces.items():
        for secret in ("FIRST", "SECOND", *(launched(lab, task)["session"] for task in tasks)):
            assert secret not in content, name

