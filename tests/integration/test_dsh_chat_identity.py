"""One TeamUp member per DSH chat, from a tool call to the Server and back (#957).

docs/modules/dsh-chat-identity.md. TeamUp's DSH plugin is installed from its packed
tarball into a throwaway DSH profile and runs in a real DSH host (tests/fixtures/dsh_profile,
which says what is DSH's own code there). teamup-mcp, the Client and the Server are real too.
Only the model is missing: the test issues the tool call that a model step would.

How a chat's process starts, crashes and ends is tested with a scripted process in
tests/client/shared/harnesses/dsh-wake-plugin/chat-process.test.mjs.
"""

import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, closing, contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_loop import (
    ROOT,
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import InstallDeveloper, register_sender, until

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env
from tests._source import MCP_PYTHONPATH

FIXTURE = ROOT / "tests/fixtures/dsh_profile"
INSTALL = "claude-code@mac"  # The name InstallDeveloper gives its one installation.
PIN = "TEAMUP_DSH_SESSION"
# The last line of each answer that the plugin gives itself, from docs/modules/joining.md#dsh.
OWN_TOOL = "Next step: use the TeamUp tool {} instead."
WAIT = "Next step: wait ten seconds, then call the same tool again."
NOT_STARTED = (
    'Tell the person: "TeamUp couldn\'t start for this chat. Please quit DeepSeek Harness '
    "completely and open it again. If that doesn't help, the reason is in its log.\""
)
CHILD = "Next step: let the chat that started you make this TeamUp call."
NOT_CONNECTED = (
    "Tell the person: \"DeepSeek Harness isn't connected to TeamUp yet. The DeepSeek Harness guide "
    'of your TeamUp version shows the one command that connects it."'
)
# teamup-mcp from this checkout, which also records when it starts and when it ends by itself.
# Each process has a file of its own: on Windows, two processes that append to one file at the
# same time overwrite each other's lines.
LAUNCHER = """
import json, os, sys, time
journal = os.path.join(sys.argv.pop(1), f"{time.time_ns():020}-{os.getpid()}.jsonl")
def note(event):
    with open(journal, "a", encoding="utf-8") as file:
        file.write(json.dumps([event, os.getpid(), os.environ.get("TEAMUP_DSH_SESSION"), os.getppid()]) + "\\n")
sys.path[:0] = json.loads(sys.argv.pop(1))
from teamup_mcp.main import main
note("start")
broken = os.path.join(os.path.dirname(os.path.dirname(journal)), "broken")
try:
    if os.path.exists(broken) and os.environ.get("TEAMUP_DSH_SESSION") in open(broken).read().split():
        sys.exit("this chat's TeamUp does not start")
    main()
finally:
    note("end")
"""
DECODER = json.JSONDecoder()


@pytest.fixture(scope="module")
def profile(tmp_path_factory):
    """A throwaway DSH profile with the packed plugin; it needs npm and its registry."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for the DSH chat identity tests"
    installed = subprocess.run(
        [node, str(FIXTURE / "install.mjs"), str(tmp_path_factory.mktemp("dsh"))],
        env=minimal_env(), capture_output=True, text=True, check=False, timeout=300,
    )
    assert installed.returncode == 0, installed.stderr
    return SimpleNamespace(node=node, **json.loads(installed.stdout))


class DshHost:
    """One running DSH, spoken to over its stdin and stdout."""

    def __init__(self, child, world):
        self.child = child
        self.world = world
        self.waiting = {}
        self.last = 0

    async def read(self):
        while line := await self.child.stdout.readline():
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            future = self.waiting.pop(answer.get("id"), None) if isinstance(answer, dict) else None
            if future and not future.done():  # Nobody waits any more for a late answer.
                future.set_result(answer)
        for future in self.waiting.values():
            if not future.done():
                future.set_exception(AssertionError("The DSH host ended"))
        self.waiting.clear()

    async def ask(self, op, **params):
        self.last = number = self.last + 1
        future = self.waiting[number] = asyncio.get_running_loop().create_future()
        try:
            self.child.stdin.write(json.dumps({"id": number, "op": op, **params}).encode() + b"\n")
            await self.child.stdin.drain()
            answer = await asyncio.wait_for(future, allow(60))
        finally:
            self.waiting.pop(number, None)
        self.world.printed.append(json.dumps(answer))
        if "error" in answer:
            raise AssertionError(answer["error"])
        return answer["value"]

    async def open(self, *chats, op="chat", **params):
        """Open chats and wait until each has its own TeamUp tools."""
        await asyncio.gather(*(self.ask(op, chat=chat, **params) for chat in chats))
        await asyncio.gather(*(self.ask("ready", chat=chat) for chat in chats))

    async def call(self, chat, name, /, error=None, **arguments):
        """The result of one of the chat's own TeamUp tools, or the text it is refused with."""
        answer = await self.ask("call", chat=chat, tool=f"teamup_{name}", args=arguments)
        return settle(answer, error)

    async def shared(self, chat, name, /, error=None, **arguments):
        """The same through the profile's shared entry."""
        answer = await self.ask(
            "call_named", chat=chat, name=f"mcp__teamup__teamup_{name}", args=arguments
        )
        return settle(answer, error)

    async def refused(self, chat, name, /, *, entry="teamup", **arguments):
        """The last line of a call that the plugin refuses before it leaves DSH."""
        answer = await self.ask(
            "call_named", chat=chat, name=f"mcp__{entry}__teamup_{name}", args=arguments
        )
        text = answer["text"]
        assert answer["isError"], text
        for code in ("invalid_request", "unauthorized", "session_pending", "member_retired"):
            assert code not in text, text
        return text.splitlines()[-1]

    async def crash(self, pid):
        """Kill this TeamUp process and return once DSH has handled its closed connection.

        DSH shows no sign of that, so this goes by order, not by time. The connection is closed
        when every process that held it is gone: this one and, in a Windows virtual environment,
        the launcher that DSH started it through. DSH then learns of it no later than in the
        round of its event loop that reads the next request, so before anything that is sent
        after the answer to that request.
        """
        [parent] = {row[3] for row in self.world.journaled() if row[1] == pid}
        started = {pid} | ({parent} - {self.child.pid})
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
        await until(lambda: not any(map(alive, started)))
        await self.ask("logs")

    async def register(self, chat):
        return (await self.call(chat, "register", **role(chat)))["member_id"]


def settle(answer, error):
    text = answer["text"]
    if error is not None:
        assert answer["isError"] and error in text, text
        return text
    assert not answer["isError"], text
    return Answer(text)


class Answer(dict):
    """A tool result, with the text a model reads kept beside it."""

    def __init__(self, text):
        super().__init__(DECODER.raw_decode(text)[0])
        self.text = text


def role(chat):
    return {"name": f"Chat {chat[-4:]}", "description": f"Works in DSH chat {chat}."}


def has_notice(text, chat):
    return f"pins DSH chat {chat} with {PIN}" in text and "every chat" in text.lower()


def member_tokens_of(path):
    """The member tokens in a stopped Client's notices database.

    A hard stop in the middle of a write leaves a rollback journal that the next program to open
    the file has to roll back, and a read-only connection may not do that (#1152). A copy of the
    database together with its journal is opened normally: the copy is recovered, and the stopped
    Client's own files stay as they are.
    """
    with tempfile.TemporaryDirectory() as directory:
        copy = os.path.join(directory, path.name)
        shutil.copyfile(path, copy)
        journal = path.with_name(path.name + "-journal")
        if journal.exists():
            shutil.copyfile(journal, copy + "-journal")
        with closing(sqlite3.connect(copy)) as db:
            return member_tokens(db)


class World:
    """A Server, a sender with their own Client, and the Client of the DSH chats."""

    def __init__(self, directory, profile, signed_in):
        self.directory = directory
        self.profile = profile
        self.port = available_port()
        self.sender = Developer(directory, "alice", self.port)
        self.dsh = InstallDeveloper(directory, "bob", self.port)
        self.keys = {"alice": self.sender.enrollment_key}
        if signed_in:
            seed_accounts(private_data_dir(directory) / "server.db", self.dsh)
        else:
            self.keys["bob"] = self.dsh.enrollment_key
        self.state = directory / "wake.json"
        # The plugin looks for its connection file there.
        self.dsh_home = directory / "dsh-home"
        self.dsh_home.mkdir()
        self.journal = directory / "processes"
        self.journal.mkdir()
        self.printed = []

    @contextmanager
    def server(self):
        with process(
            "teamup_server.main", "server/src",
            ["--db", private_data_dir(self.directory) / "server.db", "--port", self.port],
            self.directory / "server.log", {"TEAMUP_ENROLLMENT_KEYS": json.dumps(self.keys)},
        ) as child:
            wait_for_start(lambda: tcp_is_ready(self.port), child)
            yield

    def connection(self):
        return {"TEAMUP_SOCKET": str(self.dsh.socket_path), "TEAMUP_BINDING_KEY": self.dsh.install_key}

    def launch(self, *arguments):
        return {
            "command": sys.executable,
            "args": ["-c", LAUNCHER, str(self.journal), json.dumps(MCP_PYTHONPATH.split(os.pathsep)), *arguments],
        }

    def row(self, connection=None, **settings):
        """The plugin's row with how to start teamup-mcp and how to connect it.

        The contract names what the row carries, and DSH's own rows carry a process environment
        under ``env``, so the connection is given in both places.
        """
        connection = connection or self.connection()
        return {
            **self.launch("--identity-source", "dsh"),
            "env": connection, **connection, **settings,
        }

    def unconnected_row(self):
        """The plugin's row with how to start teamup-mcp, and without any connection."""
        return self.launch("--identity-source", "dsh")

    def write_connection_file(self, **connection):
        """What `dsh-setup` leaves in DSH_HOME."""
        path = self.dsh_home / "teamup-connection.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps({
            "socket_path": str(self.dsh.socket_path), "binding_key": self.dsh.install_key, **connection,
        }))

    def shared_entry(self, pin, *arguments, name="teamup"):
        """The profile's shared MCP entry, which pins a chat or, with None, names none."""
        env = self.connection() | ({PIN: pin} if pin else {})
        return {name: {**self.launch(*arguments), "env": env}}

    def journaled(self):
        return [
            json.loads(line)
            for file in sorted(self.journal.iterdir())
            for line in file.read_text("utf-8").splitlines(True) if line.endswith("\n")
        ]

    def processes(self, event="start", chat=None):
        return [pid for kind, pid, owner, _ in self.journaled() if kind == event and chat in (None, owner)]

    @asynccontextmanager
    async def host(self, plugin=None, shared=None, path=None):
        options = {
            "sessions": str(self.directory / "sessions"),
            "patch": self.profile.patch,
            "plugin": {"statePath": str(self.state), **(self.row() if plugin is None else plugin)},
            "shared": shared or {},
            "tracked": True,
        }
        with (self.directory / "dsh.log").open("ab") as log:
            child = await asyncio.create_subprocess_exec(
                self.profile.node, self.profile.host, "serve", json.dumps(options),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                env=minimal_env({"DSH_HOME": str(self.dsh_home)} | ({"PATH": str(path)} if path else {})), limit=2**24,
            )
        host = DshHost(child, self)
        ready = host.waiting[0] = asyncio.get_running_loop().create_future()
        reader = asyncio.create_task(host.read())
        try:
            await asyncio.wait_for(ready, allow(PROCESS_START_TIMEOUT))
            await host.ask("mount")
            yield host
            if child.returncode is None:
                await host.ask("logs")
                await host.ask("stop")
                await asyncio.wait_for(child.wait(), allow(20))
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
            await reader

    def break_start(self, *chats):
        """From now on, only the TeamUp processes of these chats fail to start."""
        (self.directory / "broken").write_text(" ".join(chats))

    def approve(self, chat):
        self.dsh.owner("sessions", "--config", str(self.dsh.config_path), "approve", INSTALL, chat)

    def assert_no_secret_was_printed(self):
        path = self.dsh.socket_path.with_name(f"{self.dsh.socket_path.name}.notices.sqlite3")
        tokens = member_tokens_of(path)
        assert tokens, "This test found no member token to look for"
        logs = [(self.directory / "dsh.log").read_text("utf-8", "replace"), self.dsh.log.read_text("utf-8", "replace")]
        for text in (*self.printed, *logs):
            for secret in (self.dsh.install_key, *tokens):
                assert secret not in text, "A binding key or member token was printed"


