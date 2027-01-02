"""How a message loses the mark "from a chat of its own" on its way (#983, part B).

Contract: docs/modules/member-origin.md, "A 422 on a request with the mark", "Direct messages" and
"Where the mark is kept". The Client, the Server and the older Client are real. A refusal of the mark
is the Server's own: the relay hands it a mark that no Server takes.

Who gets the mark, and the plain ways to lose it, are in test_own_chat_mark.py.
"""

import contextlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from http.client import HTTPConnection
from threading import Event, Lock, Thread

import pytest
from teamup_client.ipc import ClientError
from test_member_origin_approval import _Relay, desk  # noqa: F401 - desk is a fixture
from test_own_chat_mark import (
    CALL,
    CAPABILITIES,
    COMMANDS,
    FIELD,
    PLACES,
    Chat,
    marks,
    not_said,
    older_client,
    release,  # noqa: F401 - a fixture
)
from test_worker_client_loss import lab  # noqa: F401 - a fixture

from tests._env import minimal_env
from tests._old_release import client_paths

EVENTS = "/v1/events"
REFUSED = (422, "invalid_request")
UNKNOWN = {"command_outcome_unknown", "outcome_unknown"}  # For a room and for a private message.
QUIET = 2.0  # Long enough for one more request that nobody asked for.


# The relay, with a Server that refuses the mark


class _Strict(_Relay):
    """Passes a marked message on with a mark that the Server refuses, or answers it itself."""

    def _forward(self):
        path = self.path.partition("?")[0]
        if self.command == "GET" and path == EVENTS:
            with self.server.guard:
                self.server.streams.append(self.connection)
        if self.command == "GET" and path == CAPABILITIES:
            with self.server.guard:
                self.server.asked += 1
            if self.server.late:
                self._late(self.server.late)
                return
        if self.command != "POST" or not self.server.strict:
            super()._forward()
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.loads(raw) if raw else {}
        if FIELD not in body.get("parameters", body):
            kept, self.rfile = self.rfile, io.BytesIO(raw)
            try:
                super()._forward()
            finally:
                self.rfile = kept
            return
        self.server.posts.append((self.path, body))
        try:
            answer = self.server.instead or self._refused_by_the_server(body)
            if self.server.between:
                self.server.between(body)
            self._answer(*answer)
        except OSError:
            self.close_connection = True

    def _refused_by_the_server(self, body):
        wrong = {FIELD: "yes"}
        body = body | ({"parameters": body["parameters"] | wrong} if "parameters" in body else wrong)
        with closing(HTTPConnection("127.0.0.1", self.server.upstream, timeout=60)) as upstream:
            upstream.request("POST", self.path, json.dumps(body), {
                "Authorization": self.headers["Authorization"], "Content-Type": "application/json"})
            response = upstream.getresponse()
            text = response.read()
        self.server.refusals.append((response.status, json.loads(text)["error"]["code"]))
        return response.status, text

    def _late(self, gate):
        """The answer waits, with what the Server said when it was asked."""
        with closing(HTTPConnection("127.0.0.1", self.server.upstream, timeout=60)) as upstream:
            upstream.request("GET", self.path, headers={"Authorization": self.headers["Authorization"]})
            response = upstream.getresponse()
            text = response.read()
        gate.wait()
        try:
            self._answer(response.status, text)
        except OSError:
            self.close_connection = True

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _forward


class Gate:
    """Holds an answer back, and tells when somebody waits for it."""

    def __init__(self):
        self.reached, self.open = Event(), Event()

    def wait(self, timeout=60):
        self.reached.set()
        self.open.wait(timeout)


@pytest.fixture
def line(desk):  # noqa: F811
    """The line between the Client and the Server. At first it refuses nothing."""
    relay = desk.relay
    relay.guard, relay.streams, relay.asked, relay.late = Lock(), [], 0, None
    relay.strict, relay.instead, relay.between, relay.refusals = False, None, None, []
    relay.RequestHandlerClass = _Strict
    yield relay
    for gate in relay.held.values():
        gate.open.set()


def bodies(line, key):
    """Every request that carried this message, without its mark."""
    found = []
    for path, body in line.posts:
        message = body.get("parameters", body)
        if message.get("client_message_id") == key:
            plain = {name: value for name, value in message.items() if name != FIELD}
            found.append((path, body | {"parameters": plain} if "parameters" in body else plain))
    return found


def failed(chat, place, key, source=CALL):
    with pytest.raises(ClientError) as error:
        chat.say(place, key, source)
    return error.value


# The refusal and the one send after it


