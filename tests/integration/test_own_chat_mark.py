"""When a message goes out as "from a chat of its own" (#983, the mark).

Contract: docs/modules/member-origin.md. The adapter, the Client and the Server are real. The
adapter runs with the arguments, the environment and the ``_meta`` that the app gives it. What the
Client sends is read at the relay in front of the Server, and what the adapter sends at a socket in
front of the Client. The older Server and the older Client are the real v0.5.3.

The Server's side of the mark has its own tests.
"""

import asyncio
import contextlib
import json
import os
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing, contextmanager
from threading import Event, Thread
from uuid import uuid4

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client.ipc import ClientError, call
from teamup_client.wake_driver import HARNESS_KINDS
from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import (
    ENROLL,
    PROVISION,
    Desk,
    configure,
    desk,  # noqa: F401 - a fixture
    install,
    posix_workers,
    relayed,
    worker_desk,  # noqa: F401 - a fixture
)
from test_worker_client_loss import client, lab  # noqa: F401 - lab is a fixture

from tests._env import minimal_env, short_socket_dir
from tests._old_release import V0_5_3, client_paths, server_paths, unpack
from tests._source import MCP_PYTHONPATH

CALL, LAUNCH = "call", "launch"

# The list: which app gets the mark, and where its session ID has to come from. A change of the
# contract's list is a change of this line.
ON_THE_LIST = {("codex", CALL)}

FIELD = "from_own_chat"
CAPABILITIES = "/v1/sync/capabilities"
COMMANDS = "/v1/room-commands"
PASSWORD = "a sufficiently long password"
PLACES = pytest.mark.parametrize("place", ["room", "dm"])
posix_socket = pytest.mark.skipif(os.name != "posix", reason="reads the adapter's Unix socket")


# One chat, with a room and a private conversation


class Chat:
    def __init__(self, desk, kind="codex", install="ordinary", session=None, decide=True):  # noqa: F811
        self.desk, self.kind, self.install = desk, kind, install
        self.session = session or str(uuid4())
        if decide:
            with pytest.raises(ClientError) as refused:
                self.ask("list_rooms")
            # A signed-in ordinary chat joins by itself, a stray one of a worker installation waits (joining.md).
            assert refused.value.code == ("session_pending" if install == "workers" else "not_registered")
            desk.decide(self.session, install=install, **({} if install == "workers" else {"owner_decision": True}))
        self.member = self.ask("register", name="Careful Reader", description="Reads.")["member_id"]
        self.settle()

    @property
    def key(self):
        config = json.loads(self.desk.dev.config_path.read_text())
        key, = (item["binding_key"] for item in [*config["installs"], *config["bindings"]]
                if item["harness_instance_id"] == self.install)
        return key

    def ask(self, method, source=None, **params):
        """A call as an adapter makes it. Without a source, as every released adapter."""
        reference = {"kind": self.kind, "id": self.session} | ({"id_source": source} if source else {})
        return asyncio.run(call(self.desk.dev.socket_path, self.key, method, params, reference))

    def settle(self):
        reader = self.desk.knock()
        self.desk.decide(reader)
        self.reader = self.desk.register(reader, name="Other Side")
        self.room, self.elsewhere = (self.ask("create_room", name=name)["room_id"] for name in ("Review", "Elsewhere"))
        self.acknowledge(self.room)
        self.dm = self.ask("open_dm", member_id=self.reader)["dm_id"]

    def meet_the_server(self):
        """After a start: a command in another room reads what this Server says that it knows."""
        self.acknowledge(self.elsewhere)

    def can_mark(self, within=15):
        """After a start: until the Client has heard a clear yes there is no mark, and no message waits for it.

        Before its connection is up, the Client may also say that the Server is unavailable.
        """
        deadline = time.monotonic() + within
        while True:
            key = f"can mark {uuid4()}"
            try:
                self.say("dm", key, CALL)
                if marks(self.desk, key)[-1]:
                    return
            except ClientError as error:
                if error.code not in ("not_sent", "unavailable"):
                    raise
            assert time.monotonic() < deadline, "the Client never marked a message after its start"
            time.sleep(0.2)

    def say_as_told(self, place, key, source=None):
        """Right after a start a message may not get out. Then the Client says to send the same one again."""
        try:
            return self.say(place, key, source)
        except ClientError as error:
            if error.code != "not_sent":
                raise
            return self.say(place, key, source)

    def acknowledge(self, room):
        self.ask("ack_board", room_id=room, version=self.ask("get_board", room_id=room)["version"])

    def meet_the_server_without(self, place, desk):  # noqa: F811
        """The same, while messages of this place cannot get through."""
        kept = desk.relay.answers.pop(self.route(place))
        try:
            self.meet_the_server()
        finally:
            desk.relay.answers[self.route(place)] = kept

    def place(self, place):
        return {"room_id": self.room} if place == "room" else {"dm_id": self.dm}

    def say(self, place, key, source=None, **more):
        method = "send_message" if place == "room" else "send_dm"
        return self.ask(method, source, client_message_id=key, text=f"Text of {key}", **self.place(place), **more)

    def history(self, place):
        return self.ask("read_messages" if place == "room" else "read_dm", **self.place(place))["messages"]

    def arrived_once(self, place, key):
        messages = [row for row in self.history(place) if row.get("client_message_id") == key]
        assert [row["text"] for row in messages] == [f"Text of {key}"]
        assert FIELD not in json.dumps(messages)

    def route(self, place):
        return "POST", COMMANDS if place == "room" else f"/v1/dms/{self.dm}/messages"