def member_tokens(db):
    """Every member token in any table of a database."""
    tables = [name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {
        token for table in tables
        if db.execute("SELECT 1 FROM pragma_table_info(?) WHERE name = 'member_token'", (table,)).fetchone()
        for (token,) in db.execute('SELECT member_token FROM "{}"'.format(table.replace('"', '""'))) if token
    }


def test_the_search_for_secrets_reads_a_table_of_any_name():
    with closing(sqlite3.connect(":memory:")) as db:
        for number, name in enumerate(("plain", "it's", 'a "quoted" one', "both ' and \"")):
            quoted = name.replace('"', '""')
            db.execute(f'CREATE TABLE "{quoted}" (member_token TEXT)')
            db.execute(f'INSERT INTO "{quoted}" VALUES (?), (NULL)', (f"token-{number}",))
        db.execute("CREATE TABLE other (name TEXT)")
        assert member_tokens(db) == {f"token-{number}" for number in range(4)}


@pytest.fixture
def world(socket_dir, profile):
    """``world(scenario)`` runs it with a Server and checks afterwards that no secret was printed."""

    def run(scenario, *, signed_in=True):
        here = World(socket_dir.resolve(), profile, signed_in)
        with here.server():
            asyncio.run(scenario(here))
        here.assert_no_secret_was_printed()

    return run


# A writer that is stopped hard in the middle of a write: the database is larger than its page
# cache, so pages have been spilled and the journal is one that the next reader has to roll back
# (#1152).
STOPPED_WRITER = """
import sqlite3, sys, time
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA cache_size=1")
db.execute("BEGIN IMMEDIATE")
db.executemany("UPDATE sessions SET member_token = ?", [(f"half-written-{i}",) for i in range(2000)])
print("ready", flush=True)
time.sleep(120)
"""


def test_the_secret_check_survives_a_leftover_journal(tmp_path):
    """The notices database of a Client that was stopped in the middle of a write."""
    path = tmp_path / "client.sock.notices.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE sessions (id TEXT, member_token TEXT)")
        db.executemany("INSERT INTO sessions VALUES (?, ?)", [(f"s{i}", f"old-token-{i}") for i in range(2000)])
        db.commit()
    writer = subprocess.Popen([sys.executable, "-c", STOPPED_WRITER, str(path)], stdout=subprocess.PIPE, text=True,
                            env=minimal_env())
    try:
        assert writer.stdout.readline().strip() == "ready", "the writer did not reach its write"
    finally:
        writer.kill()
        writer.wait()
    journal = path.with_name(path.name + "-journal")
    assert journal.exists(), "the writer left no journal"
    # The leftovers are what the check has to survive: a read-only connection cannot read them.
    scratch = tmp_path / "scratch.sqlite3"
    shutil.copyfile(path, scratch)
    shutil.copyfile(journal, scratch.with_name(scratch.name + "-journal"))
    with pytest.raises(sqlite3.OperationalError, match="readonly"), closing(
            sqlite3.connect(f"{scratch.as_uri()}?mode=ro", uri=True)) as db:
        db.execute("SELECT count(*) FROM sessions").fetchone()

    here = World.__new__(World)
    here.dsh = SimpleNamespace(socket_path=tmp_path / "client.sock", install_key="install-key",
                               log=tmp_path / "client.log")
    here.directory = tmp_path
    here.printed = []
    (tmp_path / "dsh.log").write_text("nothing secret in DSH's log", "utf-8")
    (tmp_path / "client.log").write_text("nothing secret in the Client's log", "utf-8")
    here.assert_no_secret_was_printed()
    assert journal.exists(), "the check changed the stopped Client's files"
    # The check is as strict as before: a token that was printed is still found.
    here.printed = ["old-token-7 was printed"]
    with pytest.raises(AssertionError, match="A binding key or member token was printed"):
        here.assert_no_secret_was_printed()


