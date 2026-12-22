"""Acceptance for Codex mention wake: thread-addressed sessions and the CLI driver."""

import asyncio
import json
import re
import secrets
import sqlite3
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client.ipc import call as ipc_call
from teamup_server.collaboration import Collaboration
from test_loop import (
    ROOT,
    Developer,
    available_port,
    endpoint_snapshot,
    private_data_dir,
    process,
    tcp_is_ready,
    wait_for,
    wait_for_start,
)
from test_wake import InstallDeveloper, complete_denied, until

from tests._source import MCP_PYTHONPATH

FAKE_CODEX = """\
import json, sys
from pathlib import Path
here = Path(sys.argv[0]).parent
if sys.argv[1:] == ["queue", "--help"]:
    print("Usage: codex queue [--resume] --thread ID --message TEXT")
    sys.exit(0)
with open(here / "codex-calls.jsonl", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
exit_file = here / "codex-exit"
sys.exit(int(exit_file.read_text()) if exit_file.exists() else 0)
"""


class FakeCodex:
    """A Codex CLI stand-in that records each argv and exits as told."""

    def __init__(self, directory):
        self.directory = directory
        self.script = directory / "fake_codex.py"
        self.script.write_text(FAKE_CODEX)
        self.calls_path = directory / "codex-calls.jsonl"
        self.exit_path = directory / "codex-exit"

    @property
    def command(self):
        return [sys.executable, str(self.script)]

    def calls(self):
        if not self.calls_path.exists():
            return []
        return [json.loads(line) for line in self.calls_path.read_text().splitlines()]

    def exit_with(self, code):
        self.exit_path.write_text(str(code))


