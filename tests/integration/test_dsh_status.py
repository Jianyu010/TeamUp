"""The wake status of a DSH chat is true while its app is away, and no mention is lost (#1039).

The real Server, Client, MCP adapter and wake plugin run here; only the DSH app is a stand-in.
"""

import asyncio
import json
import os
import socket
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._reachability import BLOCKER_ACTIONS
from test_dsh_wake import (
    DSH_INSTANCE,
    LEGACY_CONTROLLER,
    TRACKED_CONTROLLER,
    bridge_records,
    running_bridge,
)
from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    trust_room_accounts,
    wait_for_start,
)
from test_wake import (
    InstallDeveloper,
    desktop_states,
    harness_states,
    register_sender,
    until,
)

from tests._env import allow

ROLE = {"name": "DSH reviewer", "description": "Reviews changes in DSH."}
READY = {"state": "ready", "rooms": None, "blocker": None, "action": None, "poll": None}


class App:
    """The stand-in for one DSH installation, which can stop and start at the same path."""

    def __init__(self, state, controller=TRACKED_CONTROLLER):
        self.state, self.controller = state, controller
        self.capture = state.parent / "prompts.jsonl"
        self._running = None

    def start(self):
        self.state.unlink(missing_ok=True)  # A killed app leaves it behind, and its successor replaces it.
        for name in ("complete-turn", "claim-before-edit"):
            (self.state.parent / name).unlink(missing_ok=True)
        self._running = running_bridge(self.state, self.controller)
        self._running.__enter__()

    def stop(self):
        if self._running is not None:
            running, self._running = self._running, None
            running.__exit__(None, None, None)

    def texts(self):
        """Every text that reached the chat, in order, also from before a restart."""
        rows = bridge_records(self.capture)
        if self.controller is TRACKED_CONTROLLER:
            rows = [row["item"] for row in rows if row["operation"] in ("submit", "edit")]
        return [row["content"][0]["text"] for row in rows]

    def finish_turn(self):
        """End the turn of what is queued, if anything is."""
        ended = [row["operation"] for row in bridge_records(self.capture)]
        if ended.count("submit") > ended.count("complete"):
            (self.state.parent / "complete-turn").touch()

    def turns_with(self, text):
        return sum(
            text in row["item"]["content"][0]["text"]
            for row in bridge_records(self.capture) if row["operation"] == "claim"
        )

    def close_chat(self, closed=True):
        marker = self.state.parent / "chat-closed"
        marker.touch() if closed else marker.unlink()


@contextmanager
def running_app(state, controller=TRACKED_CONTROLLER):
    app = App(state, controller)
    app.start()
    try:
        yield app
    finally:
        app.stop()


class Chat:
    """Bob's DSH chat in a room with Alice."""

    def __init__(self, root, settings, *, installed=False):
        """``installed`` gives the chat an installation and accounts, so that it may reconnect itself."""
        self.root, self.port, self.installed = root, available_port(), installed
        self.alice = Developer(root, "alice", self.port)
        self.bob = (
            InstallDeveloper(root, "bob", self.port, auto_approve=True)
            if installed else Developer(root, "bob", self.port)
        )
        self.session, self.accounts = str(uuid4()), None
        self.change(**settings)
        if installed:
            self.accounts = seed_accounts(private_data_dir(root) / "server.db", self.alice, self.bob)
            return
        config = self.config()
        config["bindings"][0].update(
            harness_instance_id=DSH_INSTANCE, session_key=self.session, harness="dsh"
        )
        self.bob.config_path.write_text(json.dumps(config))

    def config(self):
        return json.loads(self.bob.config_path.read_text())

    def change(self, **settings):
        """Set these keys of the profile; None removes one."""
        config = {key: value for key, value in (self.config() | settings).items() if value is not None}
        self.bob.config_path.write_text(json.dumps(config))

    def agent(self):
        open_agent = self.bob.session if self.installed else self.bob.agent
        return open_agent({"TEAMUP_DSH_SESSION": self.session})

    async def join(self, agent, sender):
        _, self.room_id = await register_sender(sender, "DSH status")
        if self.accounts:
            await trust_room_accounts(self.port, sender, self.accounts["alice"], self.room_id, "bob")
        self.member = (await tool(
            agent, "register", **ROLE,
        ))["member_id"]
        await tool(agent, "join_room", room_id=self.room_id)
        board = await tool(agent, "get_board", room_id=self.room_id)
        await tool(agent, "ack_board", room_id=self.room_id, version=board["version"])

    async def reconnect(self, agent, how):
        if how == "connect_binding":
            await tool(agent, "connect_binding", member_id=self.member)
        else:
            assert (await tool(agent, "register", **ROLE))["member_id"] == self.member

    async def mention(self, sender, text):
        return (await tool(
            sender, "send_message", room_id=self.room_id, client_message_id=str(uuid4()),
            text=text, mention_member_id=self.member,
        ))["message_id"]

    async def answer(self, agent, message):
        [event] = [row[0] for row in desktop_states(self.bob) if row[1] == message]
        await tool(
            agent, "send_message", room_id=self.room_id, client_message_id=f"wake-{event}",
            wake_event_id=event, text="Done.",
        )

    async def arrive(self, app, agent, mentions):
        """These mentions reach the chat, which answers each one and ends its turn.

        Without an answer TeamUp would rightly remind the chat of them once (#1026).
        """
        for message, text in mentions.items():
            await until(lambda text=text: any(text in prompt for prompt in app.texts()), timeout=45)
            await self.answer(agent, message)

        def settled():
            app.finish_turn()
            states = harness_states(self.bob)
            return all(states.get(message) == "submitted" for message in mentions)

        await until(settled, timeout=45)


