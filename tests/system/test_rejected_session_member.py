"""Rejecting a session also releases its member binding on the Server (#657).

Everything runs through published entry points: the Server and Client processes,
the owner CLI and the MCP tools. The Server's own answers decide each assertion.
A door between the Client and the Server decides when a chosen request or its answer
passes, so that each order of a rejection, a call and the release is made, not met.
"""

import asyncio
import io
import json
import select
import socket
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, suppress
from uuid import UUID, uuid4

import pytest
from teamup_client.ipc import ClientError, call

from tests.scenarios import _binding_handoff
from tests.scenarios._binding_handoff import Installation
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import Api, Server, allow, new_secret


class Hold:
    """One request that the door stops, before the Server gets it or before its answer."""

    def __init__(self, matches, at, drop):
        self.matches, self.at, self.drop = matches, at, drop
        self.arrived, self.go = threading.Event(), threading.Event()
        self.taken = False
        self.delivered = None  # Whether the Client got the answer, once that is known.


class Wire(io.RawIOBase):
    """One open connection, whose reads and writes end soon after ``end``.

    Shutting a socket down does not wake another thread's ``recv`` everywhere: on Windows
    it can wait on. So no wait here is longer than a moment, and then looks at ``ended``.
    """

    def __init__(self, connection):
        self.connection = connection
        self.ended = False
        connection.settimeout(0.1)

    def __repr__(self):
        return repr(self.connection)

    def end(self):
        self.ended = True
        with suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def _soon(self, act, data):
        while not self.ended:
            with suppress(TimeoutError):
                return act(data)
        raise ConnectionError("the door ended this connection")

    def readable(self):
        return True

    def readinto(self, buffer):
        return self._soon(self.connection.recv_into, buffer)

    def sendall(self, data):
        rest = memoryview(data)
        while rest:
            rest = rest[self._soon(self.connection.send, rest):]

    def gone(self):
        """Whether the other end has closed the connection, as far as it is known now."""
        ready = select.select([self.connection], [], [], 0)[0]
        return bool(ready) and not self.connection.recv(1, socket.MSG_PEEK)