def chats(count):
    return [f"session-{uuid4()}" for _ in range(count)]


async def assert_member(host, chat, member):
    status = await host.call(chat, "binding_status")
    assert status["session"]["session_key"] == chat
    assert status["session"]["harness"] == "dsh"
    assert status["bound_member"]["member_id"] == member
    assert PIN not in status.text


def test_two_chats_at_once_are_two_members(world):
    async def scenario(here):
        first, second = chats(2)
        with here.dsh.daemon():
            config = here.dsh.config_path.read_bytes()
            async with here.host() as host:
                await host.open(first, second)
                members = await asyncio.gather(host.register(first), host.register(second))
                assert len(set(members)) == 2
                # Interleaved calls stay with the chat that made them.
                await asyncio.gather(*(
                    assert_member(host, chat, member)
                    for _ in range(5) for chat, member in zip((first, second), members, strict=True)
                ))
                room = await host.call(first, "create_room", name="First chat's room")
                rooms = {
                    chat: [row["room_id"] for row in (await host.call(chat, "list_rooms"))["rooms"]]
                    for chat in (first, second)
                }
                assert rooms == {first: [room["room_id"]], second: []}
            assert {key: row["harness"] for key, row in here.dsh.sessions().items()} == {
                first: "dsh", second: "dsh",
            }
            assert [len(here.processes(chat=chat)) for chat in (first, second)] == [1, 1]
            assert here.dsh.config_path.read_bytes() == config

    world(scenario)