@contextmanager
def server(chat):
    keys = {} if chat.accounts else {"alice": chat.alice.enrollment_key, "bob": chat.bob.enrollment_key}
    with process(
        "teamup_server.main", "server/src",
        ["--db", private_data_dir(chat.root) / "server.db", "--port", chat.port],
        chat.root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": json.dumps(keys)},
    ) as child:
        wait_for_start(lambda: tcp_is_ready(chat.port), child)
        yield


async def readiness(agent):
    return (await tool(agent, "binding_status"))["wake_readiness"]


async def becomes(agent, wanted, timeout=20):
    """The first readiness that fits, or the last one as the failure."""
    last = None
    try:
        async with asyncio.timeout(allow(timeout)):
            while not wanted(last := await readiness(agent)):
                await asyncio.sleep(0.2)
    except TimeoutError:
        pytest.fail(f"The wake readiness stayed {last}")
    return last


def run(scenario, limit=150):
    async def bounded(root):
        async with asyncio.timeout(allow(limit)):
            await scenario(root)

    base = None if sys.platform == "win32" else "/tmp"
    with tempfile.TemporaryDirectory(prefix="tu-dsh-", dir=base) as directory:
        asyncio.run(bounded(Path(directory)))


@contextmanager
def away(app, how):
    """Make the state file useless in one way; afterwards the app is there again at the same path."""
    before = app.state.read_text()
    if how == "invalid":
        app.state.write_text('{"version": 1, "lifecycleStatus"')
    else:
        app.stop()
        app.state.unlink(missing_ok=True)
        if how == "process dead":
            app.state.write_text(before)
    yield json.loads(before)["token"]
    if how == "invalid":
        app.state.write_text(before)
    else:
        app.start()


def assert_unavailable(status, app, token):
    assert status["state"] == "no_driver", status
    assert status["blocker"] == "driver_unavailable"
    assert status["action"]
    assert status["poll"]["interval_seconds"] == 60
    assert status["poll"]["instruction"]
    assert token not in json.dumps(status) and str(app.state) not in json.dumps(status)


@pytest.mark.parametrize("how", ["file gone", "invalid", "process dead"])
def test_the_status_follows_the_state_file_and_waiting_mentions_arrive_once(how):
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                before, after = "Before the app went away.", "After all of them."
                await chat.arrive(app, agent, {await chat.mention(sender, before): before})

                with away(app, how) as token:
                    # At once, not only after a wake has failed: nothing was sent yet.
                    assert_unavailable(await readiness(agent), app, token)
                    texts = ["Waiting, number one.", "Waiting, number two."]
                    waiting = {await chat.mention(sender, text): text for text in texts}
                    await until(lambda: {harness_states(chat.bob).get(m) for m in waiting} == {"waiting"})
                    assert_unavailable(await readiness(agent), app, token)

                # The same Client goes on by itself.
                assert await readiness(agent) == READY
                await chat.arrive(app, agent, waiting)
                await chat.arrive(app, agent, {await chat.mention(sender, after): after})
                assert await readiness(agent) == READY
                assert {text: app.turns_with(text) for text in (before, *texts, after)} == dict.fromkeys(
                    (before, *texts, after), 1
                )
        assert token not in chat.bob.log.read_text(errors="replace")

    run(scenario)