@PLACES
def test_a_refused_mark_costs_one_more_send_without_it(desk, line, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        line.strict = True
        sent = chat.say(place, "first", CALL)
        assert line.refusals == [REFUSED], "the Server itself has to refuse the mark"
        assert marks(desk, "first") == [True, False]
        first, second = bodies(line, "first")
        assert first == second, "only the mark may change"
        assert sent["text"] == "Text of first"
        time.sleep(QUIET)
        assert marks(desk, "first") == [True, False]
        chat.arrived_once(place, "first")
        # The same request again is a repeat, and the mark stays away.
        assert chat.say(place, "first", CALL)["message_id"] == sent["message_id"]
        assert not any(marks(desk, "first")[1:])
        chat.arrived_once(place, "first")


def test_a_refused_mention_keeps_its_target(desk, line):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        session = desk.knock()
        desk.decide(session)
        listener = desk.register(session, name="Quick Writer")
        desk.ask(session, "join_room", room_id=chat.room)
        line.strict = True
        sent = chat.say("room", "first", CALL, mention_member_id=listener)
        assert marks(desk, "first") == [True, False]
        first, second = bodies(line, "first")
        assert first == second and listener in json.dumps(second)
        assert listener in json.dumps(sent)


@PLACES
def test_a_refused_mark_ends_the_servers_yes(desk, line, place):  # noqa: F811
    """What the Server said before no longer counts. A private message doesn't ask again."""
    with desk.client():
        chat = Chat(desk)
        line.strict = True
        chat.say(place, "first", CALL)
        assert marks(desk, "first") == [True, False]
        chat.say("dm", "second", CALL)
        assert marks(desk, "second") == [False]


@PLACES
def test_the_second_refusal_is_the_last(desk, line, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        line.strict = True
        line.answers[chat.route(place)] = REFUSED  # For the send without the mark.
        assert failed(chat, place, "first").code == "invalid_request"
        time.sleep(QUIET)
        assert marks(desk, "first") == [True, False]
        assert line.refusals == [REFUSED]


@PLACES
def test_a_lost_answer_to_the_second_send_stays_open(desk, line, place):  # noqa: F811
    """The Server has the message, and the Client can't know it."""
    with desk.client():
        chat = Chat(desk)
        line.strict = True
        line.lost.add(chat.route(place))
        assert failed(chat, place, "first").code in UNKNOWN
        assert marks(desk, "first") == [True, False]
        time.sleep(QUIET)
        assert marks(desk, "first") == [True, False], "there is no third send on its own"
        line.lost.clear()
        chat.say(place, "first", CALL)
        assert marks(desk, "first")[2:] == [False]
        sent = bodies(line, "first")
        assert sent == sent[:1] * 3, "the repeat has to keep the identity of the message"
        chat.arrived_once(place, "first")


@PLACES
def test_an_earlier_send_that_may_have_arrived_is_not_forgotten(desk, line, place):  # noqa: F811
    """The first send arrived and its answer was lost. Then the repeat meets the refusal. The Client may
    send once more or not, but it either confirms the first message or still says that it doesn't know.
    """
    with desk.client():
        chat = Chat(desk)
        line.lost.add(chat.route(place))
        failed(chat, place, "first")
        assert marks(desk, "first") == [True]
        line.lost.clear()
        arrived, = (row["message_id"] for row in chat.history(place) if row.get("client_message_id") == "first")
        line.strict = True
        try:
            confirmed = chat.say(place, "first", CALL)
        except ClientError as error:
            assert error.code in UNKNOWN, "nobody may take the message for refused"
        else:
            assert confirmed["message_id"] == arrived
        assert line.refusals == [REFUSED]
        assert marks(desk, "first") in ([True, True], [True, True, False])
        sent = bodies(line, "first")
        assert sent == sent[:1] * len(sent)
        chat.arrived_once(place, "first")


# Between the refusal and the second send


def same_member_new_binding(desk, chat):  # noqa: F811
    chat.ask("release_binding")
    chat.ask("connect_binding", member_id=chat.member)


def another_member(desk, chat):  # noqa: F811
    session = desk.knock()
    desk.decide(session)
    other = desk.register(session, name="Quick Writer")
    desk.ask(session, "release_binding")
    chat.ask("release_binding")
    chat.ask("connect_binding", member_id=other)


def no_member(desk, chat):  # noqa: F811
    chat.ask("release_binding")


@PLACES
@pytest.mark.parametrize("change", [same_member_new_binding, another_member, no_member])
def test_a_changed_sender_stops_the_second_send(desk, line, place, change):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        failures = []

        def between(_):
            try:
                change(desk, chat)
            except Exception as error:  # noqa: BLE001 - this runs in the relay's thread
                failures.append(error)

        line.strict, line.between = True, between
        failed(chat, place, "first")
        time.sleep(QUIET)
        assert not failures, failures
        assert line.refusals == [REFUSED]
        assert marks(desk, "first") == [True]


@PLACES
def test_a_mark_that_cannot_be_deleted_stops_the_second_send(desk, line, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        folder = desk.dev.socket_path.parent
        with contextlib.ExitStack() as open_files:

            def between(_):
                for path in folder.glob("*.sqlite3"):  # Another program writes, in every file of the Client.
                    db = open_files.enter_context(closing(
                        sqlite3.connect(path, isolation_level=None, check_same_thread=False)))
                    db.execute("BEGIN IMMEDIATE")

            line.strict, line.between = True, between
            failed(chat, place, "first")
            assert line.refusals == [REFUSED]
            assert marks(desk, "first") == [True]
        # The files are free again. The refusal still counts, or the mark is refused once more.
        line.between = None
        line.posts.clear()
        chat.say(place, "first", CALL)
        assert marks(desk, "first") in ([False], [True, False])
        chat.arrived_once(place, "first")


# What the released Client's own code does to the queue, while another Client has it open.
OLDER_WRITER = """
import sys
from pathlib import Path
from teamup_client._room_store import open_room_store
path, operation, act = sys.argv[1:]
with open_room_store(Path(path)) as store:
    command = store._get_command("operation_id = ?", (operation,))
    if act == "claim":
        assert store.mark_command_dispatch(command)
    elif act == "receipt":
        store.save_command_receipt(operation, {"operation_id": operation})
        assert store.command_result_current(operation)
    else:
        store.block_command(operation, redact=True)
"""


def older_writer(desk, release, operation, act):  # noqa: F811
    done = subprocess.run(
        [sys.executable, "-c", OLDER_WRITER, str(desk.dev.socket_path), operation, act],
        env=minimal_env({"PYTHONPATH": os.pathsep.join(map(str, client_paths(release)))},
                        home=desk.dev.config_path.parent),
        capture_output=True, text=True, timeout=60, check=False)
    return done.stderr if done.returncode else ""


@pytest.mark.parametrize("act", ["claim", "receipt", "stop"])
def test_whoever_was_first_stops_the_second_send(desk, line, release, act):  # noqa: F811
    """The queue has changed after the refusal, by the hand of the real v0.5.3."""
    with desk.client():
        chat = Chat(desk)
        failures = []
        line.strict = True
        line.between = lambda body: failures.append(older_writer(desk, release, body["operation_id"], act))
        with contextlib.suppress(ClientError) if act == "receipt" else pytest.raises(ClientError):
            chat.say("room", "first", CALL)
        time.sleep(QUIET)
        assert failures == [""], failures
        assert line.refusals == [REFUSED]
        assert marks(desk, "first") == [True]


# Everything that isn't this refusal


def said(code):
    return json.dumps({"error": {"code": code, "message": code}}).encode()


@PLACES
@pytest.mark.parametrize("answer", [
    (422, said("invalid_mention")), (422, said("nobody_knows_this")), (422, b"{}"), (422, b"<html>refused</html>"),
    (400, said("invalid_request")), (409, said("invalid_request")), (409, said("conflict")),
    (500, said("invalid_request")), (503, said("unavailable")), (200, b""),
], ids=["another code", "unknown code", "no code", "no JSON", "400", "409", "conflict", "500", "503", "empty"])
def test_another_failure_never_leads_to_a_second_send(desk, line, place, answer):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        line.strict, line.instead = True, answer
        failed(chat, place, "first")
        time.sleep(QUIET)
        assert marks(desk, "first") == [True]


@PLACES
@pytest.mark.parametrize("trouble", ["lost", "silence"])
def test_no_answer_never_leads_to_a_second_send(desk, line, place, trouble):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        if trouble == "lost":
            line.lost.add(chat.route(place))
        else:
            line.held[chat.route(place)] = Gate()  # Longer than the Client waits.
        failed(chat, place, "first")
        time.sleep(QUIET)
        assert marks(desk, "first") == [True]


# An older Client in between


@pytest.mark.parametrize("asked", ["by the chat", "on its own"])
def test_what_the_released_client_sent_goes_on_without_the_mark(desk, line, release, asked):  # noqa: F811
    """v0.5.3 doesn't know the mark. Its send never reached the Server, so only the queue can tell."""
    with desk.client():
        chat = Chat(desk)
        line.answers[chat.route("room")] = (503, "unavailable")
        failed(chat, "room", "first")
        assert set(marks(desk, "first")) == {True}
        line.posts.clear()
    with older_client(desk, release):
        failed(chat, "room", "first", None)
        assert set(marks(desk, "first")) == {False}
    line.answers.clear()
    line.posts.clear()
    with desk.client():
        chat.can_mark()
        if asked == "by the chat":
            chat.meet_the_server()
        chat.say("room", "first", CALL)
        assert set(marks(desk, "first")) == {False}
        chat.arrived_once("room", "first")
        chat.say("room", "second", CALL)
        assert marks(desk, "second") == [True]


def test_a_selection_in_memory_does_not_bring_the_mark_back(desk, line, release):  # noqa: F811
    """The Client has chosen the stored message, and waits for the room. Then v0.5.3 takes it."""
    with desk.client():
        chat = Chat(desk)
        line.answers[chat.route("room")] = (503, "unavailable")
        failed(chat, "room", "first")
        operation = bodies(line, "first")[0][1]["operation_id"]
        line.answers.clear()
        line.posts.clear()
        gate = line.held["GET", f"/v1/rooms/{chat.room}/membership-state"] = Gate()
        outcome = []

        def repeat():
            try:
                outcome.append(chat.say("room", "first", CALL))
            except ClientError as error:
                outcome.append(error)

        speaker = Thread(target=repeat, daemon=True)
        speaker.start()
        assert gate.reached.wait(30), "the Client has to ask for the room before it sends"
        assert older_writer(desk, release, operation, "claim") == ""
        gate.open.set()
        speaker.join(60)
        assert outcome
        assert True not in [FIELD in body.get("parameters", {}) for _, body in line.posts]
        line.held.clear()
        chat.say("room", "first", CALL)
        assert set(marks(desk, "first")) == {False}
        chat.arrived_once("room", "first")


# The question in the background


class Private(Chat):
    """A chat that was never in a room. A room would ask the Server the same question for its own needs."""

    def settle(self):
        reader = self.desk.knock()
        self.desk.decide(reader)
        self.reader = self.desk.register(reader, name="Other Side")
        self.dm = self.ask("open_dm", member_id=self.reader)["dm_id"]


def soon_marked(desk, chat, name, within=15):  # noqa: F811
    """Whether a private message gets the mark before long."""
    deadline, number = time.monotonic() + within, 0
    while time.monotonic() < deadline:
        number += 1
        chat.say("dm", f"{name} {number}", CALL)
        if marks(desk, f"{name} {number}") == [True]:
            chat.arrived_once("dm", f"{name} {number}")
            return True
        time.sleep(0.2)
    return False


def test_a_chat_with_private_messages_alone_gets_the_mark(desk, line):  # noqa: F811
    with desk.client():
        chat = Private(desk)
    line.posts.clear()
    with desk.client():
        assert soon_marked(desk, chat, "alone")
        assert not [path for path, _ in line.posts if path == COMMANDS]
        time.sleep(QUIET)
        asked = line.asked
        for number in range(5):
            chat.say("dm", f"more {number}", CALL)
            assert marks(desk, f"more {number}") == [True]
        assert line.asked == asked, "it asks for each connection, not for each message"


def test_nothing_waits_for_the_answer(desk, line):  # noqa: F811
    with desk.client():
        chat = Private(desk)
    gate = line.late = Gate()
    with desk.client():
        assert gate.reached.wait(15), "the Client has to ask on its own"
        chat.say("dm", "warm-up")
        start = time.monotonic()
        chat.say("dm", "early", CALL)
        assert time.monotonic() - start < 5
        assert marks(desk, "early") == [False]
        line.late = None
        gate.open.set()
        assert soon_marked(desk, chat, "later")


def test_a_late_answer_of_an_older_connection_does_not_count(desk, line):  # noqa: F811
    """The Server was put back while its yes was on the way."""
    with desk.client():
        chat = Private(desk)
    gate = line.late = Gate()
    with desk.client():
        assert gate.reached.wait(15), "the Client has to ask on its own"
        line.edits["GET", CAPABILITIES] = not_said(None)
        line.late, before = None, line.asked
        deadline = time.monotonic() + 30
        while line.asked == before and time.monotonic() < deadline:
            with line.guard:
                streams, line.streams[:] = list(line.streams), []
            for stream in streams:
                with contextlib.suppress(OSError):
                    stream.shutdown(socket.SHUT_RDWR)
            time.sleep(1)
        assert line.asked > before, "a new connection has to be asked again"
        gate.open.set()
        assert not soon_marked(desk, chat, "late", within=5)