class Door:
    """Carries the Client's HTTP requests to the Server, one at a time per connection."""

    def __init__(self, port):
        self.port = port
        self.tokens = {}  # Session key to the member credential it registered with.
        self.passed = []  # (method, path, token, status, whether the Client got the answer)
        self.refused = []  # (method, path, token) of what came while the Server was down.
        self.holds = []
        self.began = time.monotonic()
        self.events = []
        self.lock = threading.Lock()  # Guards ``closed``, ``sockets`` and which hold is taken.
        self.closed = False
        self.sockets = set()  # The open connections, on both sides.
        self.threads = []  # One for each connection; only the accept thread adds to it.
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.1)  # Closing it does not wake a waiting accept everywhere.
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        self.accepting = threading.Thread(target=self._accept, daemon=True)
        self.accepting.start()

    def close(self):
        """End every hold and connection, and check that no thread or socket is left."""
        with self.lock:
            self.closed = True
            for connection in self.sockets:
                connection.end()
        for hold in self.holds:
            hold.go.set()
        deadline = time.monotonic() + allow(10)
        self.accepting.join(allow(10))
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
        alive = [thread for thread in (self.accepting, *self.threads) if thread.is_alive()]
        assert not alive and not self.sockets, f"left {alive}, {self.sockets}{self.story()}"

    @contextmanager
    def _open(self, connection):
        """Keep a connection where ``close`` finds it; a closed door takes no new one."""
        with connection:
            wire = Wire(connection)
            with self.lock:
                if self.closed:
                    raise ConnectionError("the door is closed")
                self.sockets.add(wire)
            try:
                yield wire, io.BufferedReader(wire)
            finally:
                with self.lock:
                    self.sockets.remove(wire)

    def note(self, event):
        self.events.append(f"{time.monotonic() - self.began:8.3f} s  {event}")

    def story(self):
        """What passed the door last, without any credential."""
        return "\nAt the door:\n" + "\n".join(self.events[-60:])

    def hold(self, method, path, token=None, *, at="request", drop=False):
        """Stop the next such request. ``token`` is the credential it must carry."""
        hold = Hold(
            lambda *seen: seen[:2] == (method, path) and token in (None, seen[2]), at, drop
        )
        self.holds.append(hold)
        return hold

    async def until(self, reached, what, seconds=60):
        """Poll, so that a wait that ends too late can say what happened instead."""
        deadline = time.monotonic() + allow(seconds)
        while not (value := reached()):
            assert time.monotonic() < deadline, f"no {what} in {allow(seconds)} s{self.story()}"
            await asyncio.sleep(0.02)
        return value

    def answers(self, method, path, token=None):
        return [
            (status, delivered) for *request, sent_token, status, delivered in list(self.passed)
            if request == [method, path] and token in (None, sent_token)
        ]

    def _accept(self):
        with self.listener:
            while not self.closed:
                with suppress(TimeoutError):
                    client, _ = self.listener.accept()
                    self.threads.append(
                        threading.Thread(target=self._serve, args=(client,), daemon=True)
                    )
                    self.threads[-1].start()

    def _serve(self, connection):
        with suppress(OSError), self._open(connection) as (client, requests):
            while self._exchange(client, requests):
                pass

    def _exchange(self, client, requests):
        head, first, headers = self._head(requests)
        if not head:
            return False
        body = self._exactly(requests, int(headers.get("content-length", 0)))
        method, target, _ = first.split(" ", 2)
        path = target.partition("?")[0].removeprefix("/v1")
        token = headers.get("authorization", "").removeprefix("Bearer ")
        if (method, path) == ("POST", "/members"):
            enrolled = json.loads(body)
            self.tokens[enrolled["session_key"]] = enrolled["member_token"]
        with self.lock:
            hold = next(
                (h for h in self.holds if not h.taken and h.matches(method, path, token)), None
            )
            if hold is not None:
                hold.taken = True
        delivered = False
        try:
            delivered = self._answer(client, hold, head + body, method, path, token)
        finally:
            if hold is not None:
                hold.delivered = delivered
        return delivered

    def _answer(self, client, hold, request, method, path, token):
        """Carry one request and its answer; say whether the Client got the answer."""
        if hold is not None and hold.at == "request":
            self._stop(hold, client, f"{method} {path}")
        # Only now: the Server closes a connection that stays idle while a request is held.
        # One that is down refuses this, and the Client's connection just ends.
        try:
            connection = socket.create_connection(("127.0.0.1", self.port))
        except OSError:
            self.refused.append((method, path, token))
            raise
        with self._open(connection) as (server, answers):
            server.sendall(request)
            head, first, headers = self._head(answers)
            if not head:
                return False
            status = int(first.split(" ")[1])
            if headers.get("content-type", "").startswith("text/event-stream"):
                self._stream(client, server, answers, head)
                return False
            body = self._body(answers, headers, status)
            if hold is not None and hold.at == "answer":
                self._stop(hold, client, f"answer {status} to {method} {path}")
        delivered = False
        # A Client that gave up on the answer has closed or reset its connection by now.
        with suppress(OSError):
            if not client.gone() and (hold is None or not hold.drop):
                client.sendall(head + body)
                delivered = True
        self.passed.append((method, path, token, status, delivered))
        thread = next((key for key, value in list(self.tokens.items()) if value == token), None)
        self.note(
            f"{method} {path} of {thread or 'the account'}: {status}"
            + ("" if delivered else ", and the Client did not get this answer")
        )
        return delivered

    def _stop(self, hold, client, what):
        """Hold it for as long as the test needs, however slow the machine is.

        The Client gives up when it reads nothing for its read limit. An interim response
        is something to read, and HTTP lets any number of them come before the answer.
        """
        self.note(f"held: {what}")
        hold.arrived.set()
        while not hold.go.wait(1):
            with suppress(OSError):
                client.sendall(b"HTTP/1.1 102 Processing\r\n\r\n")
        self.note(f"let go: {what}")

    @staticmethod
    def _head(stream):
        lines = []
        while (line := stream.readline()) not in (b"\r\n", b""):
            lines.append(line)
        if not line or not lines:
            return b"", "", {}
        first, *fields = (item.decode("latin-1").strip() for item in lines)
        headers = {
            name.strip().lower(): value.strip()
            for name, _, value in (field.partition(":") for field in fields)
        }
        return b"".join([*lines, line]), first, headers

    @staticmethod
    def _exactly(stream, size):
        """That many bytes; a connection that ends before them is an error of its own."""
        data = stream.read(size)
        if len(data) < size:
            raise ConnectionError("the connection ended early")
        return data

    @classmethod
    def _body(cls, stream, headers, status):
        if headers.get("transfer-encoding", "").lower() != "chunked":
            assert "content-length" in headers or status in (204, 304), headers
            return cls._exactly(stream, int(headers.get("content-length", 0)))
        parts = []
        while True:
            size = stream.readline() or cls._exactly(stream, 1)
            parts += [size, cls._exactly(stream, int(size, 16) + 2)]
            if int(size, 16) == 0:
                return b"".join(parts)

    @staticmethod
    def _stream(client, server, answers, head):
        def copy():
            with suppress(OSError):
                client.sendall(head)
                while data := answers.read1(65536):
                    client.sendall(data)
            client.end()

        copying = threading.Thread(target=copy, daemon=True)
        copying.start()
        with suppress(OSError):
            while client.read(65536):
                pass
        server.end()
        copying.join()