def test_the_status_of_an_app_without_a_tracked_queue_is_true_too():
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state, LEGACY_CONTROLLER) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                with away(app, "file gone") as token:
                    assert_unavailable(await readiness(agent), app, token)
                assert await readiness(agent) == READY

    run(scenario)


@contextmanager
def without_queue_entry(app, capabilities):
    """A valid state file of the same live app that no longer names the tracked queue (#1083)."""
    before = app.state.read_text()
    data = json.loads(before)
    del data["capabilities"]
    app.state.write_text(json.dumps(data | capabilities))
    yield data["token"]
    app.state.write_text(before)


@pytest.mark.parametrize(
    "capabilities",
    [{}, {"capabilities": []}, {"capabilities": ["tracked-queue-v2"]}, {"capabilities": "tracked-queue-v1"}],
    ids=["no list", "empty list", "another entry", "no array"],
)
def test_a_state_file_without_the_queue_entry_is_not_ready_for_the_queue_driver(capabilities):
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                before, text, after = "With the entry.", "Waits for the entry.", "With the entry again."
                await chat.arrive(app, agent, {await chat.mention(sender, before): before})

                with without_queue_entry(app, capabilities) as token:
                    at_once = await readiness(agent)
                    message = await chat.mention(sender, text)
                    await until(lambda: harness_states(chat.bob).get(message) == "waiting")
                    await asyncio.sleep(3)
                    assert harness_states(chat.bob)[message] == "waiting"
                    assert not any(text in prompt for prompt in app.texts())
                    later = await readiness(agent)
                    # Checked after the mention, so that a failure also shows that it really waits.
                    assert_unavailable(at_once, app, token)
                    assert_unavailable(later, app, token)

                assert await readiness(agent) == READY
                await chat.arrive(app, agent, {message: text})
                await chat.arrive(app, agent, {await chat.mention(sender, after): after})
                assert [app.turns_with(each) for each in (before, text, after)] == [1, 1, 1]

    run(scenario)


def test_a_restarted_client_reaches_an_app_that_lost_its_tracked_queue():
    """What the action of ``driver_unavailable`` promises: the new Client picks the driver that fits."""
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon():
            async with chat.alice.agent() as sender:
                with chat.bob.daemon():
                    async with chat.agent() as agent:
                        await chat.join(agent, sender)
                        assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                        app.stop()
                        app.capture.unlink(missing_ok=True)
                        app.controller = LEGACY_CONTROLLER
                        app.start()
                        text = "For the older app."
                        message = await chat.mention(sender, text)
                        await until(lambda: harness_states(chat.bob).get(message) == "waiting")
                        assert_unavailable(
                            await readiness(agent), app, json.loads(state.read_text())["token"])
                with chat.bob.daemon():
                    async with chat.agent() as agent:
                        assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                        await until(lambda: any(text in prompt for prompt in app.texts()), timeout=45)
                        assert sum(text in prompt for prompt in app.texts()) == 1

    run(scenario)


def test_the_driver_without_a_queue_needs_no_queue_entry():
    """It was chosen for an older app, and stays right when a newer one starts at the same path."""
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state, LEGACY_CONTROLLER) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert "capabilities" not in json.loads(state.read_text())
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                text = "Without the entry."
                message = await chat.mention(sender, text)
                await until(lambda: any(text in prompt for prompt in app.texts()), timeout=45)
                await chat.answer(agent, message)
                assert await readiness(agent) == READY

                app.stop()
                app.capture.unlink(missing_ok=True)
                app.controller = TRACKED_CONTROLLER
                app.start()
                assert "tracked-queue-v1" in json.loads(state.read_text())["capabilities"]
                assert await readiness(agent) == READY
                text = "With the entry."
                await chat.mention(sender, text)
                await until(lambda: any(text in prompt for prompt in app.texts()), timeout=45)

    run(scenario)