def test_a_chat_keeps_its_member_through_every_restart(world):
    async def scenario(here):
        first, second = chats(2)
        with here.dsh.daemon():
            async with here.host() as host:
                await host.open(first, second)
                members = {chat: await host.register(chat) for chat in (first, second)}

                await host.ask("close", chat=first)
                await until(lambda: here.processes("end", first) or not alive(here.processes(chat=first)[0]))
                await assert_member(host, second, members[second])
                await host.open(first, op="reopen")
                assert len(here.processes(chat=first)) == 2
                await assert_member(host, first, members[first])

            async with here.host() as host:  # DSH was closed and started again.
                await host.open(first, second, op="reopen")
                for chat, member in members.items():
                    await assert_member(host, chat, member)
                    assert await host.register(chat) == member

        with here.dsh.daemon():  # The Client was too.
            async with here.host() as host:
                await host.open(first, second, op="reopen")
                for chat, member in members.items():
                    await assert_member(host, chat, member)
            assert set(here.dsh.sessions()) == set(members)

    world(scenario)


def alive(pid):
    from teamup_harnesses.dsh import _pid_alive

    return _pid_alive(pid)


def test_a_client_restart_under_open_chats_changes_no_member(world):
    async def scenario(here):
        first, second = chats(2)
        async with here.host() as host:
            with here.dsh.daemon():
                await host.open(first, second)
                members = {chat: await host.register(chat) for chat in (first, second)}
            with here.dsh.daemon():
                for chat, member in members.items():
                    await assert_member(host, chat, member)

    world(scenario)


def test_two_calls_at_once_after_a_crash_stay_with_the_same_member(world):
    async def scenario(here):
        first, second = chats(2)
        with here.dsh.daemon():
            async with here.host() as host:
                await host.open(first, second)
                members = {chat: await host.register(chat) for chat in (first, second)}
                assert members[first] != members[second]
                [pid] = here.processes(chat=first)
                await host.crash(pid)
                await asyncio.gather(*(assert_member(host, first, members[first]) for _ in range(2)))
                assert len(here.processes(chat=first)) == 2
                await assert_member(host, second, members[second])
                assert len(here.processes(chat=second)) == 1

    world(scenario)


def test_retiring_one_chat_leaves_the_others_alone(world):
    async def scenario(here):
        first, second, third = chats(3)
        with here.dsh.daemon():
            async with here.host() as host:
                await host.open(first, second)
                members = {chat: await host.register(chat) for chat in (first, second)}
                await host.call(first, "retire_identity")
                text = await host.call(first, "register", error="member_retired", **role(first))
                assert "start a new chat" in text.lower()
                assert PIN not in text
                await assert_member(host, second, members[second])

                # The advice works: a new chat gets a new member.
                await host.open(third)
                assert await host.register(third) not in members.values()

                # The retired identity stays retired when its chat is opened again.
                await host.ask("close", chat=first)
                await host.open(first, op="reopen")
                await host.call(first, "register", error="member_retired", **role(first))

    world(scenario)