@pytest.fixture
def stack(ws):
    """A Server and a Client that reaches it through a door."""
    doors = []

    def start(name):
        server, client, _ = account_stack(ws, name)
        doors.append(Door(server.port))
        config = json.loads(client.config_path.read_text())
        config["server_url"] = doors[-1].url
        client.config_path.write_text(json.dumps(config))
        return server, client, doors[-1]

    yield start
    for door in doors:
        door.close()


def account_stack(ws, name):
    server = Server(ws, {})
    password = new_secret()
    account_cli(server, "create", name, password=password)
    server.start()
    with closing(Api(server.url, trust_env=False)) as api:
        token = api.call(
            "POST", "/v1/auth/login", json={"username": name, "password": password}
        )["access_token"]
    return server, Installation(ws, "codex-one", server, token, codex_mode="fallback"), token


async def server_view(witness, member_id):
    """What the Server says about the member's binding, read by another session."""
    members = (await witness("binding_status"))["account_members"]
    return next(member for member in members if member["member_id"] == member_id)


async def session_row(client, thread):
    rows = json.loads(await client.owner("sessions"))["sessions"]
    return next(row for row in rows if row["session_key"] == thread)


def release_path(member_id):
    return f"/account/members/{member_id}/release"


async def released(client, door, member_id, thread):
    """Wait until the Server made the release and the Client, told so, owes it no longer.

    A Client that does not get the Server's answer keeps the release owed for a quiet
    period of minutes, as the contract says. This says so instead of waiting for it.
    """
    answers = await door.until(
        lambda: door.answers("POST", release_path(member_id)), "release at the Server"
    )
    assert answers == [(200, True)], f"(status, delivered) is {answers}{door.story()}"
    deadline = time.monotonic() + allow(30)
    while "server_release" in (row := await session_row(client, thread)):
        assert time.monotonic() < deadline, f"still owed after its answer: {row}{door.story()}"
        await asyncio.sleep(0.05)


async def held_was_delivered(door, held):
    """The order was made only if the Client still waited when the door let go."""
    await door.until(lambda: held.delivered is not None, "end of the held exchange")
    assert held.delivered, f"the Client had given up on the held exchange{door.story()}"


async def connect_again(server, door, witness, member_id, token):
    """Restart the Server so that the Client surely replaces the member's binding.

    The Client does that when it asks for the member while the Server is down. If the Server
    is back sooner, the binding stays as it was, so the Server waits here for that question.
    """
    await asyncio.to_thread(server.stop)
    await door.until(lambda: (*CHECK, token) in door.refused, "member check without a Server")
    await asyncio.to_thread(server.start)

    async def connected():
        while True:
            try:
                view = await server_view(witness, member_id)
                if view["bound"] and view["wake_connected"]:
                    return
            except AssertionError:
                pass  # The Client is still connecting again.
            await asyncio.sleep(0.2)

    await asyncio.wait_for(connected(), allow(30))


async def enter_room(call, room, *, join):
    if join:
        await call("join_room", room_id=room)
    board = await call("get_board", room_id=room)
    await call("ack_board", room_id=room, version=board["version"])


def test_rejecting_a_session_releases_its_member_and_survives_restarts(stack):
    server, client, door = stack("owner657")
    target, witness_thread, successor = str(uuid4()), str(uuid4()), str(uuid4())
    seen = {}

    async def reject_and_inspect():
        async with (
            client.session(thread=target) as rejected,
            client.session(thread=witness_thread) as witness,
            client.session(thread=successor) as next_session,
        ):
            member_id = (
                await rejected("register", name="Rejected role", description="Is rejected.")
            )["member_id"]
            await witness("register", name="Witness", description="Asks the Server.")
            room = (await witness("create_room", name="Room 657"))["room_id"]
            await enter_room(witness, room, join=False)
            await enter_room(rejected, room, join=True)
            await rejected(
                "send_message", room_id=room, client_message_id="before", text="before"
            )
            before = await server_view(witness, member_id)
            assert before["bound"] and before["wake_connected"]
            assert before["bound_session_key"] == target

            decision = json.loads(
                await client.owner("sessions", "reject", client.name, target)
            )

            # The Client refuses the rejected session, as it always did.
            for operation, params in (
                ("list_rooms", {}),
                ("read_messages", {"room_id": room}),
                ("send_message", {"room_id": room, "client_message_id": "after", "text": "after"}),
                ("binding_status", {}),
                ("register", {"name": "Again", "description": "Tries again."}),
            ):
                await rejected(operation, error="unauthorized", **params)

            # The worker makes the release; the Server then no longer counts the
            # session as the member's holder.
            await released(client, door, member_id, target)
            after = await server_view(witness, member_id)
            assert not after["bound"] and not after["wake_connected"]
            assert after["bound_session_key"] is None
            assert after["binding_epoch"] == before["binding_epoch"] + 1
            # The owner's answer came before the Server was asked.
            assert decision == {"state": "rejected", "server_release": "pending"}
            # The member itself stays in its rooms, as the release contract says.
            roster = (await witness("list_room_members", room_id=room))["members"]
            assert member_id in {member["member_id"] for member in roster}
            texts = [m["text"] for m in (await witness("read_messages", room_id=room))["messages"]]
            assert texts == ["before"]
            # Only an unbound member accepts a new session without force.
            await next_session("connect_binding", member_id=member_id)
            taken = await server_view(witness, member_id)
            assert taken["bound"] and taken["bound_session_key"] == successor
            await next_session("release_binding")
            seen.update(member_id=member_id, room=room, epoch=taken["binding_epoch"] + 1)

    async def after_restart():
        async with (
            client.session(thread=target) as rejected,
            client.session(thread=witness_thread) as witness,
        ):
            await rejected("list_rooms", error="unauthorized")
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and not view["wake_connected"]
            assert view["binding_epoch"] == seen["epoch"]
            row = await session_row(client, target)
            assert row["state"] == "rejected" and "server_release" not in row

            # Approving again restores the local approval only: the member was released.
            assert json.loads(
                await client.owner("sessions", "approve", client.name, target)
            ) == {"state": "approved"}
            assert (await session_row(client, target))["state"] == "unbound"
            await rejected("list_rooms", error="binding_unbound")
            assert (await rejected("binding_status"))["bound_member"] is None
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and view["binding_epoch"] == seen["epoch"]

    client.start()
    asyncio.run(asyncio.wait_for(reject_and_inspect(), allow(90)))
    client.power_off()
    server.restart()
    client.start()
    asyncio.run(asyncio.wait_for(after_restart(), allow(90)))