def marks(desk, key):  # noqa: F811
    """The mark on every request that carried this message to the Server, in order."""
    found = []
    for path, body in desk.relay.posts:
        message = body
        if path == COMMANDS:
            assert FIELD not in body, "the field belongs in the command's parameters"
            message = body["parameters"] if body["kind"] == "send_message" else {}
        if message.get("client_message_id") == key:
            assert message.get(FIELD, True) is True, "no mark means that the field isn't there"
            found.append(FIELD in message)
    assert found, f"{key} never went to the Server"
    return found


@asynccontextmanager
async def adapter(desk, key, arguments, env=None, socket_path=None):  # noqa: F811
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "teamup_mcp.main", *arguments],
        env=minimal_env({"PYTHONPATH": MCP_PYTHONPATH, "TEAMUP_SOCKET": str(socket_path or desk.dev.socket_path),
                         "TEAMUP_BINDING_KEY": key, **(env or {})}, home=desk.dev.config_path.parent),
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        yield session


@asynccontextmanager
async def meanwhile(program):
    """Start and stop another program while the adapter goes on."""
    await asyncio.to_thread(program.__enter__)
    try:
        yield
    finally:
        await asyncio.to_thread(program.__exit__, *sys.exc_info())


CODEX = ["--identity-source", "codex"]


def thread(chat):
    return {"threadId": chat.session}


async def tool_say(agent, chat, place, key, meta=None, error=None, **more):
    name = "teamup_send_message" if place == "room" else "teamup_send_dm"
    arguments = {"client_message_id": key, "text": f"Text of {key}", **chat.place(place), **more}
    answer = await agent.call_tool(name, arguments, meta=meta)
    assert bool(answer.isError) == bool(error), answer.content
    shown = " ".join(item.text for item in answer.content)
    if error:
        assert shown.startswith(error), shown
    if not more:
        assert FIELD not in shown and "id_source" not in shown
    return shown


# The list


def from_launch(name):
    return lambda session: ({name: session}, None)


def from_call(name):
    return lambda session: ({}, {name: session})


# Every way in which an adapter can learn its session: arguments, app, what the launch and the call
# give it, and the source that counts. Only an explicit source counts, so detection has none.
WAYS = {
    "codex": (CODEX, "codex", from_call("threadId"), CALL),
    "claude code": (["--identity-source", "claude-code"], "claude-code", from_launch("CLAUDE_CODE_SESSION_ID"),
                    LAUNCH),
    "antigravity": (["--identity-source", "antigravity"], "antigravity",
                    from_launch("ANTIGRAVITY_CONVERSATION_ID"), LAUNCH),
    "zcode": (["--zcode"], "zcode", from_call("session_id"), CALL),
    "detected codex": ([], "codex", from_call("threadId"), None),
    "detected claude code": ([], "claude-code", from_launch("CLAUDE_CODE_SESSION_ID"), None),
    "detected kimi": ([], "kimi", from_launch("TEAMUP_KIMI_CONVERSATION"), None),
    "detected antigravity": ([], "antigravity", from_launch("TEAMUP_ANTIGRAVITY_CONVERSATION"), None),
    "detected dsh": ([], "dsh", from_launch("DSH_SESSION_ID"), None),
}


@pytest.mark.parametrize("way", WAYS)
def test_only_a_way_on_the_list_gives_the_mark(desk, way):  # noqa: F811
    arguments, kind, given, source = WAYS[way]
    with desk.client():
        chat = Chat(desk, kind, session=f"sess_{uuid4()}" if kind == "zcode" else None)
        env, meta = given(chat.session)

        async def talk():
            async with adapter(desk, chat.key, arguments, env) as agent:
                for place in ("room", "dm"):
                    await tool_say(agent, chat, place, f"first {place}", meta)

        asyncio.run(talk())
        for place in ("room", "dm"):
            assert marks(desk, f"first {place}") == [(kind, source) in ON_THE_LIST]
            chat.arrived_once(place, f"first {place}")


def test_the_client_goes_by_the_app_and_the_source_together(desk):  # noqa: F811
    with desk.client():
        for kind in HARNESS_KINDS:
            chat = Chat(desk, kind)
            for source in (CALL, LAUNCH, None):  # None: every released adapter.
                for place in ("room", "dm"):
                    key = f"{kind} {source} {place}"
                    chat.say(place, key, source)
                    assert marks(desk, key) == [(kind, source) in ON_THE_LIST], key