def test_the_owner_approves_each_chat_by_the_id_it_was_shown(world):
    async def scenario(here):
        first, second = chats(2)
        with here.dsh.daemon():
            async with here.host() as host:
                await host.open(first, second)
                assert here.dsh.sessions() == {}  # Opening a chat asks for nothing.
                for chat in (first, second):
                    assert chat in await host.call(chat, "register", error="session_pending", **role(chat))
                assert {key: row["state"] for key, row in here.dsh.sessions().items()} == {
                    first: "pending", second: "pending",
                }
                notices = await until(
                    lambda: [n for n in here.dsh.desktop_notices() if "asks to join" in n[1]][1:]
                    and [n[3] for n in here.dsh.desktop_notices() if "asks to join" in n[1]]
                )
                assert all(sum(chat in text for text in notices) == 1 for chat in (first, second))

                here.approve(first)
                member = await host.register(first)
                await assert_member(host, first, member)
                await host.call(second, "register", error="session_pending", **role(second))

    world(scenario, signed_in=False)


def test_moving_off_the_pin_keeps_the_pinned_chats_member(world):
    """Also the unchanged setup: with the route off the shared entry answers as the pinned chat."""
    async def scenario(here):
        pinned, other = chats(2)
        off = {"perChat": False}
        with here.dsh.daemon():
            async with here.host(off, here.shared_entry(pinned)) as host:
                for chat in (pinned, other):
                    await host.ask("chat", chat=chat)
                    assert await host.ask("own_tools", chat=chat) == {}
                answers = [
                    await host.shared(chat, "register", **role(pinned)) for chat in (pinned, other)
                ]
                member = answers[0]["member_id"]
                assert answers[1]["member_id"] == member
                assert all(has_notice(answer.text, pinned) for answer in answers)
                status = await host.shared(other, "binding_status")
                assert status["session"]["session_key"] == pinned and has_notice(status.text, pinned)
                assert PIN not in (await host.shared(other, "list_rooms")).text

            async with here.host() as host:
                await host.open(pinned, other, op="reopen")
                assert await host.register(pinned) == member
                own = await host.register(other)
                assert own != member
                await assert_member(host, pinned, member)
                await assert_member(host, other, own)

    world(scenario)


def test_a_leftover_pinned_entry_is_never_reached_while_the_route_is_on(world):
    async def scenario(here):
        pinned, first, second = chats(3)
        with here.dsh.daemon():
            async with here.host(shared=here.shared_entry(pinned)) as host:
                await host.open(first, second)
                members = [await host.register(chat) for chat in (first, second)]
                assert len(set(members)) == 2
                for chat, member in zip((first, second), members, strict=True):
                    await assert_member(host, chat, member)
                # A scope without a chat has only the shared entry's name to call.
                assert await host.refused(None, "register", **role(pinned)) == NOT_STARTED
            assert set(here.dsh.sessions()) == {first, second}  # The pinned chat never called.

    world(scenario)


def test_a_retired_pin_is_the_named_cause_and_the_route_is_the_way_out(world):
    async def scenario(here):
        pinned, other = chats(2)
        with here.dsh.daemon():
            async with here.host({"perChat": False}, here.shared_entry(pinned)) as host:
                await host.ask("chat", chat=pinned)
                await host.shared(pinned, "register", **role(pinned))
                await host.shared(pinned, "retire_identity")
                await host.ask("chat", chat=other)
                for name, arguments in (("register", role(other)), ("binding_status", {}), ("list_rooms", {})):
                    text = await host.shared(other, name, error="member_retired", **arguments)
                    assert has_notice(text, pinned), text
                    assert "the pin is the cause" in text.lower(), text
                    assert "new chat" not in text.lower(), text
            assert set(here.dsh.sessions()) == {pinned}

            async with here.host() as host:
                await host.open(pinned, other, op="reopen")
                await assert_member(host, other, await host.register(other))
                text = await host.call(pinned, "register", error="member_retired", **role(pinned))
                assert "start a new chat" in text.lower() and PIN not in text

    world(scenario)


@pytest.mark.parametrize("old_setting", [{}, {"perChat": True}, {"perChat": False}], ids=["none", "on", "off"])
@pytest.mark.parametrize("entry", ["removed", "left"])
def test_two_chats_after_a_retired_pin_are_two_new_members(world, entry, old_setting):
    """The reported fault: one fixed chat was retired, and every other chat was refused with it."""
    async def scenario(here):
        pinned, first, second = chats(3)
        shared = here.shared_entry(pinned)
        with here.dsh.daemon():
            async with here.host({}, shared) as host:  # Before: only the shared entry.
                await host.ask("chat", chat=pinned)
                retired = (await host.shared(pinned, "register", **role(pinned)))["member_id"]
                await host.shared(pinned, "retire_identity")
                await host.ask("chat", chat=first)
                await host.shared(first, "register", error="member_retired", **role(first))

            row = here.row(**old_setting)
            async with here.host(row, shared if entry == "left" else None) as host:
                await host.open(first, op="reopen")
                await host.open(second)
                members = await asyncio.gather(host.register(first), host.register(second))
                assert len({retired, *members}) == 3
                for chat, member in zip((first, second), members, strict=True):
                    await assert_member(host, chat, member)
                if entry == "left":
                    # In a chat, the entry's name belongs to the chat's own tool.
                    for chat, member in zip((first, second), members, strict=True):
                        assert (await host.shared(chat, "register", **role(chat)))["member_id"] == member
                    assert await host.refused(None, "register", **role(first)) == NOT_STARTED

                # The retired chat itself has its own process, which doesn't bring its identity back.
                await host.open(pinned, op="reopen")
                text = await host.call(pinned, "register", error="member_retired", **role(pinned))
                assert "start a new chat" in text.lower() and PIN not in text
                await host.call(pinned, "list_rooms", error="member_retired")
                for chat, member in zip((first, second), members, strict=True):
                    await assert_member(host, chat, member)

    world(scenario)