def test_a_release_the_server_could_not_take_is_owed_until_it_is_made(stack):
    server, client, door = stack("owed657")
    target, witness_thread = str(uuid4()), str(uuid4())
    seen = {}

    async def enroll():
        async with client.session(thread=target) as rejected:
            seen["member_id"] = (
                await rejected("register", name="Rejected role", description="Is rejected.")
            )["member_id"]

    async def reject_offline():
        seen["decision"] = json.loads(
            await client.owner("sessions", "reject", client.name, target)
        )
        seen["row"] = await session_row(client, target)
        async with client.session(thread=target) as rejected:
            # The local rejection does not wait for the Server.
            await rejected("list_rooms", error="unauthorized")

    async def owed():
        return (await session_row(client, target)).get("server_release")

    async def inspect():
        await released(client, door, seen["member_id"], target)
        async with client.session(thread=witness_thread) as witness:
            await witness("register", name="Witness", description="Asks the Server.")
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and not view["wake_connected"]

    client.start()
    asyncio.run(asyncio.wait_for(enroll(), allow(60)))
    server.stop()
    asyncio.run(asyncio.wait_for(reject_offline(), allow(60)))
    # The owed release is durable: a new Client process makes it once the Server answers.
    client.power_off()
    client.start()
    still_owed = asyncio.run(owed())
    server.start()
    asyncio.run(asyncio.wait_for(inspect(), allow(150)))
    # While the Server could not be asked, the Client said the release was owed.
    assert seen["decision"] == {"state": "rejected", "server_release": "pending"}
    assert seen["row"]["server_release"] == still_owed == "pending"


UNAPPROVED = "not_found: Unknown or unapproved session"
UNAVAILABLE = "not_found: Local session is unavailable"
UNREADABLE = "command_result_unavailable: The command committed but its result is unavailable"
CHECK, CAPABILITIES = ("GET", "/members/me"), ("GET", "/sync/capabilities")
MEMBERSHIP, MESSAGE = ("GET", "/rooms/{room}/membership-state"), ("POST", "/room-commands")
RESULT = ("GET", "/rooms/{room}/messages")