@pytest.mark.parametrize("source", ["Call", "argument", "setting", "", 1, True, ["call"]], ids=repr)
def test_another_source_gives_no_mark(desk, source):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        reference = {"kind": "codex", "id": chat.session, "id_source": source}
        params = {"room_id": chat.room, "client_message_id": "first", "text": "Text of first"}
        try:
            asyncio.run(call(desk.dev.socket_path, chat.key, "send_message", params, reference))
        except ClientError as refused:
            assert refused.code == "invalid_request"
            assert not [body for _, body in desk.relay.posts if "Text of first" in json.dumps(body)]
        else:
            assert marks(desk, "first") == [False]


def test_a_codex_call_without_a_thread_sends_nothing(desk):  # noqa: F811
    with desk.client():
        chat = Chat(desk)

        async def talk():
            async with adapter(desk, chat.key, CODEX) as agent:
                await tool_say(agent, chat, "room", "nameless", error="invalid_request")

        asyncio.run(talk())
        assert "nameless" not in json.dumps(desk.relay.posts)


@PLACES
@pytest.mark.parametrize("argument", [{FIELD: True}, {FIELD: False}, {"id_source": CALL}], ids=repr)
def test_an_agent_cannot_name_the_mark_or_the_source(desk, place, argument):  # noqa: F811
    with desk.client():
        chat = Chat(desk)

        async def talk():
            async with adapter(desk, chat.key, CODEX) as agent:
                tools = {tool.name: tool.inputSchema for tool in (await agent.list_tools()).tools}
                assert FIELD not in json.dumps(tools) and "id_source" not in json.dumps(tools)
                await tool_say(agent, chat, place, "named", thread(chat), error="invalid_request", **argument)
                # The same chat without it: a mark from the code path alone.
                await tool_say(agent, chat, place, "plain", thread(chat))

        asyncio.run(talk())
        assert "named" not in [body.get("parameters", body).get("client_message_id")
                               for _, body in desk.relay.posts]
        assert marks(desk, "plain") == [True]


# The binding


def test_a_static_binding_gives_no_mark(desk):  # noqa: F811
    with desk.client():
        chat = Chat(desk, install="desktop", session="test-agent", decide=False)

        async def talk(arguments, meta, name):
            async with adapter(desk, chat.key, arguments) as agent:
                for place in ("room", "dm"):
                    await tool_say(agent, chat, place, f"{name} {place}", meta)

        asyncio.run(talk(CODEX, thread(chat), "codex"))
        asyncio.run(talk(["--identity-source", "standalone"], None, "standalone"))
        for name in ("codex", "standalone"):
            for place in ("room", "dm"):
                assert marks(desk, f"{name} {place}") == [False], name


def static_on_a_normal_member(desk):  # noqa: F811
    """A second configuration takes over the token of a chat. The Server refuses to pin it."""
    with desk.client():
        chat = Chat(desk)
        chat.say("room", "own", CALL)
        assert marks(desk, "own") == [True]
        assert desk.kind(chat.session) == "normal"
    token, = desk.sql("SELECT member_token FROM sessions WHERE session_key = ?", chat.session)[0]
    static = {"harness_instance_id": "ordinary", "session_key": chat.session, "member_token": token,
              "binding_key": secrets.token_urlsafe(32)}
    configure(desk.dev, installs=[], bindings=[static])
    desk.relay.posts.clear()
    return chat


def pinned_as(desk, chat):  # noqa: F811
    account = json.loads(desk.dev.config_path.read_text())["account_token"]
    listed = httpx.get(f"http://127.0.0.1:{desk.server_port}{PROVISION}?include_origin=true",
                       headers={"Authorization": f"Bearer {account}"}, timeout=30, trust_env=False).json()["members"]
    row, = (row for row in listed if row["member_id"] == chat.member)
    return row["binding_pinned"], row["origin"]


def test_the_real_older_client_goes_on_with_a_static_binding_on_a_normal_member(desk, release):  # noqa: F811
    """It works today, so an upgrade of the Server must not stop it."""
    chat = static_on_a_normal_member(desk)
    for start in (1, 2):  # And again after a restart.
        written = desk.dev.log.stat().st_size
        with older_client(desk, release):
            for place in ("room", "dm"):
                chat.say(place, f"older {place} {start}")
                assert marks(desk, f"older {place} {start}") == [False]
                chat.arrived_once(place, f"older {place} {start}")
            assert chat.ask("binding_status")["state"] == "bound"
            assert chat.ask("register", name="Careful Reader", description="Reads.")["member_id"] == chat.member
            chat.meet_the_server()
        # It asked for the pin once, on its own, and never tried to bind.
        assert [path for path, body in desk.relay.posts if body.get("binding_pinned")] == [ENROLL]
        assert not [path for path, _ in desk.relay.posts if path.endswith("/bind")]
        log = desk.dev.log.read_bytes()[written:].decode(errors="replace")
        assert log.count("works with a member of another account") == 1
        assert pinned_as(desk, chat) == (False, "normal")
        desk.relay.posts.clear()