def test_mentions_during_a_restart_of_the_app_arrive_once():
    """Nobody asks for the status here, so the delivery can't depend on that."""
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                app.stop()
                text = "Sent while the app restarts."
                message = await chat.mention(sender, text)
                await until(lambda: harness_states(chat.bob).get(message) == "waiting")
                app.start()
                await chat.arrive(app, agent, {message: text})
                after = "Sent afterwards."
                await chat.arrive(app, agent, {await chat.mention(sender, after): after})
                assert (app.turns_with(text), app.turns_with(after)) == (1, 1)

    run(scenario)


def test_a_chat_the_app_does_not_know_is_never_ready():
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                app.close_chat()
                text = "The app refuses this one."
                message = await assert_not_ready_after(chat, sender, agent, text)
                assert app.texts() == []

                app.close_chat(False)
                await chat.arrive(app, agent, {message: text})
                assert app.turns_with(text) == 1
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY

    run(scenario)


def assert_unreachable(status):
    """The state file is usable, so this is not ``driver_unavailable`` (mcp-client-v1.md#wake-readiness)."""
    assert (status["state"], status["blocker"]) == ("no_driver", "no_driver"), status
    assert status["action"] == BLOCKER_ACTIONS["no_driver"]
    assert status["poll"]["interval_seconds"] == 60
    assert status["poll"]["instruction"]


@contextmanager
def refusing(app):
    """The app is gone, but its state file is still there and names a live process (#1039)."""
    data = json.loads(app.state.read_text())
    app.stop()
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # Taken, so that nobody else can answer, and never listening.
        port = closed.getsockname()[1]
        app.state.write_text(json.dumps(
            data | {"pid": os.getpid(), "port": port, "url": f"http://127.0.0.1:{port}/wake"}
        ))
        yield


@contextmanager
def not_knowing(app):
    """The app answers, but it does not have the chat open."""
    app.close_chat()
    yield
    app.close_chat(False)
    app.stop()


async def assert_not_ready_after(chat, sender, agent, text):
    """This mention finds out; until then the status can't know, because it never asks the app."""
    message = await chat.mention(sender, text)
    await until(lambda: harness_states(chat.bob).get(message) == "waiting", timeout=20)
    assert_unreachable(await becomes(agent, lambda status: status["state"] != "ready"))
    return message


def test_a_chat_whose_app_refuses_the_connection_is_not_ready():
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                text = "Nobody listens for this one."
                with refusing(app):
                    message = await assert_not_ready_after(chat, sender, agent, text)
                app.start()
                await chat.arrive(app, agent, {message: text})
                assert app.turns_with(text) == 1
                assert await readiness(agent) == READY

    run(scenario)


@pytest.mark.parametrize("refusal", [refusing, not_knowing], ids=["refused", "not found"])
def test_a_new_start_of_the_app_clears_an_old_refusal_without_a_mention(refusal):
    """Otherwise the chat would stay unready until somebody happens to mention it."""
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                with refusal(app):
                    message = await assert_not_ready_after(chat, sender, agent, "Answered by hand.")
                    await chat.answer(agent, message)  # Nothing waits any more.
                    assert_unreachable(await readiness(agent))
                app.start()
                assert await readiness(agent) == READY
                assert app.texts() == []

    run(scenario)


@pytest.mark.parametrize("how", ["connect_binding", "register"])
def test_a_chat_that_connects_again_clears_an_old_refusal(how):
    """The same app at the same address has the chat open again, and no mention is waiting."""
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)}, installed=how == "connect_binding")
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                app.close_chat()
                message = await assert_not_ready_after(chat, sender, agent, "Answered by hand.")
                await chat.answer(agent, message)
                before = state.read_text()
                app.close_chat(False)
                # An ordinary call carries the same session reference, but it connects nothing.
                await tool(agent, "get_board", room_id=chat.room_id)
                assert_unreachable(await readiness(agent))
                await chat.reconnect(agent, how)
                assert await readiness(agent) == READY
                assert (state.read_text(), app.texts()) == (before, [])

                # If the app still refuses, the next mention finds out again.
                app.close_chat()
                await assert_not_ready_after(chat, sender, agent, "Refused again.")

    run(scenario)