@pytest.mark.parametrize(
    ("request_held", "at", "until", "answer", "posted"),
    [
        # The owner rejects while the send is stopped here. It goes on before the release
        # reaches the Server ("rejected"), or after the Server made it ("released").
        pytest.param(CHECK, "request", "rejected", UNAPPROVED, False, id="check-then-release"),
        pytest.param(CHECK, "request", "released", UNAPPROVED, False, id="release-then-check"),
        pytest.param(CHECK, "answer", "released", UNAPPROVED, False, id="release-then-checked"),
        pytest.param(
            CAPABILITIES, "answer", "released", UNAVAILABLE, False, id="release-then-capabilities"
        ),
        pytest.param(
            MEMBERSHIP, "answer", "released", UNAVAILABLE, False, id="release-then-membership"
        ),
        # Between the release's read of the binding and the release itself.
        pytest.param(MESSAGE, "request", "rejected", UNREADABLE, True, id="message-then-release"),
        pytest.param(MESSAGE, "request", "released", UNAPPROVED, False, id="release-then-message"),
        # The Server took the message before the release.
        pytest.param(MESSAGE, "answer", "released", UNREADABLE, True, id="release-then-posted"),
        pytest.param(RESULT, "answer", "released", UNREADABLE, True, id="release-then-result"),
    ],
)
def test_rejecting_while_the_session_is_sending_leaves_no_bound_member(
    stack, request_held, at, until, answer, posted
):
    _, client, door = stack("race657")
    thread, witness_thread = str(uuid4()), str(uuid4())

    async def exercise():
        async with (
            client.session(thread=witness_thread) as witness,
            client.session(thread=thread) as rejected,
        ):
            await witness("register", name="Witness", description="Asks the Server.")
            room = (await witness("create_room", name="Race 657"))["room_id"]
            await enter_room(witness, room, join=False)
            member_id = (
                await rejected("register", name="Racer", description="Is rejected.")
            )["member_id"]
            await enter_room(rejected, room, join=True)
            before = await server_view(witness, member_id)
            method, path = request_held
            held = door.hold(method, path.format(room=room), door.tokens[thread], at=at)

            async def attempt():
                try:
                    result = await rejected(
                        "send_message", room_id=room, client_message_id="race", text="race"
                    )
                except AssertionError as refused:
                    _, content = refused.args[0]
                    return content[0].text
                return f"a result: {result}"

            send = asyncio.create_task(attempt())
            await door.until(held.arrived.is_set, "request to hold")
            release = door.hold("POST", release_path(member_id))
            decision = json.loads(
                await client.owner("sessions", "reject", client.name, thread)
            )
            door.note(f"the owner's rejection answered {decision}")
            await door.until(release.arrived.is_set, "release request")
            if until == "released":
                release.go.set()
                await released(client, door, member_id, thread)
            held.go.set()
            found = {"answer": await send}
            door.note(f"the send answered {found['answer']}")
            release.go.set()
            await released(client, door, member_id, thread)
            await held_was_delivered(door, held)
            # Nothing is accepted for the member once the rejection has answered.
            await rejected(
                "send_message", room_id=room, client_message_id="late", text="late",
                error="unauthorized",
            )
            view = await server_view(witness, member_id)
            messages = (await witness("read_messages", room_id=room, limit=100))["messages"]
            found |= {
                "posted": [message["text"] for message in messages],
                "bound": view["bound"],
                "wake_connected": view["wake_connected"],
                "releases": view["binding_epoch"] - before["binding_epoch"],
                "decision": decision,
            }
            assert before["bound"], before
            assert found == {
                "answer": answer,
                "posted": ["race"] if posted else [],
                "bound": False,
                "wake_connected": False,
                "releases": 1,
                "decision": {"state": "rejected", "server_release": "pending"},
            }, f"found {found}{door.story()}"

    client.start()
    asyncio.run(asyncio.wait_for(exercise(), allow(120)))


@pytest.mark.parametrize("answered", ["refused", "lost_before", "lost_after"])
def test_a_reconnect_does_not_end_a_request_from_before(stack, monkeypatch, answered):
    """A reconnect replaces the binding of a session that nobody rejected. The Client still
    records a refusal that arrives afterwards, so the member can read the Board and go on. If
    the answer is lost, the member still hears the state of its own request, and the same one
    whether the Client notices that before or after it has connected again (#1001)."""
    server, client, door = stack("reconnect1001")
    thread, witness_thread = str(uuid4()), str(uuid4())
    results = []

    class Session(_binding_handoff.ClientSession):
        """Keeps each tool result whole: the session helper returns no metadata of a failure."""

        async def call_tool(self, *args, **kwargs):
            results.append(await super().call_tool(*args, **kwargs))
            return results[-1]

    monkeypatch.setattr(_binding_handoff, "ClientSession", Session)

    async def exercise():
        async with (
            client.session(thread=witness_thread) as witness,
            client.session(thread=thread) as sender,
        ):
            await witness("register", name="Witness", description="Leads the room.")
            room = (await witness("create_room", name="Reconnect 1001"))["room_id"]
            await enter_room(witness, room, join=False)
            member_id = (
                await sender("register", name="Sender", description="Stays approved.")
            )["member_id"]
            await enter_room(sender, room, join=True)
            if answered == "refused":
                await witness(
                    "publish_board", room_id=room, expected_version=1, rules="New", protocol="New"
                )
                await enter_room(witness, room, join=False)
            method, path = MESSAGE
            held = door.hold(
                method, path, door.tokens[thread], at="answer", drop=answered != "refused"
            )

            async def attempt():
                try:
                    result = await sender(
                        "send_message", room_id=room, client_message_id="early", text="early"
                    )
                except AssertionError as refused:
                    _, content = refused.args[0]
                    [failed] = [row for row in results if row.content is content]
                    return content[0].text, failed.meta
                return f"a result: {result}", None

            send = asyncio.create_task(attempt())
            await door.until(held.arrived.is_set, "answer to hold")
            if answered == "lost_before":
                held.go.set()
                await send
            await connect_again(server, door, witness, member_id, door.tokens[thread])
            held.go.set()
            answer, meta = await send
            if answered == "refused":
                assert answer.startswith("board_ack_required:"), f"found {answer}{door.story()}"
                await enter_room(sender, room, join=False)
                order = ["next", "early"]  # The refused one goes out only when asked again.
            else:
                assert answer.startswith("command_outcome_unknown:"), (
                    f"found {answer}{door.story()}"
                )
                # The chat reads the state as a sentence. The data is beside the text, not in it.
                assert "{" not in answer and "State: unknown." in answer, f"found {answer}"
                state = dict((meta or {}).get("disposition") or {})
                reference = state.pop("operation_ref", None)
                assert state == {
                    "state": "unknown", "reason": "outcome_unknown",
                    "holds_slot": True, "can_retry": True,
                    "can_withdraw": False, "can_stop_trying": False,
                }
                # The reference is only in the result's metadata.
                assert str(UUID(reference)) == reference and reference not in answer
                order = ["early", "next"]  # The same request recovers its receipt.
            for text in order:
                await sender("send_message", room_id=room, client_message_id=text, text=text)
            messages = (await witness("read_messages", room_id=room, limit=100))["messages"]
            posted = [m["text"] for m in messages if m["sender_member_id"] == member_id]
            assert posted == order, f"found {posted}{door.story()}"

    client.start()
    asyncio.run(asyncio.wait_for(exercise(), allow(120)))