@pytest.mark.parametrize("pin", ["live", "retired"])
@pytest.mark.parametrize(("lacks", "old_setting"), [
    ("command", {}), ("command", {"perChat": True}),
    ("TEAMUP_SOCKET", {}), ("TEAMUP_BINDING_KEY", {}), ("connection", {}),
], ids=["command", "command-perChat-on", "TEAMUP_SOCKET", "TEAMUP_BINDING_KEY", "connection"])
def test_a_row_that_is_not_complete_beside_a_pinned_entry(world, lacks, old_setting, pin):
    """Only a row without any connection leaves the entry alone. Every other one was meant to be set up."""
    async def scenario(here):
        pinned, other = chats(2)
        shared = here.shared_entry(pinned)
        row = here.row()
        gone = {"command": ["command"], "connection": here.connection()}.get(lacks, [lacks])
        row["env"] = {name: value for name, value in row["env"].items() if name not in gone}
        row = {name: value for name, value in row.items() if name not in gone} | old_setting
        empty = here.directory / "path"  # So that the default command never finds a teamup-mcp of this computer.
        empty.mkdir()
        with here.dsh.daemon():
            async with here.host({}, shared) as host:
                await host.ask("chat", chat=pinned)
                member = (await host.shared(pinned, "register", **role(pinned)))["member_id"]
                if pin == "retired":
                    await host.shared(pinned, "retire_identity")

            async with here.host(row, shared, path=empty) as host:
                started = len(here.processes())
                await host.ask("reopen", chat=pinned)
                await host.ask("chat", chat=other)
                for chat in (pinned, other):
                    if lacks == "command":
                        async with asyncio.timeout(allow(20)):
                            while (line := await host.refused(chat, "register", **role(chat))) == WAIT:
                                await asyncio.sleep(0.1)
                        assert line == NOT_STARTED
                    elif lacks != "connection":
                        assert await host.refused(chat, "register", **role(chat)) == NOT_CONNECTED
                    elif pin == "retired":
                        text = await host.shared(chat, "register", error="member_retired", **role(chat))
                        assert has_notice(text, pinned)
                    else:
                        answer = await host.shared(chat, "register", **role(pinned))
                        assert answer["member_id"] == member and has_notice(answer.text, pinned)
                    assert await host.ask("own_tools", chat=chat) == {}
                assert len(here.processes()) == started
                logs = [line for line in await host.ask("logs") if "teamup" in line.lower()]
                if lacks != "command":
                    assert any(lacks in line for line in logs), logs
            assert set(here.dsh.sessions()) == {pinned}

    world(scenario)


def test_switching_the_route_off_and_on_again(world):
    async def scenario(here):
        pinned, other, child = chats(3)
        off = {"perChat": False}
        with here.dsh.daemon():
            async with here.host() as host:
                await host.open(pinned, other)
                members = {chat: await host.register(chat) for chat in (pinned, other)}

            # Off with a pinned entry: every chat and child acts as the pinned chat, and says so.
            async with here.host(off, here.shared_entry(pinned)) as host:
                logs = "\n".join(await host.ask("logs"))
                assert "teamup" in logs.lower() and "pin" in logs.lower(), logs
                for chat in (pinned, other):
                    await host.ask("reopen", chat=chat)
                await host.ask("child", chat=child, parent=other)
                for chat in (pinned, other, child):
                    status = await host.shared(chat, "binding_status")
                    assert status["bound_member"]["member_id"] == members[pinned]
                    assert has_notice(status.text, pinned)
                await host.ask("close", chat=child)

            # Off without a pin: nobody is guessed. The entry names its harness, because a
            # process that is told nothing cannot know that DSH started it.
            before = here.dsh.sessions()
            entry = here.shared_entry(None, "--identity-source", "dsh")
            async with here.host(off, entry) as host:
                await host.ask("reopen", chat=other)
                await host.ask("reopen", chat=child)
                for chat in (other, child):
                    text = await host.shared(chat, "register", error="invalid_request", **role(chat))
                    assert "chat ID" in text and "per-chat" in text, text
            assert here.dsh.sessions() == before

            # On again: each chat has the member it had.
            async with here.host() as host:
                await host.open(pinned, other, op="reopen")
                for chat, member in members.items():
                    await assert_member(host, chat, member)
                assert await host.register(other) == members[other]

    world(scenario)


@pytest.mark.parametrize("kind", ["child", "fork"])
def test_a_child_agent_is_its_own_chat(world, kind):
    async def scenario(here):
        parent, child = chats(2)
        with here.dsh.daemon():
            async with here.host(here.row(childAgentTools=True)) as host:
                await host.open(parent)
                member = await host.register(parent)
                await host.open(child, op=kind, parent=parent)
                # It inherits nothing and nobody registers it.
                await host.call(child, "list_rooms", error="not_registered")
                own = await host.register(child)
                assert own != member
                await assert_member(host, child, own)
                await assert_member(host, parent, member)
                await host.call(child, "retire_identity")
                await assert_member(host, parent, member)

    world(scenario)


