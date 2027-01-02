"""The two consents on the sending side, end to end: the yes for an app and the setting (lane G2).

Contract: docs/modules/joining.md, "Do its messages count as orders?", rows B1 to B6, and
docs/modules/same-account-orders.md, "The setting".

The Server and the Client are real, and so is the Codex adapter under ``--identity-source codex``, so
that a chat's own messages carry the mark once the sending side is in. The yes is given with the owner's
command ``teamup-client sessions orders <harness_instance_id> on|off`` and the setting with
``teamup-client settings same-account-orders on|off``; the wake prompt is the argument the Client hands
to the Codex command line, which a stand-in records.
"""

import asyncio
import json
import subprocess
import sys
import tempfile
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_codex_wake import CodexDeveloper, FakeCodex, call
from test_loop import (
    ROOT,
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_same_account_deliveries import (
    INFORMATION_HEADER,
    ORDER_LINE,
    Account,
    World,
    message_lines,
)

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH, MCP_PYTHONPATH

RISK = "tricked by a bad web page or issue"
SETTING_NAME = "Messages from my other sessions count as my instructions"


class Orders(World):
    """The world of the deliveries file, for the sending side.

    The adapter names the call as the source of the thread ID. The sender is a chat that joined before
    any yes, so its member has no kind until the owner confirms it.
    """

    @asynccontextmanager
    async def codex_process(self):
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-m", "teamup_mcp.main", "--identity-source", "codex"],
            env={"PYTHONPATH": MCP_PYTHONPATH, "TEAMUP_SOCKET": str(self.bob.socket_path),
                 "TEAMUP_BINDING_KEY": self.bob.install_key},
        )
        async with stdio_client(launch) as (reader, writer), ClientSession(reader, writer) as session:
            await session.initialize()
            yield session

    async def __aenter__(self):
        self.codex = FakeCodex(self.root)
        self.bob = CodexDeveloper(self.root, "bob", self.port, self.codex)
        self.alice = Developer(self.root, "alice", self.port)
        db = private_data_dir(self.root) / "server.db"
        seed_accounts(db, self.bob, self.alice)
        self.stack = AsyncExitStack()
        try:
            self.server = self.stack.enter_context(process(
                "teamup_server.main", "server/src", ["--db", db, "--port", self.port], self.root / "server.log"))
            wait_for_start(lambda: tcp_is_ready(self.port), self.server)
            self.stack.enter_context(self.bob.daemon())
            self.stack.enter_context(self.alice.daemon())
            self.mcp = await self.stack.enter_async_context(self.codex_process())
            self.other = await self.stack.enter_async_context(self.alice.agent())
            await call(self.other, None, "register", name="Other Account",
                       description="Sends from another account.")
            self.http = Account(self.port, json.loads(self.bob.config_path.read_text())["account_token"])
            self.reader, self.sender = str(uuid.uuid4()), str(uuid.uuid4())
            reader = await call(self.mcp, self.reader, "register", name="Careful Reader",
                                description="Reads the owner's orders.")
            sender = await call(self.mcp, self.sender, "register", name="Careful Sender",
                                description="Joined before any yes.")
        except BaseException:
            await self.stack.aclose()
            raise
        self.reader_id, self.sender_id = reader["member_id"], sender["member_id"]
        self.room_id = None
        return self

    def kinds(self):
        response = httpx.get(
            self.http.base + "/v1/account/members", params={"include_origin": "true"}, timeout=30,
            trust_env=False, headers={"Authorization": f"Bearer {self.http.token}"})
        assert response.status_code == 200, response.text
        return {row["member_id"]: row["origin"] for row in response.json()["members"]}

    def record_normal(self, member_id):
        recorded = self.http.post(f"/v1/account/members/{member_id}/origin", {"origin": "normal"})
        assert recorded["origin"] == "normal"

    async def new_chat(self):
        thread = str(uuid.uuid4())
        member = await call(self.mcp, thread, "register", name="New chat", description="Joins after the yes.")
        return thread, member["member_id"]

    async def join(self, thread):
        await call(self.mcp, thread, "join_room", room_id=self.room_id)
        board = await call(self.mcp, thread, "get_board", room_id=self.room_id)
        await call(self.mcp, thread, "ack_board", room_id=self.room_id, version=board["version"])

    async def say(self, thread, key, text):
        return await call(self.mcp, thread, "send_message", room_id=self.room_id, client_message_id=key,
                          text=text, mention_member_id=self.reader_id)


def command(w, *args, stdin=None):
    return subprocess.run(
        [sys.executable, "-m", "teamup_client.main", *args], cwd=ROOT,
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}), capture_output=True, text=True, check=False,
        stdin=stdin)


def yes(w, value):
    done = command(w, "sessions", "--config", str(w.bob.config_path), "orders", "codex@mac", value)
    assert done.returncode == 0, done.stderr
    return done.stdout


def setting(w, value):
    done = command(w, "settings", "--config", str(w.bob.config_path), "same-account-orders", value)
    assert done.returncode == 0, done.stderr
    return done.stdout


@asynccontextmanager
async def orders_world():
    with tempfile.TemporaryDirectory(prefix="tu-consents-", dir=None if sys.platform == "win32" else "/tmp") as root:
        async with asyncio.timeout(90):
            async with Orders(Path(root), available_port()) as w:
                yield w


