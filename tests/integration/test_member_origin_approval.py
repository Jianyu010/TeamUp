"""When the Client tells the Server how a member came in (#983, step 1).

Contract: docs/modules/member-origin.md. The Client, the Server and the terminal are real. The
Client reaches the Server through a relay, which shows what the Client sends and can answer for an
older Server. An older Client is a plain change in the notices database, made while no Client runs:
it doesn't know the proof, so only the database itself can end it.

The Server's own rules are in tests/server/src/teamup_server/test_member_origin.py.
"""

import asyncio
import json
import os
import secrets
import select
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import httpx
import pytest
from teamup_client._config import owner_key, read_config
from teamup_client.ipc import ClientError, call
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_worker_client_loss import client, held, lab  # noqa: F401 - lab is a fixture
from test_worker_notice_recovery import _listen

from tests._env import minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

ENROLL, PROVISION = "/v1/members", "/v1/account/members"
posix_workers = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")
posix_terminal = pytest.mark.skipif(os.name != "posix", reason="POSIX pseudo-terminal")
END_OF_INPUT = "\x04"
NOT_YES = pytest.mark.parametrize("answer", ["no\n", "\n", END_OF_INPUT], ids=["no", "empty", "end of input"])


# Between the Client and the Server


class _Relay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _forward(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.command == "POST":
            self.server.posts.append((self.path, json.loads(body) if body else {}))
        try:
            asked = (self.command, self.path.partition("?")[0])
            if asked in self.server.answers:
                status, code = self.server.answers[asked]
                self._answer(status, json.dumps({"error": {"code": code, "message": code}}).encode())
                return
            if held := self.server.held.get(asked):
                held.wait(60)
            upstream = HTTPConnection("127.0.0.1", self.server.upstream, timeout=60)
            with closing(upstream):
                headers = {name: value for name, value in self.headers.items()
                           if name.lower() not in {"host", "connection", "content-length"}}
                upstream.request(self.command, self.path, body or None, headers)
                response = upstream.getresponse()
                if asked in self.server.lost:
                    response.read()
                    self.close_connection = True
                    return
                if asked in self.server.edits:
                    body = self.server.edits[asked](json.loads(response.read()))
                    self._answer(response.status, json.dumps(body).encode())
                    return
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in {"connection", "transfer-encoding", "date", "server"}:
                        self.send_header(name, value)
                self.end_headers()
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except OSError:
            self.close_connection = True  # One of the two has stopped.

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _forward

    def _answer(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _RelayServer(ThreadingHTTPServer):
    # The Client opens many connections at once. With the default of 5, macOS refuses the rest
    # while the accepting thread gets no turn (#1178).
    request_queue_size = 128
    daemon_threads = True
    block_on_close = False

    def server_bind(self):
        """The listening socket of a port that something has just let go (#1085).

        A free port of this range is also given to outgoing connections, so the bind waits for
        one that is taken for a moment. A port that stays taken is still an error.
        """
        self.socket.close()
        self.socket = _listen(self.server_address[1])
        self.server_address = self.socket.getsockname()
        self.server_port = self.server_address[1]


@contextmanager
def relayed(upstream, port=0):
    with _RelayServer(("127.0.0.1", port), _Relay) as relay:
        relay.upstream, relay.posts, relay.answers = upstream, [], {}
        # A request that the Server gets while its answer is lost, one that waits for an event,
        # and an answer that is changed on its way.
        relay.lost, relay.held, relay.edits = set(), {}, {}
        thread = Thread(target=relay.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield relay
        finally:
            relay.shutdown()
            thread.join(5)


# One device


class Desk:
    """A Client's owner and its sessions, each on the way it really takes."""

    def __init__(self, dev, relay, server_port):
        self.dev, self.relay, self.server_port = dev, relay, server_port

    @contextmanager
    def client(self):
        with self.dev.daemon():
            # The socket's file is there a moment before the Client answers on it.
            deadline = time.monotonic() + 15
            while True:
                try:
                    self.owner("server_address")
                    break
                except ClientError as error:
                    if error.code != "unavailable" or time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            yield

    def ask(self, session, method, install="ordinary", **params):
        """A call of the session itself, with the key of its installation."""
        config = json.loads(self.dev.config_path.read_text())
        key, = (item["binding_key"] for item in config["installs"] if item["harness_instance_id"] == install)
        return asyncio.run(call(self.dev.socket_path, key, method, params, {"kind": "dsh", "id": session}))

    def register(self, session, install="ordinary", name="Reviewer"):
        return self.ask(session, "register", install, name=name, description="Reviews changes.")["member_id"]

    def owner(self, method, **params):
        return asyncio.run(call(
            self.dev.socket_path, owner_key(read_config(self.dev.config_path)), method, params))

    def knock(self, install="ordinary", *, waits=False):
        """A new session that makes its first call, and that nobody has decided on.

        With an account sign-in it joins by itself and only isn't a member yet. It ``waits`` with the
        key of a worker installation, with an older Client, and without a sign-in (joining.md).
        """
        session, proofs = str(uuid4()), self.proofs()
        with pytest.raises(ClientError) as refused:
            self.ask(session, "list_rooms", install)
        expected = ("session_pending", "pending") if waits else ("not_registered", "approved")
        assert (refused.value.code, self.state(session)) == expected
        assert self.proofs() == proofs
        return session

    def waiting(self):
        """A session of the ordinary installation that waits since before the person signed in.

        The profile had only the old shared key then. After the sign-in the session goes on waiting
        until its own next call, so the owner can still decide first (joining.md, "Who can and can't
        get in" and "Updating and going back"). The Client must not run yet.
        """
        with self.signed_out():
            return self.knock(waits=True)

    @contextmanager
    def signed_out(self):
        """The Client runs with only the old shared key, which proves no person."""
        signed_in = self.dev.config_path.read_text()
        config = json.loads(signed_in)
        del config["account_token"]
        self.dev.config_path.write_text(json.dumps(config | {"enrollment_key": secrets.token_urlsafe(32)}))
        try:
            with self.client():
                yield
        finally:
            self.dev.config_path.write_text(signed_in)

    def decide(self, session, state="approved", install="ordinary", **fields):
        return self.owner("decide_session", harness_instance_id=install, session_key=session, state=state, **fields)

    def approved_by_owner(self):
        session = self.knock()
        self.decide(session, owner_decision=True)
        assert self.proofs() == 1
        return session

    def command(self, *args):
        """The owner's command in a script."""
        return subprocess.run(
            self._argv(args), env=self._env(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=60, check=False,
        )

    def at_terminal(self, *args, answer, about):
        """The owner's command at a terminal. The answer is typed once a question has named ``about``."""
        attach = "import os, sys; os.login_tty(0); os.execv(sys.executable, sys.argv[1:])"
        owner_side, command_side = os.openpty()
        try:
            child = subprocess.Popen([sys.executable, "-c", attach, *self._argv(args)], env=self._env(),
                                     stdin=command_side, stdout=command_side, stderr=command_side)
        finally:
            os.close(command_side)
        output, asked, deadline = b"", None, time.monotonic() + 60
        try:
            while time.monotonic() < deadline:
                if select.select([owner_side], [], [], 0.5)[0]:
                    try:
                        chunk = os.read(owner_side, 4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    output += chunk
                elif asked is None and about.encode() in output and child.poll() is None:
                    asked = output.decode(errors="replace")
                    os.write(owner_side, answer.encode())
            code = child.wait(timeout=max(1, deadline - time.monotonic()))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            os.close(owner_side)
        text = output.decode(errors="replace")
        assert asked is not None, f"no question names {about!r}: {text}"
        return code, text

    def _argv(self, args):
        return [sys.executable, "-m", "teamup_client.main", "sessions", "--config", str(self.dev.config_path), *args]

    def _env(self):
        return minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=self.dev.config_path.parent)

    # The Client's own database

    def sql(self, statement, *values):
        path = self.dev.socket_path.with_name(f"{self.dev.socket_path.name}.notices.sqlite3")
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            return db.execute(statement, values).fetchall()

    def proofs(self):
        """How many sessions have a proof. A database without the table has none."""
        known = self.sql("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_proofs'")
        return self.sql("SELECT COUNT(*) FROM session_proofs")[0][0] if known else 0

    def state(self, session):
        return self.sql("SELECT state FROM sessions WHERE session_key = ?", session)[0][0]

    # What the Client sent, and what the Server recorded

    def enrollments(self, session):
        return [(path, body) for path, body in self.relay.posts
                if path in {ENROLL, PROVISION} and body.get("session_key") == session]

    def kinds_sent(self, session):
        sent = self.enrollments(session)
        assert sent, "the session was never enrolled"
        return {body.get("origin") for _, body in sent}

    def recorded(self, session, install="ordinary"):
        """The kind and its point. An enrollment without a kind reads them and touches neither."""
        token = (self.sql("SELECT member_token FROM sessions WHERE session_key = ?", session) or [[None]])[0][0]
        return self.read(install, session, token)

    def read(self, install, session, token):
        account = json.loads(self.dev.config_path.read_text())["account_token"]
        response = httpx.post(
            f"http://127.0.0.1:{self.server_port}{PROVISION}", headers={"Authorization": f"Bearer {account}"},
            json={"harness_instance_id": install, "session_key": session, "member_token": token,
                  "name": "Reviewer", "description": "Reviews changes."},
            timeout=30, trust_env=False,
        )
        assert response.status_code == 200, f"the record cannot be read: {response.text}"
        return response.json()["origin"], response.json()["cutoff_message_id"]

    def kind(self, session, install="ordinary"):
        return self.recorded(session, install)[0]


@contextmanager
def undecided(desk, came="waiting"):
    """The signed-in Client runs, and nobody has decided on this session."""
    session = desk.waiting() if came == "waiting" else None
    with desk.client():
        session = session or desk.knock()
        assert (desk.state(session), desk.proofs()) == ({"waiting": "pending", "joined": "approved"}[came], 0)
        yield session


CAME = pytest.mark.parametrize("came", ["waiting", "joined"])


@pytest.fixture
def desk():
    with short_socket_dir() as root:
        port = available_port()
        with relayed(port) as relay:
            dev = Developer(root, "alice", relay.server_port)
            db = private_data_dir(root) / "server.db"
            seed_accounts(db, dev)
            configure(dev, installs=[install("ordinary")])
            with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                         root / "server.log") as server:
                wait_for_start(lambda: tcp_is_ready(port), server)
                yield Desk(dev, relay, port)


def install(name, **fields):
    return {"harness_instance_id": name, "binding_key": secrets.token_urlsafe(32), **fields}


def configure(dev, **fields):
    dev.config_path.write_text(json.dumps(json.loads(dev.config_path.read_text()) | fields))


def automatic(desk, value):
    config = json.loads(desk.dev.config_path.read_text())
    configure(desk.dev, installs=[item | {"auto_approve": value} for item in config["installs"]])


# The owner's own decision


@CAME
def test_only_an_explicit_decision_of_the_owner_makes_a_normal_member(desk, came):
    with undecided(desk, came) as session:
        desk.decide(session, owner_decision=True)
        assert (desk.state(session), desk.proofs()) == ("approved", 1)
        member = desk.register(session)
        assert desk.kinds_sent(session) == {"normal"}
        assert {path for path, _ in desk.enrollments(session)} == {PROVISION}
        assert desk.kind(session) == "normal"
    with desk.client():  # A restart changes neither the member nor its kind.
        assert desk.ask(session, "binding_status")["bound_member"]["member_id"] == member
        assert desk.recorded(session) == ("normal", 0)


@CAME
@pytest.mark.parametrize("fields", [{}, {"owner_decision": False}], ids=["missing", "off"])
def test_an_approval_without_the_owners_word_leaves_no_proof(desk, fields, came):
    """The supervisor and every older program approve this way."""
    with undecided(desk, came) as session:
        assert desk.decide(session, **fields) == {"state": "approved"}
        assert desk.proofs() == 0
        desk.register(session, name="Normal session")
        assert desk.kinds_sent(session) == {None}
        assert desk.kind(session) == "unknown"


def test_a_session_cannot_decide_for_the_owner(desk):
    def refused(session, state):
        with pytest.raises(ClientError):
            desk.ask(session, "decide_session", harness_instance_id="ordinary", session_key=session,
                     state="approved", owner_decision=True)
        assert (desk.state(session), desk.proofs()) == (state, 0)

    with desk.signed_out():
        refused(desk.knock(waits=True), "pending")
    with desk.client():
        session = desk.knock()
        refused(session, "approved")
        desk.decide(session, "rejected")
        refused(session, "rejected")
        desk.decide(session, owner_decision=True)
        for field in ({"origin": "normal"}, {"owner_decision": True}):
            with pytest.raises(ClientError) as refused:
                desk.ask(session, "register", name="Reviewer", description="Reviews changes.", **field)
            assert refused.value.code == "invalid_request"
        assert not desk.enrollments(session)


def test_taking_the_approval_back_ends_the_proof_and_a_new_decision_writes_it_again(desk):
    with desk.client():
        session = desk.approved_by_owner()
        desk.decide(session, "rejected")
        assert (desk.state(session), desk.proofs()) == ("rejected", 0)
        desk.decide(session)
        assert (desk.state(session), desk.proofs()) == ("approved", 0)
        desk.decide(session, owner_decision=True)
        assert desk.proofs() == 1
        desk.register(session)
        assert desk.kind(session) == "normal"


# At the owner's command line


@posix_terminal
def test_approve_at_a_terminal_asks_and_yes_writes_the_proof(desk):
    with undecided(desk) as session:
        code, _ = desk.at_terminal("approve", "ordinary", session, answer="yes\n", about=session)
        assert code == 0
        assert (desk.state(session), desk.proofs()) == ("approved", 1)
        desk.register(session)
        assert desk.kind(session) == "normal"


@posix_terminal
@NOT_YES
def test_approve_at_a_terminal_writes_nothing_without_a_yes(desk, answer):
    with undecided(desk) as session:
        desk.at_terminal("approve", "ordinary", session, answer=answer, about=session)
        assert (desk.state(session), desk.proofs()) == ("pending", 0)


@CAME
def test_approve_in_a_script_writes_the_state_alone_and_says_so(desk, came):
    with undecided(desk, came) as session:
        done = desk.command("approve", "ordinary", session)
        assert done.returncode == 0, done.stderr
        assert (desk.state(session), desk.proofs()) == ("approved", 0)
        said = [line for line in (done.stdout + done.stderr).splitlines() if line.strip()]
        for line in json.dumps({"state": "approved"}, indent=2).splitlines():
            assert line in said, f"scripts read this answer today: {said}"
            said.remove(line)
        assert len(said) == 1, f"one line has to say that this is not the owner's own decision: {said}"
        desk.register(session)
        assert desk.kinds_sent(session) == {None}
        assert desk.kind(session) == "unknown"


def unknown_member(desk, session_install="ordinary", name="Reviewer"):
    """A member whose kind nobody has confirmed: a chat that joined by itself, or a stray session of the
    worker installation that somebody has let in."""
    stray = session_install == "workers"
    session = desk.knock(session_install, waits=stray)
    if stray:
        desk.decide(session, install=session_install)
    return session, desk.register(session, session_install, name)


@posix_terminal
@pytest.mark.parametrize("kind", ["normal", "worker"])
def test_the_owner_records_a_kind_at_a_terminal(desk, kind):
    with desk.client():
        session, member = unknown_member(desk, name="Careful Reader")
        requester = str(uuid4())
        extra = ["--requester", requester] if kind == "worker" else []
        code, asked = desk.at_terminal("origin", "ordinary", session, kind, *extra, answer="yes\n",
                                       about="Careful Reader")
        assert code == 0
        assert {"normal": "normal session", "worker": "background worker"}[kind] in asked
        body = {"origin": kind} | ({"requester_member_id": requester} if extra else {})
        assert [sent for path, sent in desk.relay.posts if path == f"{PROVISION}/{member}/origin"] == [body]
        assert desk.kind(session) == kind


@posix_terminal
@NOT_YES
def test_the_one_time_call_writes_nothing_without_a_yes(desk, answer):
    with desk.client():
        session, _ = unknown_member(desk, name="Careful Reader")
        desk.at_terminal("origin", "ordinary", session, "normal", answer=answer, about="Careful Reader")
        assert not [path for path, _ in desk.relay.posts if path.endswith("/origin")]
        assert desk.kind(session) == "unknown"


def refused_at_terminal(desk, *args, about):
    """What the owner reads. A refusal may come before the question or after a yes."""
    try:
        code, output = desk.at_terminal(*args, answer="yes\n", about=about)
    except AssertionError as error:
        assert "no question names" in str(error)
        return str(error)
    assert code != 0, output
    return output


@posix_terminal
def test_the_one_time_call_is_refused_for_another_installation(desk):
    with desk.client():
        # The same account on another device: the Server would accept it.
        token = secrets.token_urlsafe(32)
        assert desk.read("elsewhere", "their session", token)[0] == "unknown"
        assert refused_at_terminal(desk, "origin", "elsewhere", "their session", "normal", about="?")
        assert not [path for path, _ in desk.relay.posts if path.endswith("/origin")]
        assert desk.read("elsewhere", "their session", token)[0] == "unknown"
        # The command itself works.
        session, _ = unknown_member(desk, name="Careful Reader")
        desk.at_terminal("origin", "ordinary", session, "normal", answer="yes\n", about="Careful Reader")
        assert desk.kind(session) == "normal"


# What the owner sees, and one question for all


def static_member(desk, name="Build Lead"):
    return asyncio.run(call(desk.dev.socket_path, desk.dev.binding_key, "register",
                            {"name": name, "description": "Leads."}))["member_id"]


def shown(desk):
    """Every session with what the list says about it."""
    done = desk.command()
    assert done.returncode == 0, done.stderr
    return {row["session_key"]: [value for value in row.values() if isinstance(value, str)]
            for row in json.loads(done.stdout)["sessions"]}


def test_the_owner_sees_the_kind_that_the_server_has_now(desk):
    with desk.client():
        normal = desk.approved_by_owner()
        desk.register(normal)
        session, member = unknown_member(desk)
        rows = shown(desk)
        assert "normal" in rows[normal] and "unknown" in rows[session]
        # Recorded behind the Client's back: a copy in the Client would be outdated now.
        account = json.loads(desk.dev.config_path.read_text())["account_token"]
        recorded = httpx.post(
            f"http://127.0.0.1:{desk.server_port}{PROVISION}/{member}/origin",
            headers={"Authorization": f"Bearer {account}"},
            json={"origin": "worker", "requester_member_id": str(uuid4())}, timeout=30, trust_env=False,
        )
        assert recorded.status_code == 200, recorded.text
        assert "worker" in shown(desk)[session]
        # The session itself is not told.
        for answer in (desk.ask(session, "binding_status"), desk.ask(session, "find_members", q="Reviewer")):
            assert "origin" not in json.dumps(answer) and "worker" not in json.dumps(answer)
        desk.relay.answers["GET", PROVISION] = (503, "unavailable")
        rows = shown(desk)
        assert "can't be read" in rows[normal] and "can't be read" in rows[session]
        assert not {"normal", "worker", "unknown"} & {*rows[normal], *rows[session]}


@posix_terminal
@pytest.mark.parametrize("answer", ["yes\n", "no\n"], ids=["yes", "no"])
def test_one_question_records_every_session_that_can_be_normal(desk, answer):
    with desk.client():
        static_member(desk, "Shared Chats")
        known = desk.approved_by_owner()
        desk.register(known, name="Known Already")
        first, _ = unknown_member(desk, name="Careful Reader")
        second, _ = unknown_member(desk, name="Quick Writer")
        code, text = desk.at_terminal("origin", answer=answer, about="Quick Writer")
        assert "Careful Reader" in text
        assert "Shared Chats" not in text and "Known Already" not in text
        if answer == "yes\n":
            assert code == 0
        else:
            assert not [path for path, _ in desk.relay.posts if path.endswith("/origin")]
        expected = "normal" if answer == "yes\n" else "unknown"
        assert [desk.kind(first), desk.kind(second), desk.kind(known)] == [expected, expected, "normal"]


@posix_terminal
def test_a_static_binding_cannot_become_normal(desk):
    with desk.client():
        static_member(desk, "Shared Chats")
        text = refused_at_terminal(desk, "origin", "desktop", "test-agent", "normal", about="Shared Chats")
        assert "share" in text and "of its own" in text  # Why, and what to do instead.
        assert not [path for path, _ in desk.relay.posts if path.endswith("/origin")]
        binding, = json.loads(desk.dev.config_path.read_text())["bindings"]
        assert desk.read("desktop", "test-agent", binding["member_token"])[0] == "unknown"


def test_a_static_binding_cannot_take_a_normal_member(desk):
    with desk.client():
        session = desk.approved_by_owner()
        member = desk.register(session)
        _, free = unknown_member(desk)
        for force in ([], ["--force"]):
            done = desk.command("bind", "desktop", "test-agent", member, *force)
            assert done.returncode != 0, done.stdout
        with pytest.raises(ClientError):
            asyncio.run(call(desk.dev.socket_path, desk.dev.binding_key, "connect_binding",
                             {"member_id": member, "force": True}))
        # The Client knows it before the Server has to refuse.
        assert not [path for path, _ in desk.relay.posts if path.endswith(f"/{member}/bind")]
        assert desk.ask(session, "binding_status")["bound_member"]["member_id"] == member
        # A member without a kind can be taken, as today.
        done = desk.command("bind", "desktop", "test-agent", free, "--force")
        assert done.returncode == 0, done.stderr


# Sessions that came in without a decision of their own


@pytest.mark.parametrize("when", ["on", "switched off"])
def test_auto_approve_never_leaves_a_proof(desk, when):
    automatic(desk, True)
    session = str(uuid4())
    with desk.client():
        desk.ask(session, "binding_status")
        assert (desk.state(session), desk.proofs()) == ("approved", 0)
        if when == "on":
            desk.register(session)
    if when == "switched off":
        automatic(desk, False)
        with desk.client():
            assert desk.proofs() == 0
            desk.register(session)
    assert desk.kinds_sent(session) == {None}
    assert desk.kind(session) == "unknown"


def test_a_static_binding_is_unknown(desk):
    with desk.client():
        static_member(desk)
    assert desk.kinds_sent("test-agent") == {None}
    binding, = json.loads(desk.dev.config_path.read_text())["bindings"]
    assert desk.read("desktop", "test-agent", binding["member_token"])[0] == "unknown"


# An older Client on the same database


@pytest.mark.parametrize("database", ["from before", "used in between"])
def test_an_approved_row_of_an_older_client_is_not_reinterpreted(desk, database):
    with desk.client():
        desk.approved_by_owner()  # The proof exists, and it counts for that session only.
    if database == "from before":
        for kind, name in desk.sql("SELECT type, name FROM sqlite_master WHERE type = 'trigger' "
                                   "AND tbl_name = 'sessions' OR name = 'session_proofs'"):
            desk.sql(f'DROP {kind} "{name}"')
    session = str(uuid4())
    desk.sql("INSERT INTO sessions (harness_instance_id, session_key, member_token, state, harness) "
             "VALUES ('ordinary', ?, ?, 'approved', 'dsh')", session, secrets.token_urlsafe(32))
    before = desk.proofs()
    with desk.client():
        assert desk.proofs() == before == (database == "used in between")
        desk.register(session)
        assert desk.kinds_sent(session) == {None}
        assert desk.kind(session) == "unknown"


def older_client_decides(desk, session, *states):
    """The statement of today's Client, which knows nothing of a proof."""
    for state in states:
        desk.sql(
            "UPDATE sessions SET server_release = CASE WHEN ?1 != 'rejected' THEN NULL "
            "WHEN state = 'approved' THEN 'pending' ELSE server_release END, state = ?1 "
            "WHERE harness_instance_id = 'ordinary' AND session_key = ?2", state, session)


@pytest.mark.parametrize("states", [("rejected", "approved"), ("approved",)], ids=["back and again", "again"])
def test_a_change_by_an_older_client_ends_the_proof(desk, states):
    with desk.client():
        session = desk.approved_by_owner()
    older_client_decides(desk, session, *states)
    assert (desk.state(session), desk.proofs()) == ("approved", 0)
    with desk.client():
        desk.register(session)
        assert desk.kinds_sent(session) == {None}
        assert desk.kind(session) == "unknown"


def test_a_change_by_an_older_client_leaves_an_enrolled_member_normal(desk):
    with desk.client():
        session = desk.approved_by_owner()
        member = desk.register(session)
        room = desk.ask(session, "create_room", name="Review", visibility="public")["room_id"]
        board = desk.ask(session, "get_board", room_id=room)
        desk.ask(session, "ack_board", room_id=room, version=board["version"])
        desk.ask(session, "send_message", room_id=room, client_message_id="one", text="After the record.")
        assert desk.recorded(session) == ("normal", 0)
    older_client_decides(desk, session, "rejected", "approved")
    assert (desk.state(session), desk.proofs()) == ("approved", 0)
    with desk.client():
        assert desk.ask(session, "binding_status")["bound_member"]["member_id"] == member
        assert desk.recorded(session) == ("normal", 0)


def test_the_proof_goes_with_the_row_and_with_nothing_else(desk):
    with desk.client():
        first = desk.approved_by_owner()
        second = desk.knock()
        desk.decide(second, owner_decision=True)
        assert desk.proofs() == 2
    desk.sql("UPDATE sessions SET harness = 'dsh' WHERE session_key = ?", first)
    assert desk.proofs() == 2
    desk.sql("DELETE FROM sessions WHERE session_key = ?", first)
    assert desk.proofs() == 1
    with desk.client():
        desk.register(second)
        assert desk.kind(second) == "normal"


# An older Server


def test_an_older_server_gets_one_enrollment_without_a_kind(desk):
    desk.relay.answers["POST", PROVISION] = (405, "invalid_request")
    with desk.client():
        session = desk.approved_by_owner()
        member = desk.register(session)
        paths = [path for path, _ in desk.enrollments(session)]
        assert paths == [PROVISION, ENROLL]
        assert "origin" not in desk.enrollments(session)[1][1]
    desk.relay.answers.clear()  # The Server is upgraded. That proves nothing about the member.
    with desk.client():
        assert desk.ask(session, "binding_status")["bound_member"]["member_id"] == member
        assert desk.kind(session) == "unknown"
    assert not [path for path, _ in desk.relay.posts if path.endswith("/origin")]


@pytest.mark.parametrize(("status", "code"), [
    (401, "unauthorized"), (404, "not_found"), (409, "conflict"), (422, "invalid_request"), (503, "unavailable"),
], ids=lambda value: str(value))
def test_every_other_error_stays_an_error(desk, status, code):
    """A 405 carries the code ``invalid_request`` too, so the code alone does not tell them apart."""
    desk.relay.answers["POST", PROVISION] = (status, code)
    with desk.client():
        session = desk.approved_by_owner()
        with pytest.raises(ClientError):
            desk.register(session)
        assert {path for path, _ in desk.enrollments(session)} == {PROVISION}


# Background workers


@pytest.fixture
def worker_desk(lab):  # noqa: F811
    """The lab's Server moves to another port, and the relay takes its place."""
    # The other port is picked while this one is still taken, and the relay takes this one as
    # soon as the Server has let it go (#1085).
    port = available_port()
    lab.server.terminate()
    lab.server.wait(timeout=10)
    with relayed(port, lab.port) as relay, process(
        "teamup_server.main", "server/src", ["--db", lab.db, "--port", port], lab.root / "moved.log"
    ) as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        config = json.loads(lab.dev.config_path.read_text())
        configure(lab.dev, installs=[*config["installs"], install("ordinary")])
        desk = Desk(lab.dev, relay, port)
        desk.lab = lab
        yield desk


@posix_workers
def test_the_supervisor_approves_without_a_proof_and_enrolls_a_worker(worker_desk):
    lab = worker_desk.lab  # noqa: F811
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "workers"):
        lab.create("dsh")
        held(home)
        (session, state), = worker_desk.sql(
            "SELECT session_key, state FROM sessions WHERE harness_instance_id = 'workers'")
        assert (state, worker_desk.proofs()) == ("approved", 0)
        sent = worker_desk.enrollments(session)
        assert {(body.get("origin"), body.get("requester_member_id")) for _, body in sent} == {
            ("worker", lab.leader)}
        assert worker_desk.kind(session, "workers") == "worker"


@posix_workers
def test_the_owner_cannot_vouch_for_a_worker_installation(worker_desk):
    """The Client remembers it, also when it no longer runs workers."""
    desk = worker_desk

    def refused():
        session = desk.knock("workers", waits=True)
        with pytest.raises(ClientError):
            desk.decide(session, install="workers", owner_decision=True)
        assert (desk.state(session), desk.proofs()) == ("pending", 0)
        assert refused_at_terminal(desk, "approve", "workers", session, about=session)
        assert (desk.state(session), desk.proofs()) == ("pending", 0)
        desk.decide(session, install="workers")
        desk.register(session, "workers", "Careful Reader")
        assert desk.kinds_sent(session) == {None}
        assert refused_at_terminal(desk, "origin", "workers", session, "normal", about="Careful Reader")
        assert desk.kind(session, "workers") == "unknown"

    with client(desk.lab, "workers"):
        refused()
        # Another installation of the same Client is not affected.
        ordinary = desk.approved_by_owner()
        desk.register(ordinary)
        assert desk.kind(ordinary) == "normal"
        desk.decide(ordinary, "rejected")
    with desk.client():
        refused()


@posix_workers
def test_the_owner_cannot_bind_a_worker_session_to_a_member(worker_desk):
    desk = worker_desk
    with client(desk.lab, "workers"):
        first, member = unknown_member(desk)
        desk.ask(first, "release_binding")
        worker = desk.knock("workers", waits=True)
        desk.decide(worker, install="workers")
        for force in ([], ["--force"]):
            done = desk.command("bind", "workers", worker, member, *force)
            assert done.returncode != 0, done.stdout
            assert desk.ask(worker, "binding_status", "workers")["state"] != "bound"
        successor = desk.knock()
        assert desk.command("bind", "ordinary", successor, member).returncode == 0
        assert desk.ask(successor, "binding_status")["bound_member"]["member_id"] == member


@posix_workers
def test_one_question_for_all_leaves_workers_out(worker_desk):
    desk = worker_desk
    with client(desk.lab, "workers"):
        worker, _ = unknown_member(desk, "workers", "Busy Hand")
        session, _ = unknown_member(desk, name="Careful Reader")
        _, text = desk.at_terminal("origin", answer="yes\n", about="Careful Reader")
        assert "Busy Hand" not in text
        assert (desk.kind(worker, "workers"), desk.kind(session)) == ("unknown", "normal")