@pytest.mark.parametrize("refusal", [refusing, not_knowing], ids=["refused", "not found"])
def test_a_refusal_waits_under_a_lost_queue_capability_and_stands_after_it_returns(refusal):
    """The same endpoint has a remembered refusal and loses tracked-queue-v1 (Q6).

    While the capability is missing the status names the state file, not the refusal. When the
    capability is back on that endpoint, with no reconnect and no wake in between, the refusal
    is still remembered and the status is plain ``no_driver`` again.
    """
    async def scenario(root):
        state = root / "dsh" / "teamup-wake.state.json"
        chat = Chat(root, {"dsh_state": str(state)})
        with running_app(state) as app, server(chat), chat.alice.daemon(), chat.bob.daemon():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                with refusal(app):
                    message = await assert_not_ready_after(chat, sender, agent, "Answered by hand.")
                    await chat.answer(agent, message)  # Nothing waits any more.
                    assert_unreachable(await readiness(agent))

                    with without_queue_entry(app, {"capabilities": []}) as token:
                        # Read at once, and again after a while: the refusal does not win.
                        assert_unavailable(await readiness(agent), app, token)
                        await asyncio.sleep(3)
                        assert_unavailable(await readiness(agent), app, token)

                    # The same endpoint again, and nothing happened in between.
                    assert_unreachable(await readiness(agent))
                    assert app.texts() == []
                app.start()
                assert await readiness(agent) == READY
                assert app.texts() == []

    run(scenario)


#: Loaded by the Client at its start. While the marker exists, saving the profile fails in the way it names.
FAILING_WRITES = """
import errno, os
from pathlib import Path
from teamup_client import _config

save = _config._write_contents


def fail(path, contents, *, previous=None, create=False):
    marker = Path(os.environ["DSH_TEST_WRITE_FAULT"])
    how = marker.read_text() if marker.exists() else ""
    if how:
        with marker.with_name("write-attempts").open("a") as attempts:
            attempts.write("1")
    if how == "no space":
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))
    if how == "changed":
        # Another program saves the profile between our reading and our writing.
        path.write_bytes(previous + b"\\n")
    return save(path, contents, previous=previous, create=create)


_config._write_contents = fail
"""


class Faults:
    """Makes the Client fail to save the DSH path, from ``start`` to ``stop``."""

    def __init__(self, root, chat):
        self.marker = root / "fault" / "write-fault"
        self.marker.parent.mkdir()
        (self.marker.parent / "sitecustomize.py").write_text(FAILING_WRITES)
        self.chat = chat
        # Only a path that differs from the saved one is written.
        self.new = root / "bob" / ".dsh" / "teamup-wake.state.json"
        self.new.parent.mkdir(parents=True)
        self.new.write_text("{}")

    @contextmanager
    def client(self):
        bob = self.chat.bob
        with process(
            "teamup_client.main", "client/shared/src", ["serve", "--config", bob.config_path], bob.log,
            {"DSH_TEST_WRITE_FAULT": str(self.marker)}, home=bob.config_path.parent,
            prepend=(self.marker.parent,),
        ) as child:
            wait_for_start(lambda: client_is_ready(bob.socket_path, child), child)
            yield

    def start(self, how):
        self.marker.write_text(how)
        self.logged = len(self.chat.bob.log.read_text())

    def stop(self):
        self.marker.unlink()

    def attempts(self):
        path = self.marker.with_name("write-attempts")
        return len(path.read_text()) if path.exists() else 0

    def log(self):
        """What the Client logged since ``start``, without the line it writes for every mention."""
        lines = self.chat.bob.log.read_text()[self.logged:].splitlines()
        return [line for line in lines if not line.startswith('{"event_id"')]


def pinned(root, *, installed=False):
    """A chat whose profile holds the saved path of the app, as a profile without its own setting does."""
    old = root / "dsh" / "teamup-wake.state.json"
    settings = {"dsh_state": None, "dsh_state_pinned": str(old), "dsh_pin_migrated": True}
    return old, Chat(root, settings, installed=installed)