def test_a_child_agent_without_the_setting_cannot_act_at_all(world):
    async def scenario(here):
        pinned, parent, child, fork = chats(4)
        with here.dsh.daemon():
            async with here.host(shared=here.shared_entry(pinned)) as host:
                await host.open(parent)
                await host.register(parent)
                await host.ask("child", chat=child, parent=parent)
                await host.ask("fork", chat=fork, parent=parent)
                for chat in (child, fork):
                    assert await host.refused(chat, "register", **role(chat)) == CHILD
                    assert await host.ask("own_tools", chat=chat) == {}
                    assert here.processes(chat=chat) == []
            assert set(here.dsh.sessions()) == {parent}

    world(scenario)


@asynccontextmanager
async def woken(here, settings=None, shared=None, room_id=None):
    """A DSH whose wake bridge the Client uses, and a room with a sender in it.

    With the ``room_id`` of an earlier one, everything has been restarted and the room goes on.
    """
    here.state.unlink(missing_ok=True)
    async with here.host(here.row(**(settings or {})), shared) as host:
        await until(here.state.is_file)
        config = json.loads(here.dsh.config_path.read_text())
        here.dsh.config_path.write_text(json.dumps(config | {"dsh_state": str(here.state)}))
        with here.sender.daemon(), here.dsh.daemon():
            async with here.sender.agent() as sender:
                if room_id is None:
                    _, room_id = await register_sender(sender, "DSH chats")
                owner = (await tool(sender, "binding_status"))["bound_member"]

                async def join(chat):
                    member = await host.register(chat)
                    await host.call(chat, "join_room", room_id=room_id)
                    board = await host.call(chat, "get_board", room_id=room_id)
                    await host.call(chat, "ack_board", room_id=room_id, version=board["version"])
                    here.dsh.owner(
                        "wake", "--config", str(here.dsh.config_path), INSTALL, chat,
                        "--room", room_id, "--sender", owner["member_id"],
                    )
                    return member

                async def mention(member, text):
                    return (await tool(
                        sender, "send_message", room_id=room_id, client_message_id=str(uuid4()),
                        text=text, mention_member_id=member,
                    ))["message_id"]

                yield SimpleNamespace(host=host, join=join, mention=mention, room_id=room_id)


async def prompted(host, text, limit=15):
    """The chats that DSH was asked to prompt with ``text``."""
    deadline = asyncio.get_running_loop().time() + allow(limit)
    while asyncio.get_running_loop().time() < deadline:
        found = [row["sessionId"] for row in await host.ask("prompts") if text in row["text"]]
        if found:
            return found
        await asyncio.sleep(0.1)
    return []


def test_a_mention_wakes_the_chat_of_the_member_it_names(world):
    async def scenario(here):
        first, second, child = chats(3)
        async with woken(here, {"childAgentTools": True}) as room:
            host = room.host
            await host.open(first, second)
            await host.open(child, op="child", parent=first)
            members = {chat: await room.join(chat) for chat in (first, second, child)}
            for number, chat in enumerate((second, first, child)):
                text = f"Look at item number {number}."
                await room.mention(members[chat], text)
                assert await prompted(host, text) == [chat]
            assert len(await host.ask("prompts")) == 3

    world(scenario)


def test_a_mention_for_a_closed_chat_waits_until_it_is_open_again(world):
    async def scenario(here):
        first, second = chats(2)
        async with woken(here) as room:
            host = room.host
            await host.open(first, second)
            members = {chat: await room.join(chat) for chat in (first, second)}
            await host.ask("close", chat=first)
            text = "This waits for the first chat."
            message_id = await room.mention(members[first], text)
            # A later mention that arrives shows that the first has had its turn.
            await room.mention(members[second], "This does not wait.")
            assert await prompted(host, "This does not wait.") == [second]
            assert await prompted(host, text, limit=3) == []
            assert len(here.processes(chat=first)) == 1  # Nothing was started for it either.
            page = await host.call(second, "notifications")
            assert message_id not in [row.get("message_id") for row in page["notifications"]]

            await host.open(first, op="reopen")
            await assert_member(host, first, members[first])
            page = await host.call(first, "notifications")
            assert message_id in [row.get("message_id") for row in page["notifications"]]
            assert await prompted(host, text, limit=30) == [first]

    world(scenario)


async def assert_woken_without_tools(room, chat, member, text, reason):
    """The mention prompts this open chat and nobody else, and it cannot act as another chat."""
    host = room.host
    await room.mention(member, text)
    assert await prompted(host, text) == [chat]
    assert await host.ask("own_tools", chat=chat) == {}
    assert await host.refused(chat, "binding_status") == reason