# What spoils the Client's record of the lost send while its answer is held, and what undoes it.
SPOILED = {
    "unreadable": (  # No valid text: SQLite itself refuses to read the row.
        "UPDATE room_commands SET created_at = CAST(x'ff' AS TEXT) WHERE kind = 'send_message'",
        "UPDATE room_commands SET created_at = NULL WHERE kind = 'send_message'",
    ),
    "no_reference": (  # Readable, but not a reference.
        "UPDATE room_commands SET operation_ref = 'broken' WHERE kind = 'send_message'",
        "UPDATE room_commands SET operation_ref = lower(hex(randomblob(16))) WHERE kind = 'send_message'",
    ),
    "ambiguous": (  # A second current message of the same chat under the same key.
        None,
        "DELETE FROM room_commands WHERE operation_id = 'second'",
    ),
}


def spoil(client, change, *, undo=False):
    """Change the Client's stored commands behind its back."""
    with closing(sqlite3.connect(str(client.socket_path) + ".rooms.sqlite3", timeout=30)) as db, db:
        if SPOILED[change][undo] is None:
            names = [row[1] for row in db.execute("PRAGMA table_info(room_commands)")]
            other = {"operation_id": "'second'", "retry_key": "'second'", "blocked": "1",
                     "operation_ref": "lower(hex(randomblob(16)))"}
            db.execute(
                f"INSERT INTO room_commands ({', '.join(names)}) "
                f"SELECT {', '.join(other.get(name, name) for name in names)} "
                "FROM room_commands WHERE kind = 'send_message'"
            )
            return
        assert db.execute(SPOILED[change][undo]).rowcount == 1