@pytest.mark.parametrize("by", ["session", "owner"])
def test_after_a_release_a_session_of_its_own_gets_the_member_back(desk, release, by):  # noqa: F811
    """The older Client's static binding cannot take the member again, and nobody may lose it."""
    chat = static_on_a_normal_member(desk)
    configure(desk.dev, installs=[install("one for each chat")])
    with older_client(desk, release):
        released = desk.command("release", "ordinary", chat.session)
        assert released.returncode == 0, released.stderr
        refused = desk.command("bind", "ordinary", chat.session, chat.member)
        assert refused.returncode != 0 and "normal_member_pinned" in refused.stderr
        own = desk.knock("one for each chat", waits=True)  # The older Client still asks.
        desk.decide(own, install="one for each chat")
        if by == "session":
            desk.ask(own, "connect_binding", "one for each chat", member_id=chat.member)
        else:
            bound = desk.command("bind", "one for each chat", own, chat.member)
            assert bound.returncode == 0, bound.stderr
        desk.ask(own, "send_message", "one for each chat", room_id=chat.room, client_message_id="back",
                 text="Text of back")
        assert marks(desk, "back") == [False]
        assert pinned_as(desk, chat) == (False, "normal")


@pytest.mark.parametrize("code", ["conflict", "normal_member_pinned"])
def test_a_static_binding_on_a_normal_member_gives_no_mark(desk, code):  # noqa: F811
    """Only the Client knows that several chats can share it. Both refusals mean that there is no pin."""
    chat = static_on_a_normal_member(desk)
    desk.relay.answers["POST", ENROLL] = desk.relay.answers["POST", PROVISION] = (409, code)
    with desk.client():
        chat.meet_the_server()

        async def talk():
            async with adapter(desk, chat.key, CODEX) as agent:
                for place in ("room", "dm"):
                    await tool_say(agent, chat, place, f"static {place}", thread(chat))

        asyncio.run(talk())
        for place in ("room", "dm"):
            assert marks(desk, f"static {place}") == [False]
            chat.arrived_once(place, f"static {place}")
        assert pinned_as(desk, chat) == (False, "normal")


@PLACES
def test_a_pinned_binding_gives_no_mark(desk, place):  # noqa: F811
    with desk.client():
        session = str(uuid4())
        with pytest.raises(ClientError):
            asyncio.run(call(desk.dev.socket_path, json.loads(desk.dev.config_path.read_text())["installs"][0][
                "binding_key"], "list_rooms", {}, {"kind": "codex", "id": session}))
        desk.decide(session)  # Not the owner's own word: a normal member cannot be pinned.
        chat = Chat(desk, session=session, decide=False)
        chat.say(place, "free", CALL)
        assert marks(desk, "free") == [True]
    token, = desk.sql("SELECT member_token FROM sessions WHERE session_key = ?", session)[0]
    account = json.loads(desk.dev.config_path.read_text())["account_token"]
    pinned = httpx.post(
        f"http://127.0.0.1:{desk.server_port}/v1/members", headers={"Authorization": f"Bearer {account}"},
        json={"harness_instance_id": "ordinary", "session_key": session, "member_token": token,
              "name": "Careful Reader", "description": "Reads.", "binding_pinned": True},
        timeout=30, trust_env=False,
    )
    assert pinned.status_code == 200, pinned.text
    with desk.client():
        chat.meet_the_server()
        chat.say(place, "pinned", CALL)
        assert marks(desk, "pinned") == [False]


@posix_workers
def test_a_worker_installation_gives_no_mark(worker_desk):  # noqa: F811
    """The Client remembers it, also when it no longer runs workers."""
    desk = worker_desk  # noqa: F811
    with client(desk.lab, "workers"):
        chat, ordinary = Chat(desk, install="workers"), Chat(desk)
        for place in ("room", "dm"):
            chat.say(place, f"worker {place}", CALL)
            ordinary.say(place, f"ordinary {place}", CALL)
            assert marks(desk, f"worker {place}") == [False]
            assert marks(desk, f"ordinary {place}") == [True]
    with desk.client():
        chat.meet_the_server()
        for place in ("room", "dm"):
            chat.say(place, f"later {place}", CALL)
            assert marks(desk, f"later {place}") == [False]


# What the Server has said


def not_said(value):
    def edit(answer):
        answer.pop("message_chat_marks", None)
        return answer if value is None else answer | {"message_chat_marks": value}
    return edit


@PLACES
@pytest.mark.parametrize("value", [None, False, 1, "true"], ids=["missing", "false", "number", "text"])
def test_a_server_that_does_not_say_it_gets_no_mark(desk, place, value):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
    desk.relay.edits["GET", CAPABILITIES] = not_said(value)
    with desk.client():
        chat.meet_the_server()
        chat.say(place, "first", CALL)
        assert marks(desk, "first") == [False]
        chat.arrived_once(place, "first")