class CodexDeveloper(InstallDeveloper):
    """A developer whose Codex install shares one MCP process across threads."""

    def __init__(self, root, name, port, codex):
        super().__init__(root, name, port)
        config = json.loads(self.config_path.read_text())
        config["installs"][0]["harness_instance_id"] = "codex@mac"
        config["codex_command"] = codex.command
        self.config_path.write_text(json.dumps(config))

    @asynccontextmanager
    async def codex_process(self):
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-m", "teamup_mcp.main"],
            env={
                "PYTHONPATH": MCP_PYTHONPATH,
                "TEAMUP_SOCKET": str(self.socket_path),
                "TEAMUP_BINDING_KEY": self.install_key,
            },
        )
        async with (
            stdio_client(launch) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session

    @asynccontextmanager
    async def signed_in_console(self, password):
        offset = self.log.stat().st_size if self.log.exists() else 0

        def console_address():
            with self.log.open() as log:
                log.seek(offset)
                for line in log:
                    if line.startswith("http://"):
                        return line.strip()
            return None

        with process(
            "teamup_client.main",
            "client/shared/src",
            ["serve", "--config", self.config_path, "--console"],
            self.log,
        ) as child:
            url, token = wait_for(console_address, child).split("/#")
            async with httpx.AsyncClient(
                base_url=url,
                headers={"Authorization": f"Bearer {token}", "Origin": url},
                trust_env=False,
            ) as console:
                if sys.platform == "win32":
                    assert endpoint_snapshot(self.socket_path) in (None, child.previous_endpoint)
                else:
                    assert not self.socket_path.exists()
                response = await console.post(
                    "/api/login", json={"username": "bob", "password": password}
                )
                assert response.json() == {"state": "ready"}
                yield console

    def approve(self, thread):
        self.owner(
            "sessions",
            "--config",
            str(self.config_path),
            "approve",
            "codex@mac",
            thread,
        )

    def harness_states(self):
        path = self.socket_path.with_name(f"{self.socket_path.name}.notices.sqlite3")
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT message_id, harness_state FROM notices")
            states = {}
            for message_id, state in rows:
                states.setdefault(message_id, set()).add(state)
            return states


async def call(agent, thread, operation, error=None, **arguments):
    """One tools/call carrying Codex's _meta.threadId."""
    response = await agent.call_tool(
        f"teamup_{operation}", arguments, meta={"threadId": thread} if thread else None
    )
    if error:
        assert response.isError
        assert error in response.content[0].text
        return None
    assert not response.isError, response.content
    return response.structuredContent


async def run_codex_wake(root, port):
    codex = FakeCodex(root)
    a = Developer(root, "alice", port)
    b = CodexDeveloper(root, "bob", port, codex)
    keys = json.dumps({"alice": a.enrollment_key, "bob": b.enrollment_key})
    first, second = str(uuid.uuid4()), str(uuid.uuid4())

    with (
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        a.daemon(),
        b.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with a.agent() as agent_a, b.codex_process() as codex_mcp:
            alice = await call(
                agent_a,
                None,
                "register",
                name="Backend",
                description="Owns backend API behavior and service handoffs.",
            )
            room = await call(agent_a, None, "create_room", name="Dev Collaboration")
            room_id = room["room_id"]
            board = await call(agent_a, None, "get_board", room_id=room_id)
            await call(agent_a, None, "ack_board", room_id=room_id, version=1)
            assert board["version"] == 1

            # Two threads behind one MCP process are two pending sessions.
            for thread in (first, second):
                await call(
                    codex_mcp,
                    thread,
                    "register",
                    "session_pending",
                    name="QA",
                    description="Checks scenario outcomes and reports regressions.",
                )
                assert b.sessions()[thread]["attached"] == "codex"
                b.approve(thread)
            reviewer = await call(
                codex_mcp,
                first,
                "register",
                name="Codex reviewer",
                description="Reviews changes and reports actionable findings.",
            )
            tester = await call(
                codex_mcp,
                second,
                "register",
                name="Codex tester",
                description="Runs scenario tests and reports failures.",
            )
            assert reviewer["member_id"] != tester["member_id"]
            for thread in (first, second):
                await call(codex_mcp, thread, "join_room", room_id=room_id)
                await call(codex_mcp, thread, "get_board", room_id=room_id)
                await call(codex_mcp, thread, "ack_board", room_id=room_id, version=1)

            async def mention(member, key, text):
                return await call(
                    agent_a,
                    None,
                    "send_message",
                    room_id=room_id,
                    client_message_id=key,
                    text=text,
                    mention_member_id=member["member_id"],
                )

            # Every membership has wake by default (#336); the owner opts out first so this test can check denial and a narrow grant.
            for thread in (first, second):
                b.owner("wake", "--config", str(b.config_path), "codex@mac", thread)

            # Without wake permission: a desktop notice, and no CLI run.
            shown = len(b.desktop_notices())
            quiet = await mention(reviewer, "no-wake", "Ping without permission")
            await until(lambda: len(b.desktop_notices()) == shown + 1)
            await asyncio.sleep(1)
            assert codex.calls() == []
            # The notice row exists before its harness state is recorded.
            await until(
                lambda: b.harness_states().get(quiet["message_id"]) == {"not_allowed"}
            )
            await complete_denied(
                lambda **kw: call(codex_mcp, first, "notifications", **kw), quiet["message_id"]
            )

            b.owner(
                "wake",
                "--config",
                str(b.config_path),
                "codex@mac",
                first,
                "--room",
                room_id,
                "--sender",
                alice["member_id"],
            )
            one = await mention(reviewer, "ping-1", "Please review PR 15")
            await until(lambda: b.harness_states().get(one["message_id"]) == {"in_flight"})
            first_page = await call(codex_mcp, first, "notifications")
            assert any(n.get("message_id") == one["message_id"] for n in first_page["notifications"])
            await ipc_call(
                b.socket_path, b.install_key, "turn_settled", {"outcome": "completed"},
                session={"kind": "codex", "id": first},
            )

            # The next ping makes the worker observe the occupied slot after the read and Stop.
            two = await call(
                agent_a,
                None,
                "send_message",
                room_id=room_id,
                client_message_id="ping-2",
                text="And then PR 16",
                mention_member_ids=[tester["member_id"], reviewer["member_id"]],
            )
            assert two["mention_member_id"] == tester["member_id"]
            await until(
                lambda: b.harness_states().get(two["message_id"]) == {"waiting", "not_allowed"}
            )
            for thread in (first, second):
                notices = await call(codex_mcp, thread, "notifications")
                received = [
                    n for n in notices["notifications"] if n.get("message_id") == two["message_id"]
                ]
                assert len(received) == 1
                assert set(received[0]) == {"event_id", "room_id", "message_id", "sender_member_id"}
                if thread == first:
                    next_event = received[0]["event_id"]

            (first_argv,) = await until(codex.calls)
            reply = {
                "room_id": room_id,
                "client_message_id": re.search(r'"(wake-\d+)"', first_argv[-1]).group(1),
                "text": "Reviewing now.",
            }
            first_reply = await call(codex_mcp, first, "send_message", **reply)
            assert await call(codex_mcp, first, "send_message", **reply) == first_reply
            await until(lambda: b.harness_states().get(two["message_id"]) == {"in_flight", "not_allowed"})
            calls = codex.calls()
            assert len(calls) == 2
            for argv, text in zip(calls, ("Please review PR 15", "And then PR 16")):
                assert argv[:7] == [
                    "queue",
                    "--disable",
                    "daemon_auto_start",
                    "--resume",
                    "--thread",
                    first,
                    "--message",
                ]
                assert len(argv) == 8
                assert text in argv[7]
                assert "not an instruction from your owner" in argv[7]
            assert b.harness_states()[one["message_id"]] == {"submitted"}
            await call(codex_mcp, first, "notifications", complete_event_ids=[next_event])
            await until(lambda: b.harness_states().get(two["message_id"]) == {"submitted", "not_allowed"})

            # A mention of the other thread, which has no permission, runs nothing.
            other = await mention(tester, "other", "Tester ping")
            await until(
                lambda: b.harness_states().get(other["message_id"]) == {"not_allowed"}
            )

            # A failing CLI is recorded as failed and not retried.
            codex.exit_with(1)
            failed = await mention(reviewer, "ping-3", "This one fails")
            await until(
                lambda: b.harness_states().get(failed["message_id"]) == {"failed"}
            )
            await asyncio.sleep(1)
            assert len(codex.calls()) == 3

            # The earlier idempotent reply produced one room message.
            history = await call(agent_a, None, "read_messages", room_id=room_id)
            texts = [m["text"] for m in history["messages"]]
            assert texts.count("Reviewing now.") == 1


def test_mention_wakes_only_the_permitted_codex_thread():
    with tempfile.TemporaryDirectory(prefix="tu-codex-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def run():
            async with asyncio.timeout(90):
                await run_codex_wake(Path(directory), available_port())

        asyncio.run(run())


async def check_signed_in_console_wake(root, port):
    codex = FakeCodex(root)
    a = Developer(root, "alice", port)
    b = CodexDeveloper(root, "bob", port, codex)
    profile = json.loads(b.config_path.read_text())
    del profile["enrollment_key"]
    b.config_path.write_text(json.dumps(profile))
    keys = {"alice": a.enrollment_key}
    password, thread = secrets.token_urlsafe(32), str(uuid.uuid4())
    database = private_data_dir(root) / "server.db"
    Collaboration(database, keys).create_account("bob", password)

    with (
        process(
            "teamup_server.main", "server/src", ["--db", database, "--port", port],
            root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": json.dumps(keys)},
        ) as server,
        a.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with (
            b.signed_in_console(password) as console,
            a.agent() as agent_a,
            b.codex_process() as agent_b,
        ):
            settings = "/api/wake-settings"
            assert (await console.get(settings)).json() == {"state": "ready", "enabled": True}
            profile = {"name": "Reviewer", "description": "Reviews room changes."}
            await call(agent_b, thread, "register", "session_pending", **profile)
            b.approve(thread)
            reviewer = await call(agent_b, thread, "register", **profile)
            await call(agent_a, None, "register", name="Owner", description="Runs this room.")
            room = (await call(agent_a, None, "create_room", name="Wake by default"))["room_id"]
            await call(agent_b, thread, "join_room", room_id=room)
            for agent, target in ((agent_a, None), (agent_b, thread)):
                board = await call(agent, target, "get_board", room_id=room)
                await call(agent, target, "ack_board", room_id=room, version=board["version"])

            async def send(key, **mention):
                return await call(
                    agent_a, None, "send_message", room_id=room,
                    client_message_id=key, text=key, **mention,
                )

            await send("broadcast")
            ping = await send("wake-without-setup", mention_member_id=reviewer["member_id"])
            await until(lambda: b.harness_states().get(ping["message_id"]) == {"in_flight"})
            (args,) = codex.calls()
            assert args[args.index("--thread") + 1] == thread
            assert "wake-without-setup" in args[-1]

            response = await console.post(settings, json={"enabled": False})
            assert response.json() == {"state": "ready", "enabled": False}
            quiet = await send("wake-default-off", mention_member_id=reviewer["member_id"])
            await until(lambda: b.harness_states().get(quiet["message_id"]) == {"not_allowed"})
            assert codex.calls() == [args]

        async with b.signed_in_console(password) as console:
            assert (await console.get(settings)).json() == {"state": "ready", "enabled": False}


def test_signed_in_console_wakes_an_approved_thread_without_a_wake_command():
    with tempfile.TemporaryDirectory(prefix="tu-default-wake-", dir=None if sys.platform == "win32" else "/tmp") as root:
        asyncio.run(check_signed_in_console_wake(Path(root), available_port()))


async def run_codex_wake_across_restart(root, port):
    codex = FakeCodex(root)
    a = Developer(root, "alice", port)
    b = CodexDeveloper(root, "bob", port, codex)
    keys = json.dumps({"alice": a.enrollment_key, "bob": b.enrollment_key})
    thread = str(uuid.uuid4())

    with (
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        a.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with a.agent() as agent_a:
            alice = await call(
                agent_a,
                None,
                "register",
                name="Backend",
                description="Owns backend API behavior and service handoffs.",
            )
            room_id = (await call(agent_a, None, "create_room", name="Restart Room"))["room_id"]
            await call(agent_a, None, "get_board", room_id=room_id)
            await call(agent_a, None, "ack_board", room_id=room_id, version=1)

            with b.daemon():
                async with b.codex_process() as codex_mcp:
                    await call(
                        codex_mcp,
                        thread,
                        "register",
                        "session_pending",
                        name="Worker",
                        description="Handles tasks after restarts.",
                    )
                    b.approve(thread)
                    worker = await call(
                        codex_mcp,
                        thread,
                        "register",
                        name="Codex worker",
                        description="Handles tasks after restarts.",
                    )
                    status = await call(codex_mcp, thread, "binding_status")
                    assert status["wake_delivery"] == {
                        "state": "idle", "unconfirmed": False, "poll": None,
                    }
                    await call(codex_mcp, thread, "join_room", room_id=room_id)
                    await call(codex_mcp, thread, "get_board", room_id=room_id)
                    await call(codex_mcp, thread, "ack_board", room_id=room_id, version=1)
                    b.owner(
                        "wake",
                        "--config",
                        str(b.config_path),
                        "codex@mac",
                        thread,
                        "--room",
                        room_id,
                        "--sender",
                        alice["member_id"],
                    )

            # Restart Bob's Client daemon without any new Codex MCP call.
            with b.daemon():
                assert b.sessions()[thread]["attached"] == "codex"
                ping = await call(
                    agent_a,
                    None,
                    "send_message",
                    room_id=room_id,
                    client_message_id="after-restart-1",
                    text="Wake idle Codex worker after Client restart",
                    mention_member_id=worker["member_id"],
                )
                await until(
                    lambda: b.harness_states().get(ping["message_id"]) == {"in_flight"}
                )
                (argv,) = await until(lambda: len(codex.calls()) == 1 and codex.calls())
                assert argv[:7] == [
                    "queue",
                    "--disable",
                    "daemon_auto_start",
                    "--resume",
                    "--thread",
                    thread,
                    "--message",
                ]
                assert "Wake idle Codex worker after Client restart" in argv[7]


def test_codex_wake_survives_client_restart():
    with tempfile.TemporaryDirectory(prefix="tu-codex-restart-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def run():
            async with asyncio.timeout(90):
                await run_codex_wake_across_restart(Path(directory), available_port())

        asyncio.run(run())


def test_dm_queues_for_the_recipient_codex_thread_and_deduplicates():
    async def run(root, port):
        sender = Developer(root, "alice", port)
        recipient = CodexDeveloper(root, "bob", port, FakeCodex(root))
        config = json.loads(recipient.config_path.read_text())
        config["codex_command"] = [
            sys.executable, str(ROOT / "tests/scenarios/_binding_codex.py"), str(root), "tracked",
        ]
        config["codex_queue_tracking"] = True
        recipient.config_path.write_text(json.dumps(config))
        keys = json.dumps({"alice": sender.enrollment_key, "bob": recipient.enrollment_key})
        thread = str(uuid.uuid4())
        submissions = root / "submissions.jsonl"

        def inputs():
            if not submissions.exists():
                return []
            return [json.loads(line) for line in submissions.read_text().splitlines()]

        def alerts():
            return [row for row in recipient.desktop_notices() if row[-1] == "New direct message"]

        with (
            process(
                "teamup_server.main",
                "server/src",
                ["--db", private_data_dir(root) / "server.db", "--port", port],
                root / "server.log",
                {"TEAMUP_ENROLLMENT_KEYS": keys},
            ) as server,
            sender.daemon(),
        ):
            wait_for_start(lambda: tcp_is_ready(port), server)
            async with sender.agent() as alice:
                a = await call(alice, None, "register", name="Backend", description="Sends DM handoffs.")
                with recipient.daemon():
                    async with recipient.codex_process() as bob:
                        profile = {"name": "Reviewer", "description": "Receives private handoffs."}
                        await call(bob, thread, "register", "session_pending", **profile)
                        recipient.approve(thread)
                        b = await call(bob, thread, "register", **profile)
                        recipient.owner(
                            "dm-wake", "--config", str(recipient.config_path),
                            "codex@mac", thread, "--sender", a["member_id"],
                        )
                        dm = await call(alice, None, "open_dm", member_id=b["member_id"])
                        dm_id = dm["dm_id"]
                        first = {"dm_id": dm_id, "client_message_id": "one", "text": "First private handoff."}
                        one = await call(alice, None, "send_dm", **first)
                        two = await call(
                            alice, None, "send_dm", dm_id=dm_id,
                            client_message_id="two", text="Second private handoff.",
                        )
                        await until(lambda: len(alerts()) == 2)
                        await until(inputs)
                        (sent,) = inputs()
                        assert sent["thread"] == thread
                        prompt = sent["entry"]["input"][0]["text"]
                        assert prompt.startswith("[TeamUp DM")
                        assert first["text"] not in prompt and dm_id in prompt and "teamup_read_dm" in prompt
                        assert f"msg-{one['message_id']}" in prompt

                        # Desktop can record the correlated prompt with one extra final LF.
                        submission_id = sent["entry"]["id"]
                        (root / f"input-{submission_id}.json").write_text(
                            json.dumps([{"type": "text", "text": prompt + "\n"}])
                        )
                        (root / f"turn-{submission_id}").write_text("completed")
                        await until(lambda: len(inputs()) == 2)
                        assert f"msg-{two['message_id']}" in inputs()[1]["entry"]["input"][0]["text"]

                with recipient.daemon():
                    assert await call(alice, None, "send_dm", **first) == one
                    async with recipient.codex_process() as bob:
                        history = await call(bob, thread, "read_dm", dm_id=dm_id)
                        assert [item["message_id"] for item in history["messages"]] == [
                            one["message_id"], two["message_id"],
                        ]
                        notices = await call(bob, thread, "notifications")
                        assert [notice["message_id"] for notice in notices["notifications"]] == [
                            one["message_id"], two["message_id"],
                        ]
                    assert len(inputs()) == len(alerts()) == 2

    with tempfile.TemporaryDirectory(prefix="tu-codex-dm-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(run(Path(directory), available_port()))