@pytest.mark.parametrize(
    "change", ["none", "reconnect", "rejected", "taken_over", "unreadable", "no_reference", "ambiguous"]
)
def test_a_lost_send_names_its_message_only_while_the_chat_may_control_it(stack, change):
    """The answer to a send whose outcome is unknown is what ``message_status`` says at that
    moment, also after a reconnect. A chat that was rejected or taken over between the send
    and its answer gets no reference, and neither does its successor. If the Client can't read
    its record then, or finds two, it answers as before, without a reference
    (docs/modules/room-sync.md, "Reading failures", #1001)."""
    server, client, door = stack("reference1001")
    thread, successor, witness_thread = str(uuid4()), str(uuid4()), str(uuid4())

    async def local(method, params, session=thread):
        """One call as the MCP adapter makes it, with the whole error the Client answers."""
        return await call(
            client.socket_path, client.install_key, method, params, {"id": session, "kind": "codex"}
        )

    async def no_control(session):
        with pytest.raises(ClientError) as refused:
            await local("message_status", {"room_id": room, "client_message_id": "lost"}, session)
        assert refused.value.code in {"not_found", "unauthorized"}, refused.value

    async def exercise():
        nonlocal room
        async with (
            client.session(thread=witness_thread) as witness,
            client.session(thread=thread) as sender,
            client.session(thread=successor) as second,
        ):
            await witness("register", name="Witness", description="Leads the room.")
            room = (await witness("create_room", name="Reference 1001"))["room_id"]
            await enter_room(witness, room, join=False)
            member_id = (
                await sender("register", name="Sender", description="Loses one answer.")
            )["member_id"]
            await enter_room(sender, room, join=True)
            assert (await second("binding_status"))["bound_member"] is None
            token = door.tokens[thread]
            held = door.hold(*MESSAGE, token, at="answer", drop=True)
            send = asyncio.create_task(local(
                "send_message", {"room_id": room, "client_message_id": "lost", "text": "lost"}
            ))
            await door.until(held.arrived.is_set, "answer to hold")
            if change == "reconnect":
                await connect_again(server, door, witness, member_id, token)
                await sender("binding_status")  # The Client has verified the chat again.
            elif change == "rejected":
                await client.owner("sessions", "reject", client.name, thread)
                await released(client, door, member_id, thread)
            elif change == "taken_over":
                await second(
                    "connect_binding", member_id=member_id, force=True, connect_wake=False
                )
            elif change in SPOILED:
                spoil(client, change)
            assert not send.done(), "the send ended before its answer was lost"
            held.go.set()
            with pytest.raises(ClientError) as lost:
                await send
            error = lost.value
            assert error.code == "command_outcome_unknown", f"found {error}{door.story()}"
            assert error.message.startswith("The room command outcome is unknown"), error.message
            unknown = {
                "state": "unknown", "reason": "outcome_unknown", "holds_slot": True, "can_retry": True,
                "can_withdraw": False, "can_stop_trying": False,
            }
            if change in {"none", "reconnect"}:
                status = await local(
                    "message_status", {"room_id": room, "client_message_id": "lost"}
                )
                assert status["operation_ref"]
                assert error.disposition == status == unknown | {"operation_ref": status["operation_ref"]}
            elif change in SPOILED:
                assert error.disposition == unknown
                with pytest.raises(ClientError):  # The record really can't be used now.
                    await local("message_status", {"room_id": room, "client_message_id": "lost"})
                spoil(client, change, undo=True)
                status = await local(
                    "message_status", {"room_id": room, "client_message_id": "lost"}
                )
                assert status == unknown | {"operation_ref": status["operation_ref"]}
                assert status["operation_ref"]
            else:
                # A rejected chat hears no state at all any more.
                assert error.disposition == (None if change == "rejected" else unknown)
                await no_control(thread)
                await no_control(successor)
            messages = (await witness("read_messages", room_id=room, limit=100))["messages"]
            assert [m["text"] for m in messages if m["sender_member_id"] == member_id] == ["lost"]

    room = None
    client.start()
    asyncio.run(asyncio.wait_for(exercise(), allow(150)))


def test_rejecting_while_six_sends_are_queued_posts_none_that_was_still_waiting(stack):
    _, client, door = stack("queue657")
    thread, witness_thread = str(uuid4()), str(uuid4())

    async def exercise():
        async with (
            client.session(thread=witness_thread) as witness,
            client.session(thread=thread) as rejected,
        ):
            await witness("register", name="Witness", description="Asks the Server.")
            room = (await witness("create_room", name="Queue 657"))["room_id"]
            await enter_room(witness, room, join=False)
            member_id = (
                await rejected("register", name="Sender", description="Is rejected.")
            )["member_id"]
            await enter_room(rejected, room, join=True)
            method, path = MESSAGE
            posts = method, path, door.tokens[thread]
            held = door.hold(*posts)

            async def attempt(number):
                try:
                    result = await rejected(
                        "send_message", room_id=room, client_message_id=f"race-{number}",
                        text=f"race-{number}",
                    )
                except AssertionError as refused:
                    _, content = refused.args[0]
                    return content[0].text
                return f"a result: {result}"

            checks = *CHECK, door.tokens[thread]
            checked = len(door.answers(*checks))
            sends = [asyncio.create_task(attempt(number)) for number in range(6)]
            await door.until(held.arrived.is_set, "message to hold")
            # Each send is checked once and then waits its turn. One that the rejection found
            # before that would answer "unauthorized" or "unapproved", which fails below.
            await door.until(
                lambda: len(door.answers(*checks)) - checked >= 6, "check of all six sends"
            )
            release = door.hold("POST", release_path(member_id))
            await client.owner("sessions", "reject", client.name, thread)
            await door.until(release.arrived.is_set, "release request")
            held.go.set()
            answers = await asyncio.gather(*sends)
            release.go.set()
            await released(client, door, member_id, thread)
            await held_was_delivered(door, held)
            messages = (await witness("read_messages", room_id=room, limit=100))["messages"]
            view = await server_view(witness, member_id)
            # The Client sends one at a time: the Server has the first, and no other left.
            posted = [message["text"] for message in messages]
            found = answers, posted, view["bound"], view["wake_connected"]
            assert len(posted) == 1 and found[2:] == (False, False), f"found {found}{door.story()}"
            first = answers.pop(int(posted[0].removeprefix("race-")))
            assert first == UNREADABLE and answers == [UNAVAILABLE] * 5, f"found {found}{door.story()}"

    client.start()
    asyncio.run(asyncio.wait_for(exercise(), allow(120)))