@pytest.mark.parametrize("fault", ["changed", "no space"])
@pytest.mark.parametrize("how", ["connect_binding", "register"])
def test_a_path_that_cannot_be_saved_does_not_undo_a_reconnect(how, fault):
    async def scenario(root):
        old, chat = pinned(root, installed=how == "connect_binding")
        faults = Faults(root, chat)
        with running_app(old) as app, server(chat), chat.alice.daemon(), faults.client():
            async with chat.alice.agent() as sender, chat.agent() as agent:
                faults.new.unlink()  # It appears later, so that the first connection saves nothing.
                await chat.join(agent, sender)
                assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                app.close_chat()
                message = await assert_not_ready_after(chat, sender, agent, "Answered by hand.")
                await chat.answer(agent, message)
                app.close_chat(False)

                faults.new.write_text("{}")
                faults.start(fault)
                await chat.reconnect(agent, how)  # Fails here if the call answers with an error.
                assert faults.attempts() == 1, "the path was never saved, so nothing was tested"
                assert chat.config()["dsh_state_pinned"] == str(old)
                assert await readiness(agent) == READY  # The old refusal is gone.
                text = "After the failed save."
                await chat.arrive(app, agent, {await chat.mention(sender, text): text})
                assert app.turns_with(text) == 1

                with away(app, "file gone") as token:
                    await chat.reconnect(agent, how)
                    assert faults.attempts() == 2
                    assert_unavailable(await readiness(agent), app, token)
                said = faults.log()
                assert len(said) <= 2, said  # At most one line for each failure.
                for private in (str(root), chat.session, chat.member, token):
                    assert private not in "".join(said)

                faults.stop()
                await chat.reconnect(agent, how)
                assert chat.config()["dsh_state_pinned"] == str(faults.new)

    run(scenario)


@pytest.mark.parametrize("fault", ["changed", "no space"])
def test_a_path_that_cannot_be_saved_does_not_stop_a_first_registration(fault):
    """The Client starts to receive mentions only when it has finished the registration."""
    async def scenario(root):
        old, chat = pinned(root)
        faults = Faults(root, chat)
        with running_app(old) as app, server(chat), chat.alice.daemon(), faults.client():
            faults.start(fault)
            async with chat.alice.agent() as sender, chat.agent() as agent:
                await chat.join(agent, sender)
                assert faults.attempts() >= 1, "the path was never saved, so nothing was tested"
                text = "For a new member."
                await chat.arrive(app, agent, {await chat.mention(sender, text): text})
                assert await readiness(agent) == READY
                assert chat.config()["dsh_state_pinned"] == str(old)

    run(scenario)


@pytest.mark.parametrize("how", ["connect_binding", "register"])
def test_reconnecting_with_the_same_session_key_writes_the_new_path(how):
    """The chat kept its key and its member; only the app's files moved."""
    async def scenario(root):
        old = root / "dsh" / "teamup-wake.state.json"
        new = root / "bob" / ".dsh" / "teamup-wake.state.json"  # Where the Client looks by default.
        chat = Chat(
            root, {"dsh_state": None, "dsh_state_pinned": str(old), "dsh_pin_migrated": True},
            installed=how == "connect_binding",
        )
        with server(chat), chat.alice.daemon():
            async with chat.alice.agent() as sender:
                with chat.bob.daemon():
                    with running_app(old):
                        async with chat.agent() as agent:
                            await chat.join(agent, sender)
                    with running_app(new) as app:
                        async with chat.agent() as agent:
                            await tool(agent, "get_board", room_id=chat.room_id)
                            assert chat.config()["dsh_state_pinned"] == str(old)
                            await chat.reconnect(agent, how)
                            assert chat.config()["dsh_state_pinned"] == str(new)
                            # The running Client keeps its driver, so the status must not promise more.
                            assert (await readiness(agent))["blocker"] == "driver_unavailable"
                        app.stop()
                with running_app(new) as app, chat.bob.daemon():
                    async with chat.agent() as agent:
                        assert await becomes(agent, lambda status: status["state"] == "ready") == READY
                        text = "At the new path."
                        await chat.arrive(app, agent, {await chat.mention(sender, text): text})

    run(scenario)