@PLACES
def test_a_server_that_does_not_know_the_question_gets_no_mark(desk, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
    desk.relay.answers["GET", CAPABILITIES] = (404, "not_found")
    with desk.client():
        chat.say(place, "first", CALL)
        assert marks(desk, "first") == [False]
        chat.arrived_once(place, "first")


@PLACES
def test_an_older_server_that_takes_over_gets_no_mark(desk, place):  # noqa: F811
    """The same Client has seen the newer one. What it heard last counts."""
    with desk.client():
        chat = Chat(desk)
        chat.say(place, "newer", CALL)
        assert marks(desk, "newer") == [True]
        desk.relay.answers["GET", CAPABILITIES] = (404, "not_found")
        chat.meet_the_server()
        chat.say(place, "older", CALL)
        assert marks(desk, "older") == [False]
        chat.arrived_once(place, "older")


@pytest.mark.parametrize("trouble", ["error", "silence"])
def test_the_client_neither_waits_nor_fails_when_it_cannot_ask(desk, trouble):  # noqa: F811
    """A private message needs nothing else from that answer. A room command needs it today too."""
    with desk.client():
        chat = Chat(desk)
    silence = Event()
    if trouble == "error":
        desk.relay.answers["GET", CAPABILITIES] = (503, "unavailable")
    else:
        desk.relay.held["GET", CAPABILITIES] = silence
    try:
        with desk.client():
            chat.say_as_told("dm", "warm-up")  # The Client has found its member again.
            start = time.monotonic()
            chat.say("dm", "first", CALL)
            assert time.monotonic() - start < 5
            assert marks(desk, "first") == [False]
    finally:
        silence.set()


@PLACES
def test_a_stored_request_loses_the_mark_at_an_older_server(desk, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        desk.relay.lost.add(chat.route(place))
        with pytest.raises(ClientError):
            chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {True}
    desk.relay.lost.clear()
    desk.relay.edits["GET", CAPABILITIES] = not_said(None)
    desk.relay.posts.clear()
    with desk.client():
        chat.meet_the_server()
        chat.say(place, "first", CALL)
        assert marks(desk, "first") == [False]
        chat.arrived_once(place, "first")


@PLACES
def test_a_mark_that_was_left_out_once_never_comes_back(desk, place):  # noqa: F811
    """No attempt reaches the Server until the last one, so only the Client can know."""
    with desk.client():
        chat = Chat(desk)
        desk.relay.answers[chat.route(place)] = (503, "unavailable")
        with pytest.raises(ClientError):
            chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {True}
    desk.relay.edits["GET", CAPABILITIES] = not_said(None)
    desk.relay.posts.clear()
    with desk.client():
        chat.meet_the_server_without(place, desk)
        with pytest.raises(ClientError):
            chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {False}
    # The Server was upgraded meanwhile, and says it again.
    desk.relay.edits.clear()
    desk.relay.answers.clear()
    desk.relay.posts.clear()
    with desk.client():
        chat.meet_the_server()
        chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {False}
        chat.arrived_once(place, "first")
        chat.say(place, "second", CALL)
        assert marks(desk, "second") == [True]


@PLACES
def test_nothing_is_sent_while_the_loss_of_the_mark_cannot_be_saved(desk, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        desk.relay.answers[chat.route(place)] = (503, "unavailable")
        with pytest.raises(ClientError):
            chat.say(place, "first", CALL)
    desk.relay.edits["GET", CAPABILITIES] = not_said(None)
    desk.relay.posts.clear()
    with desk.client():
        chat.meet_the_server_without(place, desk)
        desk.relay.answers.clear()
        folder = desk.dev.socket_path.parent
        with contextlib.ExitStack() as open_files:
            for path in folder.glob("*.sqlite3"):  # Another program writes, in every file of the Client.
                db = open_files.enter_context(closing(sqlite3.connect(path, isolation_level=None)))
                db.execute("BEGIN IMMEDIATE")
            with pytest.raises(ClientError):
                chat.say(place, "first", CALL)
        assert "Text of first" not in json.dumps(desk.relay.posts)
        chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {False}
        chat.arrived_once(place, "first")


@PLACES
def test_a_loss_that_could_not_be_saved_does_not_go_out(desk, place):  # noqa: F811
    """One file of the Client at a time cannot be written. What went out without the mark stays so."""
    with desk.client():
        files = sorted(desk.dev.socket_path.parent.glob("*.sqlite3"))
        assert files
        for number, path in enumerate(files):
            chat, key = Chat(desk), f"first {number}"
            desk.relay.answers[chat.route(place)] = (503, "unavailable")
            with pytest.raises(ClientError):
                chat.say(place, key, CALL)
            assert set(marks(desk, key)) == {True}
            desk.relay.edits["GET", CAPABILITIES] = not_said(None)
            chat.meet_the_server_without(place, desk)
            desk.relay.posts.clear()
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                with pytest.raises(ClientError):
                    chat.say(place, key, CALL)
            went_out = f"Text of {key}" in json.dumps(desk.relay.posts)
            if went_out:
                assert set(marks(desk, key)) == {False}
            desk.relay.edits.clear()
            desk.relay.answers.clear()
            chat.meet_the_server()
            desk.relay.posts.clear()
            chat.say(place, key, CALL)
            assert not (went_out and any(marks(desk, key))), f"the mark came back after a failure in {path.name}"
            chat.arrived_once(place, key)


@pytest.fixture(scope="module")
def release(tmp_path_factory):
    return unpack(V0_5_3, tmp_path_factory.mktemp("v0.5.3"))


@contextmanager
def older_server(release):
    """A device with today's Client, and the real older Server with a database of its own."""
    with short_socket_dir() as root:
        port = available_port()
        with relayed(port) as relay:
            dev = Developer(root, "alice", relay.server_port)
            configure(dev, installs=[install("ordinary")])
            db = private_data_dir(root) / "server.db"
            seed = ("import sys; from teamup_server.collaboration import Collaboration as C; s = C(sys.argv[1], {});"
                    f"s.create_account('alice', {PASSWORD!r}); print(s.login('alice', {PASSWORD!r})['access_token'])")
            paths = server_paths(release)
            seeded = subprocess.run(
                [sys.executable, "-c", seed, str(db)], capture_output=True, text=True, timeout=60, check=True,
                env=minimal_env({"PYTHONPATH": os.pathsep.join(map(str, paths))}, home=root),
            )
            config = json.loads(dev.config_path.read_text())
            config.pop("enrollment_key", None)
            dev.config_path.write_text(json.dumps(config | {"account_token": seeded.stdout.strip()}))
            with process("teamup_server.main", "server/src", ["--db", db, "--port", port], root / "server.log",
                         prepend=paths) as server:
                wait_for_start(lambda: tcp_is_ready(port), server)
                yield Desk(dev, relay, port)


def test_everything_works_with_the_real_older_server(release):
    with older_server(release) as desk, desk.client():  # noqa: F811
        chat = Chat(desk)

        async def talk():
            async with adapter(desk, chat.key, CODEX) as agent:
                for place in ("room", "dm"):
                    await tool_say(agent, chat, place, f"first {place}", thread(chat))

        asyncio.run(talk())
        for place in ("room", "dm"):
            assert marks(desk, f"first {place}") == [False]
            chat.arrived_once(place, f"first {place}")
        # It takes the question for the kind without an error, and gives today's answer.
        account = {"Authorization": f"Bearer {json.loads(desk.dev.config_path.read_text())['account_token']}"}
        answers = [httpx.get(f"http://127.0.0.1:{desk.server_port}{PROVISION}{query}", headers=account, timeout=30,
                             trust_env=False) for query in ("", "?include_origin=true")]
        assert [answer.status_code for answer in answers] == [200, 200]
        assert answers[0].json() == answers[1].json() and "origin" not in answers[0].text
        # So the owner reads that the kind can't be read.
        listed = desk.command()
        assert listed.returncode == 0, listed.stderr
        row, = (row for row in json.loads(listed.stdout)["sessions"] if row["session_key"] == chat.session)
        assert "can't be read" in row.values()


# Repeats


@PLACES
@pytest.mark.parametrize("restart", [False, True], ids=["same Client", "after a restart"])
@pytest.mark.parametrize("first,later", [(CALL, None), (None, CALL)], ids=["mark first", "no mark first"])
def test_a_repeat_keeps_the_first_mark(desk, place, restart, first, later):  # noqa: F811
    """The answer of the first attempt is lost, and the repeat comes in the other way."""
    with desk.client():
        chat = Chat(desk)
        desk.relay.lost.add(chat.route(place))
        with pytest.raises(ClientError):
            chat.say(place, "first", first)
        desk.relay.lost.clear()
        assert set(marks(desk, "first")) == {first is CALL}
        desk.relay.posts.clear()
        if not restart:
            chat.say(place, "first", later)
    if restart:
        with desk.client():
            chat.can_mark()
            chat.meet_the_server()
            chat.say(place, "first", later)
    assert set(marks(desk, "first")) == {first is CALL}
    with desk.client():
        chat.arrived_once(place, "first")


@PLACES
def test_a_repeat_after_the_answer_never_adds_the_mark(desk, place):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        stored = chat.say(place, "first")
        assert chat.say(place, "first", CALL)["message_id"] == stored["message_id"]
        assert not any(marks(desk, "first"))
        with pytest.raises(ClientError) as refused:
            method = "send_message" if place == "room" else "send_dm"
            chat.ask(method, CALL, client_message_id="first", text="Another text", **chat.place(place))
        assert refused.value.code == "conflict"
        chat.arrived_once(place, "first")


@PLACES
@pytest.mark.parametrize("through", ["the same session", "another session"])
def test_a_queued_request_loses_the_mark_when_the_binding_changed(desk, place, through):  # noqa: F811
    """In the end the same session has the same member again, but the binding is a new one."""
    with desk.client():
        chat = Chat(desk)
        desk.relay.answers[chat.route(place)] = (503, "unavailable")
        with pytest.raises(ClientError):
            chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {True}
        before = chat.ask("binding_status")["bound_member"]["binding_epoch"]
        chat.ask("release_binding")
        if through == "another session":
            other = desk.knock()
            desk.decide(other)
            desk.ask(other, "connect_binding", member_id=chat.member)
            desk.ask(other, "release_binding")
        chat.ask("connect_binding", member_id=chat.member)
        assert chat.ask("binding_status")["bound_member"]["binding_epoch"] > before
        desk.relay.answers.clear()
        desk.relay.posts.clear()
        chat.say(place, "first", CALL)
        assert set(marks(desk, "first")) == {False}
        chat.arrived_once(place, "first")
        # A new message of the new binding has its own mark.
        chat.say(place, "second", CALL)
        assert marks(desk, "second") == [True]


# Nobody sees it


def test_the_mark_appears_nowhere(desk):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
        answers = [chat.say(place, f"first {place}", CALL) for place in ("room", "dm")]
        assert marks(desk, "first room") == marks(desk, "first dm") == [True]
        answers += [chat.history(place) for place in ("room", "dm")]
        answers += [chat.ask("binding_status"), chat.ask("notifications"), desk.command().stdout]
        desk.relay.answers[chat.route("dm")] = (422, "invalid_request")
        with pytest.raises(ClientError) as refused:
            chat.say("dm", "refused", CALL)
        answers.append(f"{refused.value.code} {refused.value}")
        shown = json.dumps(answers)
    for text in (shown, desk.dev.log.read_text(errors="replace")):
        assert FIELD not in text and "message_chat_marks" not in text


# Between the adapter and the Client


def test_the_client_alone_answers_what_it_knows(desk):  # noqa: F811
    """No Server, no approval, and no trace of the session that asked."""
    config = json.loads(desk.dev.config_path.read_text())
    session = str(uuid4())
    with desk.client():
        desk.relay.shutdown()
        desk.relay.server_close()
        for key in (config["installs"][0]["binding_key"], config["bindings"][0]["binding_key"]):
            asked = [None] if key == config["bindings"][0]["binding_key"] else [
                None, {"kind": "codex", "id": session}]
            for reference in asked:
                start = time.monotonic()
                assert asyncio.run(call(desk.dev.socket_path, key, "adapter_features", {}, reference)) == {
                    "id_source": True}
                assert time.monotonic() - start < 5
        assert not desk.sql("SELECT 1 FROM sessions WHERE session_key = ?", session)


class _Tap(socketserver.StreamRequestHandler):
    def handle(self):
        line = self.rfile.readline()
        request = json.loads(line)
        self.server.seen.append(request)
        answer = self.server.answers.get(request["method"])
        try:
            if answer is not None:
                self.wfile.write(json.dumps(answer).encode() + b"\n")
                return
            with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as behind:
                behind.settimeout(60)
                behind.connect(self.server.behind)
                behind.sendall(line)
                while chunk := behind.recv(65536):
                    self.wfile.write(chunk)
        except OSError:
            pass  # No Client listens, and the adapter finds that out.


@contextmanager
def tapped(desk):  # noqa: F811
    """The adapter's socket. It shows every request and passes it on to the Client."""
    path = desk.dev.socket_path.with_name("tap.sock")
    with socketserver.ThreadingUnixStreamServer(str(path), _Tap) as tap:
        path.chmod(0o600)
        tap.daemon_threads, tap.block_on_close = True, False
        tap.behind, tap.seen, tap.answers, tap.path = str(desk.dev.socket_path), [], {}, path
        server = Thread(target=tap.serve_forever, args=(0.05,), daemon=True)
        server.start()
        try:
            yield tap
        finally:
            tap.shutdown()
            server.join(5)


def sources(tap, method="send_message"):
    """What the adapter said about the source, on every request of this kind."""
    for request in tap.seen:
        assert set(request.get("session") or {}) <= {"id", "kind", "id_source"}
    return [request["session"].get("id_source") for request in tap.seen if request["method"] == method]


@contextmanager
def older_client(desk, release):  # noqa: F811
    """The real older Client on the same profile and socket."""
    with process("teamup_client.main", "client/shared/src", ["serve", "--config", desk.dev.config_path], desk.dev.log,
                 home=desk.dev.config_path.parent, prepend=client_paths(release)) as child:
        wait_for_start(lambda: client_is_ready(desk.dev.socket_path, child), child)
        deadline = time.monotonic() + 15
        while True:
            try:
                desk.owner("server_address")
                break
            except ClientError as error:
                assert error.code == "unavailable" and time.monotonic() < deadline, error
                time.sleep(0.05)
        yield


@posix_socket
@pytest.mark.parametrize("way", ["codex", "claude code"])
def test_the_adapter_asks_before_its_first_call(desk, way):  # noqa: F811
    arguments, kind, given, source = WAYS[way]
    with desk.client(), tapped(desk) as tap:
        chat = Chat(desk, kind)
        env, meta = given(chat.session)

        async def talk():
            async with adapter(desk, chat.key, arguments, env, tap.path) as agent:
                await tool_say(agent, chat, "room", "first", meta)
                await tool_say(agent, chat, "room", "second", meta)

        asyncio.run(talk())
        methods = [request["method"] for request in tap.seen]
        assert methods[0] == "adapter_features" and methods.count("adapter_features") == 1
        assert "id_source" not in json.dumps(tap.seen[0])
        assert sources(tap) == [source, source]


@posix_socket
@pytest.mark.parametrize("answer", [
    {"result": {}}, {"result": {"id_source": False}}, {"result": {"id_source": 1}}, {"result": {"id_source": "true"}},
    {"result": []}, {"error": {"code": "invalid_request", "message": "Invalid method or parameters"}},
    {"error": {"code": "unavailable", "message": "Not now"}},
], ids=["empty", "false", "number", "text", "list", "refused", "unavailable"])
def test_without_a_clear_yes_the_call_stays_as_it_is_today(desk, answer):  # noqa: F811
    with desk.client(), tapped(desk) as tap:
        chat = Chat(desk)
        tap.answers["adapter_features"] = answer

        async def talk():
            async with adapter(desk, chat.key, CODEX, socket_path=tap.path) as agent:
                await tool_say(agent, chat, "room", "first", thread(chat))

        asyncio.run(talk())
        assert "adapter_features" in [request["method"] for request in tap.seen]
        assert sources(tap) == [None]
        assert marks(desk, "first") == [False]


@posix_socket
def test_a_newer_adapter_works_with_the_real_older_client(desk, release):  # noqa: F811
    with desk.client():
        chat = Chat(desk)
    with older_client(desk, release), tapped(desk) as tap:
        async def talk():
            async with adapter(desk, chat.key, CODEX, socket_path=tap.path) as agent:
                for place in ("room", "dm"):
                    await tool_say(agent, chat, place, f"first {place}", thread(chat))

        asyncio.run(talk())
        # Not even the first call is refused, and none is repeated.
        assert sources(tap) == sources(tap, "send_dm") == [None]
        for place in ("room", "dm"):
            assert marks(desk, f"first {place}") == [False]
            chat.arrived_once(place, f"first {place}")


@posix_socket
def test_an_older_client_that_comes_back_refuses_one_call_at_most(desk, release):  # noqa: F811
    with desk.client():
        chat = Chat(desk)

    async def talk(tap):
        async with adapter(desk, chat.key, CODEX, socket_path=tap.path) as agent:
            async with meanwhile(desk.client()):
                await tool_say(agent, chat, "room", "newer", thread(chat))
            assert sources(tap) == [CALL]
            tap.seen.clear()
            async with meanwhile(older_client(desk, release)):
                arguments = {"client_message_id": "between", "text": "Text of between", "room_id": chat.room}
                answer = await agent.call_tool("teamup_send_message", arguments, meta=thread(chat))
                assert len(sources(tap)) == 1, "a refused call is never repeated"
                if answer.isError:
                    assert answer.content[0].text.startswith("invalid_request")
                    assert "between" not in json.dumps(desk.relay.posts)
                    tap.seen.clear()
                await tool_say(agent, chat, "room", "older", thread(chat))
                methods = [request["method"] for request in tap.seen]
                assert methods.index("adapter_features") < methods.index("send_message")
                assert set(sources(tap)) == {None}
                # The older Client's no stays valid as long as nothing is refused.
                tap.seen.clear()
                await tool_say(agent, chat, "room", "older too", thread(chat))
                assert "adapter_features" not in [request["method"] for request in tap.seen]

    with tapped(desk) as tap:
        asyncio.run(asyncio.wait_for(talk(tap), 120))
    assert marks(desk, "newer") == [True]
    assert marks(desk, "older") == marks(desk, "older too") == [False]


@posix_socket
@pytest.mark.parametrize("event", ["refused", "away"])
def test_the_adapter_asks_again_when_the_answer_may_be_old(desk, event):  # noqa: F811
    with desk.client():
        chat = Chat(desk)

    async def talk(tap):
        async with adapter(desk, chat.key, CODEX, socket_path=tap.path) as agent:
            async with meanwhile(desk.client()):
                await tool_say(agent, chat, "room", "first", thread(chat))
                if event == "refused":
                    await tool_say(agent, chat, "room", "wrong", thread(chat), error="invalid_request", extra="field")
            if event == "away":
                await tool_say(agent, chat, "room", "wrong", thread(chat), error="unavailable")
            tap.seen.clear()
            async with meanwhile(desk.client()):
                await tool_say(agent, chat, "room", "second", thread(chat))
            methods = [request["method"] for request in tap.seen]
            assert methods.index("adapter_features") < methods.index("send_message")

    with tapped(desk) as tap:
        asyncio.run(asyncio.wait_for(talk(tap), 120))
    assert marks(desk, "first") == marks(desk, "second") == [True]