def test_a_release_whose_answer_is_lost_stays_owed_and_is_made_once(stack):
    _, client, door = stack("lost657")
    thread, witness_thread = str(uuid4()), str(uuid4())

    async def exercise():
        async with (
            client.session(thread=witness_thread) as witness,
            client.session(thread=thread) as rejected,
        ):
            await witness("register", name="Witness", description="Asks the Server.")
            member_id = (
                await rejected("register", name="Rejected role", description="Is rejected.")
            )["member_id"]
            before = await server_view(witness, member_id)
            assert before["bound"], before
            lost = door.hold("POST", release_path(member_id), at="answer", drop=True)
            await client.owner("sessions", "reject", client.name, thread)
            await door.until(lost.arrived.is_set, "answer to the release")
            reads = "GET", "/members/me", door.tokens[thread]
            read = len(door.answers(*reads))
            lost.go.set()
            # The retry reads the credential, finds it refused, and sends no second release.
            answers = await door.until(
                lambda: door.answers(*reads)[read:], "retry of the release"
            )
            row, view = await session_row(client, thread), await server_view(witness, member_id)
            found = {
                "retry": answers,
                "release": door.answers("POST", release_path(member_id)),
                "row": (row["state"], row.get("server_release")),
                "bound": view["bound"],
                "wake_connected": view["wake_connected"],
                "releases": view["binding_epoch"] - before["binding_epoch"],
            }
            assert found == {
                "retry": [(401, True)],
                "release": [(200, False)],
                "row": ("rejected", "pending"),
                "bound": False,
                "wake_connected": False,
                "releases": 1,
            }, f"found {found}{door.story()}"

    client.start()
    asyncio.run(asyncio.wait_for(exercise(), allow(120)))


def test_a_release_that_lands_after_an_approval_is_learned_from_the_server(ws):
    server, client, account = account_stack(ws, "late657")
    target, witness_thread = str(uuid4()), str(uuid4())
    seen = {}

    def release(epoch, **expect):
        """The worker's own request: the owner route, at the epoch it read, no override."""
        with closing(Api(server.url, trust_env=False)) as api:
            return api.call(
                "POST", f"/v1/account/members/{seen['member_id']}/release", account,
                json={"binding_epoch": epoch, "owner_override": False}, **expect,
            )

    async def enroll():
        async with (
            client.session(thread=target) as session,
            client.session(thread=witness_thread) as witness,
        ):
            seen["member_id"] = (
                await session("register", name="Approved again", description="Is restored.")
            )["member_id"]
            await witness("register", name="Witness", description="Asks the Server.")
            seen["epoch"] = (await server_view(witness, seen["member_id"]))["binding_epoch"]

    async def reject_then_approve():
        seen["rejected"] = json.loads(
            await client.owner("sessions", "reject", client.name, target)
        )
        seen["approved"] = json.loads(
            await client.owner("sessions", "approve", client.name, target)
        )
        seen["row"] = await session_row(client, target)

    async def inspect():
        async with (
            client.session(thread=target) as session,
            client.session(thread=witness_thread) as witness,
        ):
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and view["binding_epoch"] == seen["epoch"] + 1
            # The approved session's next call learns of the release from the Server.
            await session("list_rooms", error="binding_unbound")
            row = await session_row(client, target)
            assert row["state"] == "unbound" and "server_release" not in row
            assert (await session("binding_status"))["bound_member"] is None
            # It reconnects, and the same late request can no longer touch its binding.
            await session("connect_binding", member_id=seen["member_id"])
            assert release(seen["epoch"], error="binding_changed") == 409
            view = await server_view(witness, seen["member_id"])
            assert view["bound"] and view["bound_session_key"] == target
            assert view["binding_epoch"] == seen["epoch"] + 2
            await session("list_rooms")
            assert (await session_row(client, target))["state"] == "approved"

    client.start()
    asyncio.run(asyncio.wait_for(enroll(), allow(60)))
    server.stop()
    # Both decisions are answered from local state while the Server answers nothing.
    asyncio.run(asyncio.wait_for(reject_then_approve(), allow(60)))
    assert seen["rejected"] == {"state": "rejected", "server_release": "pending"}
    assert seen["approved"] == {"state": "approved"}
    assert seen["row"]["state"] == "approved" and "server_release" not in seen["row"]
    server.start()
    # A release request sent before the approval reaches the Server only now.
    assert release(seen["epoch"])["released"] is True
    asyncio.run(asyncio.wait_for(inspect(), allow(90)))