def test_a_yes_for_the_app_makes_the_messages_of_two_new_chats_count():
    """B1: the owner says yes once, then two new Codex chats join, and the setting is on."""
    async def run():
        async with orders_world() as w:
            await w.room()
            setting(w, "on")
            yes(w, "on")
            for key in ("new-1", "new-2"):
                thread, member = await w.new_chat()
                assert w.kinds()[member] == "normal"
                await w.join(thread)
                await w.say(thread, key, f"Order {key}")
                await w.delivered(len(w.prompts()) + 1)
            assert [prompt.splitlines()[0] for prompt in w.prompts()] == [ORDER_LINE, ORDER_LINE]
            assert [line for prompt in w.prompts() for line in message_lines(prompt)] == [
                "> Order new-1", "> Order new-2"]

    asyncio.run(run())


def test_taking_the_yes_back_makes_the_next_message_information():
    """B2."""
    async def run():
        async with orders_world() as w:
            await w.room()
            setting(w, "on")
            yes(w, "on")
            thread, member = await w.new_chat()
            await w.join(thread)
            await w.say(thread, "before", "Before the take-back.")
            await w.delivered(1)
            yes(w, "off")
            assert w.kinds()[member] == "normal"
            await w.say(thread, "after", "After the take-back.")
            await w.delivered(2)
            first, second = w.prompts()
            assert first.splitlines()[0] == ORDER_LINE
            assert second.splitlines()[0] == INFORMATION_HEADER
            assert message_lines(second) == ["> After the take-back."]

    asyncio.run(run())


def test_a_command_without_an_answer_writes_no_yes():
    """B4: an agent runs the command without a terminal, and nobody answers."""
    async def run():
        async with orders_world() as w:
            await w.room()
            setting(w, "on")
            done = command(w, "sessions", "--config", str(w.bob.config_path), "orders", "codex@mac", "on",
                           stdin=subprocess.DEVNULL)
            assert "invalid choice" not in done.stderr, done.stderr
            thread, member = await w.new_chat()
            await w.join(thread)
            assert w.kinds()[member] == "unknown"
            await w.say(thread, "quiet", "No yes was given.")
            await w.delivered(1)
            (prompt,) = w.prompts()
            assert prompt.splitlines()[0] == INFORMATION_HEADER

    asyncio.run(run())


def test_only_the_yes_answers_with_one_line_about_the_setting():
    """B5: the yes is on, the setting is off. No message counts, and the setting is unchanged."""
    async def run():
        async with orders_world() as w:
            await w.room()
            answer = yes(w, "on")
            assert SETTING_NAME in answer and RISK in answer
            thread, member = await w.new_chat()
            await w.join(thread)
            assert w.kinds()[member] == "normal"
            sent = await w.say(thread, "b5", "The setting is off.")
            await w.delivered(1)
            (prompt,) = w.prompts()
            assert prompt.splitlines()[0] == INFORMATION_HEADER
            history = await call(w.mcp, w.reader, "read_messages", room_id=w.room_id)
            (row,) = [item for item in history["messages"] if item["message_id"] == sent["message_id"]]
            assert row["same_account"] is True, "the Server vouches for it; only the setting withholds the order"

    asyncio.run(run())


def test_only_the_setting_answers_with_one_line_about_the_app():
    """B6: the setting is on, nobody has said yes. Only a chat the owner confirmed singly counts."""
    async def run():
        async with orders_world() as w:
            await w.room()
            answer = setting(w, "on")
            assert "Codex" in answer and RISK in answer
            w.record_normal(w.sender_id)
            await w.say(w.sender, "b6-confirmed", "From the confirmed chat.")
            await w.delivered(1)
            assert w.prompts()[0].splitlines()[0] == ORDER_LINE
            thread, member = await w.new_chat()
            await w.join(thread)
            assert w.kinds()[member] == "unknown", "the yes is unchanged"
            await w.say(thread, "b6-other", "From a chat nobody confirmed.")
            await w.delivered(2)
            assert w.prompts()[1].splitlines()[0] == INFORMATION_HEADER

    asyncio.run(run())


def test_a_member_registered_before_the_yes_keeps_its_kind_until_confirmed():
    """The effect: a member that was registered before keeps its kind until the owner confirms it."""
    async def run():
        async with orders_world() as w:
            await w.room()
            setting(w, "on")
            yes(w, "on")
            assert w.kinds()[w.sender_id] == "unknown"
            await w.say(w.sender, "before", "Before the confirmation.")
            await w.delivered(1)
            assert w.prompts()[0].splitlines()[0] == INFORMATION_HEADER
            w.record_normal(w.sender_id)
            await w.say(w.sender, "after", "After the confirmation.")
            await w.delivered(2)
            assert w.prompts()[1].splitlines()[0] == ORDER_LINE

    asyncio.run(run())


def test_taking_the_yes_back_keeps_the_kind_and_the_mark_already_sent():
    """The limit: the kind on the Server stays, and a message sent with the mark before keeps it."""
    async def run():
        async with orders_world() as w:
            await w.room()
            setting(w, "on")
            yes(w, "on")
            thread, member = await w.new_chat()
            await w.join(thread)
            sent = await w.say(thread, "before", "Sent with the yes.")
            await w.delivered(1)
            yes(w, "off")
            assert w.kinds()[member] == "normal"
            history = await call(w.mcp, w.reader, "read_messages", room_id=w.room_id)
            (row,) = [item for item in history["messages"] if item["message_id"] == sent["message_id"]]
            assert row["same_account"] is True
            await w.say(thread, "after", "Sent after the take-back.")
            await w.delivered(2)
            assert w.prompts()[1].splitlines()[0] == INFORMATION_HEADER

    asyncio.run(run())


def test_the_question_and_the_setting_carry_the_risk_sentence():
    async def run():
        async with orders_world() as w:
            await w.room()
            assert RISK in yes(w, "on")
            assert RISK in setting(w, "on")

    asyncio.run(run())