def test_a_mention_wakes_an_open_chat_whose_start_failed(world):
    async def scenario(here):
        first, second = chats(2)
        async with woken(here, shared=here.shared_entry(second)) as room:
            host = room.host
            await host.open(first, second)
            members = {chat: await room.join(chat) for chat in (first, second)}
            await host.ask("close", chat=first)
            here.break_start(first)
            logged = len(await host.ask("logs"))
            await host.ask("reopen", chat=first)
            await until(lambda: set(here.processes(chat=first)[1:]) & set(here.processes("end", first)), timeout=20)
            async with asyncio.timeout(allow(20)):  # The plugin has noticed when it logs the reason.
                while len(await host.ask("logs")) == logged:
                    await asyncio.sleep(0.05)
            assert await host.ask("own_tools", chat=first) == {}

            await assert_woken_without_tools(room, first, members[first], "Your start failed.", NOT_STARTED)
            # The other chat is itself all along, and gets its own mention only.
            await room.mention(members[second], "Yours works.")
            assert await prompted(host, "Yours works.") == [second]
            await assert_member(host, second, members[second])
            assert [row["sessionId"] for row in await host.ask("prompts")] == [first, second]

            # Once it starts again, it's the same member.
            here.break_start()
            await host.ask("close", chat=first)
            await host.open(first, op="reopen")
            await assert_member(host, first, members[first])

    world(scenario)


@pytest.mark.parametrize("kind", ["child", "fork"])
def test_a_mention_wakes_a_child_agent_whose_tools_were_switched_off(world, kind):
    async def scenario(here):
        parent, child = chats(2)
        async with woken(here, {"childAgentTools": True}) as room:
            await room.host.open(parent)
            await room.host.open(child, op=kind, parent=parent)
            members = {chat: await room.join(chat) for chat in (parent, child)}
        started = len(here.processes(chat=child))

        off = {"childAgentTools": False}
        async with woken(here, off, here.shared_entry(parent), room.room_id) as room:
            host = room.host
            await host.open(parent, op="reopen")
            await host.ask("reopen", chat=child)
            await assert_woken_without_tools(room, child, members[child], "This is for the child.", CHILD)
            await room.mention(members[parent], "This is for the parent.")
            assert await prompted(host, "This is for the parent.") == [parent]
            await assert_member(host, parent, members[parent])
            assert [row["sessionId"] for row in await host.ask("prompts")] == [child, parent]
            assert len(here.processes(chat=child)) == started  # The wake started nothing for it.

    world(scenario)


def test_an_open_chat_that_cannot_be_woken_registers_and_is_told_why(world):
    async def scenario(here):
        [chat] = chats(1)
        with here.dsh.daemon():  # This Client has no DSH wake state.
            async with here.host() as host:
                await host.open(chat)
                await assert_member(host, chat, await host.register(chat))
                status = await host.call(chat, "binding_status")
                assert here.dsh.sessions()[chat]["wake_capable"] is False
                assert status["wake_readiness"]["poll"], status.text

    world(scenario)


def test_the_connection_of_a_row_may_be_a_private_profile(world):
    async def scenario(here):
        path = here.dsh.config_path.with_name("dsh-profile.json")
        path.touch(mode=0o600)
        path.write_text(json.dumps({
            "socket_path": str(here.dsh.socket_path), "binding_key": here.dsh.install_key,
        }))
        first, second = chats(2)
        with here.dsh.daemon():
            async with here.host(here.row({"TEAMUP_PROFILE": str(path)})) as host:
                await host.open(first, second)
                assert await host.register(first) != await host.register(second)

    world(scenario)


def test_a_leftover_entry_under_another_name_sends_a_chat_to_its_own_tool(world):
    """Case D4 of docs/modules/joining.md."""
    async def scenario(here):
        pinned, first, second = chats(3)
        with here.dsh.daemon():
            async with here.host(shared=here.shared_entry(pinned, name="company_chat")) as host:
                await host.open(first, second)
                members = []
                for chat in (first, second):
                    line = await host.refused(chat, "register", entry="company_chat", **role(chat))
                    name = (await host.ask("own_tools", chat=chat))["teamup_register"]
                    assert line == OWN_TOOL.format(name)
                    answer = await host.ask("call_named", chat=chat, name=name, args=role(chat))
                    members.append(settle(answer, None)["member_id"])
                assert len(set(members)) == 2
                for chat, member in zip((first, second), members, strict=True):
                    await assert_member(host, chat, member)
            assert set(here.dsh.sessions()) == {first, second}

    world(scenario)


def test_the_connection_file_connects_a_row_that_names_none(world):
    async def scenario(here):
        here.write_connection_file()
        first, second, child = chats(3)
        with here.dsh.daemon():
            async with here.host(here.unconnected_row()) as host:
                await host.open(first, second)
                members = [await host.register(chat) for chat in (first, second)]
                assert len(set(members)) == 2
                await host.ask("child", chat=child, parent=first)
                assert await host.ask("own_tools", chat=child) == {}
            assert set(here.dsh.sessions()) == {first, second}

            # The same chats keep their members when the row names the same connection itself.
            here.write_connection_file(socket_path=str(here.directory / "nobody.sock"), binding_key="nobody")
            async with here.host() as host:
                await host.open(first, second, op="reopen")
                for chat, member in zip((first, second), members, strict=True):
                    await assert_member(host, chat, member)

    world(scenario)


def test_the_processes_end_by_themselves_when_dsh_is_killed(world):
    async def scenario(here):
        first, second = chats(2)
        with here.dsh.daemon():
            async with here.host() as host:
                await host.open(first, second)
                await host.register(first)
                started = here.processes()
                assert len(started) == 2
                host.child.kill()
                await host.child.wait()
                await until(lambda: set(here.processes("end")) == set(started), timeout=20)
                await until(lambda: not any(map(alive, started)))

    world(scenario)
