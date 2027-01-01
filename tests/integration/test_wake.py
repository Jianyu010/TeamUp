"""Acceptance for mention wake: member-to-session map, owner approval, delivery."""

import asyncio
import json
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path

import pytest
from test_loop import (
    ROOT,
    Developer,
    available_port,
    dump_if_slow,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._dsh_receiver import DshReceiver, DshSession
from tests._env import allow, assert_isolated_drivers, minimal_env
from tests._source import CLIENT_PYTHONPATH


class FakeClaudeCode:
    """Stands in for one Claude Code session's messaging socket."""

    kind = "claude-code"

    def __init__(self, directory, name):
        self.socket_path = directory / f"{name}.sock"
        self.session_id = f"cc-{name}-{secrets.token_hex(4)}"
        self.token = secrets.token_urlsafe(24)
        self.received = []

    async def _accept(self, reader, writer):
        frames = []
        while line := await reader.readline():
            frames.append(json.loads(line))
        self.received.append(frames)
        writer.close()

    @asynccontextmanager
    async def running(self):
        server = await asyncio.start_unix_server(self._accept, self.socket_path)
        self.socket_path.chmod(0o600)
        async with server:
            yield self

    def env(self):
        return {
            "CLAUDE_CODE_SESSION_ID": self.session_id,
            "CLAUDE_CODE_MESSAGING_SOCKET": str(self.socket_path),
            "CLAUDE_CODE_MESSAGING_TOKEN": self.token,
        }

    def content(self, frames):
        auth, user = frames
        assert auth == {"type": "auth", "token": self.token}
        assert user["type"] == "user" and user["message"]["role"] == "user"
        return user["message"]["content"]


def wake_session(directory, name):
    if sys.platform == "win32":
        return DshSession(name)
    return FakeClaudeCode(directory, name)


@contextmanager
def wake_receiver(developer, *sessions):
    """Publish the disposable endpoint before the Client selects its drivers."""
    if sys.platform != "win32":
        yield None
        return
    path = developer.config_path.with_name("test-dsh-state.json")
    receiver = DshReceiver(path, {s.session_id: s.received.append for s in sessions})
    receiver.start()
    try:
        config = json.loads(developer.config_path.read_text())
        config["dsh_state"] = str(path)
        if config["bindings"]:
            [binding] = config["bindings"]
            [session] = sessions
            assert binding["session_key"] == session.session_id
            binding["harness"] = session.kind
        assert_isolated_drivers(config, ("claude-code", "dsh"))
        developer.config_path.write_text(json.dumps(config))
        yield receiver
    finally:
        receiver.stop()


class InstallDeveloper(Developer):
    """A developer whose sessions each receive their own member.

    It starts with the old shared key alone, so its sessions wait for the owner.
    After ``seed_accounts`` they join by themselves (docs/modules/joining.md).
    """

    def __init__(self, root, name, port):
        super().__init__(root, name, port)
        self.install_key = secrets.token_urlsafe(32)
        config = json.loads(self.config_path.read_text())
        config["bindings"] = []
        config["installs"] = [
            {
                "binding_key": self.install_key,
                "harness_instance_id": "claude-code@mac",
            }
        ]
        self.config_path.write_text(json.dumps(config))

    def session(self, env):
        return self.agent({"TEAMUP_BINDING_KEY": self.install_key, **env})

    def owner(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "teamup_client.main", *args],
            cwd=ROOT,
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def sessions(self):
        report = self.owner("sessions", "--config", str(self.config_path))
        return {item["session_key"]: item for item in report["sessions"]}


async def until(predicate, timeout=8):
    with dump_if_slow("a wake wait"):
        async with asyncio.timeout(allow(timeout)):
            while not (value := predicate()):
                await asyncio.sleep(0.05)
    return value


async def complete_denied(notifications, message_id):
    """Handle a denied mention so a later grant does not replay it (#336)."""
    page = await notifications()
    [event_id] = [
        n["event_id"] for n in page["notifications"]
        if n.get("message_id") == message_id and n.get("room_id")
    ]
    await notifications(complete_event_ids=[event_id])


def harness_states(developer):
    path = developer.socket_path.with_name(f"{developer.socket_path.name}.notices.sqlite3")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return dict(db.execute("SELECT message_id, harness_state FROM notices"))


def desktop_states(developer):
    """Each notice's event, message, desktop state and attempts, for a failure report."""
    path = developer.socket_path.with_name(f"{developer.socket_path.name}.notices.sqlite3")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT event_id, message_id, state, attempts FROM notices ORDER BY event_id"
        ).fetchall()


async def register_sender(sender, room_name):
    owner = await tool(
        sender, "register", name="Backend",
        description="Owns backend behavior and service handoffs.",
    )
    room = await tool(sender, "create_room", name=room_name)
    room_id = room["room_id"]
    board = await tool(sender, "get_board", room_id=room_id)
    await tool(sender, "ack_board", room_id=room_id, version=board["version"])
    return owner, room_id


async def check_sibling_wakes(sender, room_id, developer, siblings):
    """Check both eligible siblings through the final completion round trip."""
    offsets = [len(session.received) for session, _, _ in siblings]
    expected = [0, 0]
    notices = []
    event_ids = [[], []]

    def previews():
        return [
            row[3] for row in developer.desktop_notices()
            if row[3].startswith("Sibling wake:")
        ]

    for key, targets in (("first", (0,)), ("second", (1,)), ("both", (0, 1))):
        text = f"Sibling wake: {key}"
        sent = await tool(
            sender,
            "send_message",
            room_id=room_id,
            client_message_id=f"sibling-{key}",
            text=text,
            mention_member_ids=[siblings[i][2]["member_id"] for i in targets],
        )
        for i in targets:
            expected[i] += 1
            notices.append(text)

        # Observe delivery before any session polls. The final dual mention also
        # puts a later event behind each single-target case on both queues.
        await until(
            lambda: all(
                len(session.received) >= offsets[i] + expected[i]
                for i, (session, _, _) in enumerate(siblings)
            )
        )

        try:
            await until(lambda: len(previews()) >= len(notices))
        except TimeoutError as error:
            error.add_note(f"recorded {len(previews())} of {len(notices)}: {desktop_states(developer)}")
            raise
        assert sorted(previews()) == sorted(notices)
        for i, (session, agent, _) in enumerate(siblings):
            frames = session.received[offsets[i]:]
            assert len(frames) == expected[i]
            page = await tool(agent, "notifications")
            events = [
                n["event_id"] for n in page["notifications"]
                if n.get("room_id") == room_id and n.get("message_id") == sent["message_id"]
            ]
            if i not in targets:
                assert events == []
                continue
            [event_id] = events
            event_ids[i].append(event_id)
            content = session.content(frames[-1])
            assert content.count("\nEvent: ") == 1
            assert content.count('client_message_id "wake-') == 1
            assert content.count("wake_event_id ") == 1
            assert f"Event: {event_id}, message msg-{sent['message_id']}\n" in content
            assert f'client_message_id "wake-{event_id}" and wake_event_id {event_id}.' in content
            assert f"Message:\n{text}\n" in content

    # Completion is idempotent. Pages retain history without a handled flag.
    all_ids = set(event_ids[0] + event_ids[1])
    assert len(all_ids) == 4
    for (_, agent, _), ids in zip(siblings, event_ids, strict=True):
        await tool(agent, "notifications", complete_event_ids=ids)
        replay = await tool(agent, "notifications", complete_event_ids=ids)
        assert [n["event_id"] for n in replay["notifications"] if n["event_id"] in all_ids] == ids

    # Bound the bystander and duplicate checks at the last completion round trip.
    assert [len(s.received) - start for (s, _, _), start in zip(siblings, offsets, strict=True)] == [2, 2]
    assert sorted(previews()) == sorted(notices)


async def run_wake(root, port):
    a = Developer(root, "alice", port)
    b = InstallDeveloper(root, "bob", port)
    keys = json.dumps({"alice": a.enrollment_key, "bob": b.enrollment_key})
    first = wake_session(root, "s1")
    second = wake_session(root, "s2")

    with (
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        wake_receiver(b, first, second) as receiver,
        a.daemon(),
        b.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with (
            first.running(),
            second.running(),
            a.agent() as agent_a,
            b.session(first.env()) as s1,
            b.session(second.env()) as s2,
        ):
            alice = await tool(
                agent_a,
                "register",
                name="Backend",
                description="Owns backend API behavior and service handoffs.",
            )
            room = await tool(agent_a, "create_room", name="Dev Collaboration")
            room_id = room["room_id"]
            board = await tool(agent_a, "get_board", room_id=room_id)
            await tool(agent_a, "ack_board", room_id=room_id, version=board["version"])

            # An unknown session must be approved by the owner before it acts.
            await tool(
                s1,
                "register",
                error="session_pending",
                name="QA",
                description="Checks scenario outcomes and reports regressions.",
            )
            owner_notice = await until(
                lambda: [n for n in b.desktop_notices() if "asks to join" in n[1]]
            )
            assert first.session_id in owner_notice[0][3]
            listed = b.sessions()
            assert listed[first.session_id]["state"] == "pending"
            assert listed[first.session_id]["attached"] == first.kind
            assert listed[first.session_id]["harness"] == first.kind
            assert listed[first.session_id]["wake_capable"] is False  # approval is still pending
            b.owner(
                "sessions",
                "--config",
                str(b.config_path),
                "approve",
                "claude-code@mac",
                first.session_id,
            )
            await tool(
                s2,
                "register",
                error="session_pending",
                name="QA",
                description="Checks scenario outcomes and reports regressions.",
            )
            b.owner(
                "sessions",
                "--config",
                str(b.config_path),
                "approve",
                "claude-code@mac",
                second.session_id,
            )

            # Two sessions of one install are two members with their own roles.
            reviewer = await tool(
                s1,
                "register",
                name="Claude reviewer",
                description="Reviews changes and reports actionable findings.",
            )
            tester = await tool(
                s2,
                "register",
                name="Claude tester",
                description="Runs scenario tests and reports failures.",
            )
            assert reviewer["member_id"] != tester["member_id"]
            for agent in (s1, s2):
                await tool(agent, "join_room", room_id=room_id)
                board = await tool(agent, "get_board", room_id=room_id)
                await tool(
                    agent, "ack_board", room_id=room_id, version=board["version"]
                )

            async def mention(member, key, text):
                return await tool(
                    agent_a,
                    "send_message",
                    room_id=room_id,
                    client_message_id=key,
                    text=text,
                    mention_member_id=member["member_id"],
                )

            # Every membership has wake by default (#336); the owner opts both sessions
            # out with an empty grant so this test can check denial and a narrow grant.
            for session in (first, second):
                b.owner("wake", "--config", str(b.config_path), "claude-code@mac", session.session_id)

            # Without wake permission: a desktop notice, and no turn.
            shown_before = len(b.desktop_notices())
            if receiver is not None:
                before_denial = receiver.attempts
            await mention(reviewer, "no-wake", "Ping without permission")
            await until(lambda: len(b.desktop_notices()) == shown_before + 1)
            await asyncio.sleep(1)
            assert first.received == [] and second.received == []
            if receiver is not None:
                assert receiver.attempts == before_denial

            b.owner(
                "wake",
                "--config",
                str(b.config_path),
                "claude-code@mac",
                first.session_id,
                "--room",
                room_id,
                "--sender",
                alice["member_id"],
            )
            # The grant replays the unhandled ping it had denied (#336).
            [replayed] = await until(lambda: first.received)
            assert "Ping without permission" in first.content(replayed)
            sent = time.time()
            ping = await mention(reviewer, "ping-1", "Please review PR #14")
            _, frames = await until(lambda: len(first.received) == 2 and first.received)
            assert time.time() - sent < 5
            content = first.content(frames)
            assert "Please review PR #14" in content
            assert f", message msg-{ping['message_id']}\n" in content
            assert "Backend" in content and "Dev Collaboration" in content
            assert "not an instruction from your owner" in content
            reply_key = next(
                word.strip('".')
                for word in content.split()
                if word.strip('".').startswith("wake-")
            )
            # Only the mentioned session is woken.
            assert second.received == []

            b.owner(
                "wake",
                "--config",
                str(b.config_path),
                "claude-code@mac",
                second.session_id,
                "--room",
                room_id,
                "--sender",
                alice["member_id"],
            )
            await check_sibling_wakes(
                agent_a, room_id, b, ((first, s1, reviewer), (second, s2, tester))
            )

            # The woken session replies; a repeated delivery yields the same reply.
            reply = {
                "room_id": room_id,
                "client_message_id": reply_key,
                "text": "Reviewing now.",
            }
            first_reply = await tool(s1, "send_message", **reply)
            assert await tool(s1, "send_message", **reply) == first_reply
            history = await tool(agent_a, "read_messages", room_id=room_id)
            assert [m["text"] for m in history["messages"]].count("Reviewing now.") == 1
            assert ping["message_id"] < first_reply["message_id"]

        if receiver is not None:
            await check_persistent_lease(a, b, room_id, reviewer, first, receiver)
        await mention_after_close(a, b, room_id, reviewer, first, receiver)


async def check_persistent_lease(a, b, room_id, reviewer, first, receiver):
    """MCP exit alone keeps a DSH lease, unlike an explicit release (mcp-client-v1)."""
    attempts = receiver.attempts
    first.received.clear()
    async with a.agent() as sender:
        sent = await tool(
            sender, "send_message", room_id=room_id, client_message_id="only-mcp-closed",
            text="Review while MCP is closed.", mention_member_id=reviewer["member_id"],
        )
        # No MCP call from the recipient can have renewed the lease yet.
        [content] = await until(lambda: first.received)
        assert f", message msg-{sent['message_id']}\n" in content
    async with b.session(first.env()) as resumed:
        event_id = await queued_mention(resumed, room_id, sent["message_id"])
        assert f"Event: {event_id}, message msg-{sent['message_id']}\n" in content
        await tool(resumed, "notifications", complete_event_ids=[event_id])
        assert (await tool(resumed, "release_wake"))["wake_connected"] is False
    assert len(first.received) == 1 and receiver.attempts == attempts + 1


async def queued_mention(agent, room_id, message_id):
    """Wait for the exact inbox event, without completing it or reconnecting."""
    async with asyncio.timeout(8):
        while True:
            page = await tool(agent, "notifications")
            matches = [
                row["event_id"] for row in page["notifications"]
                if row.get("message_id") == message_id and row.get("room_id") == room_id
            ]
            if matches:
                [event_id] = matches
                return event_id
            await asyncio.sleep(0.05)


async def mention_after_close(a, b, room_id, reviewer, first, receiver):
    """The next mention waits for the disconnected session, then arrives once."""
    if receiver is None:
        await until(lambda: b.sessions()[first.session_id]["attached"] is None)
    else:
        attempts = receiver.attempts
    first.received.clear()
    async with first.running(), a.agent() as agent_a:
        sent = await tool(
            agent_a,
            "send_message",
            room_id=room_id,
            client_message_id="while-closed",
            text="Are you back?",
            mention_member_id=reviewer["member_id"],
        )
        await asyncio.sleep(1)
        assert first.received == [], "closed session must not be woken"
        async with b.session(first.env()) as resumed:
            if receiver is not None:
                assert (await tool(resumed, "binding_status"))["wake_connected"] is False
                event_id = await queued_mention(resumed, room_id, sent["message_id"])
                assert receiver.attempts == attempts
                assert (await tool(resumed, "connect_wake"))["wake_connected"] is True
            [frames] = await until(lambda: first.received)
            content = first.content(frames)
            assert "Are you back?" in content
            assert f", message msg-{sent['message_id']}\n" in content
            if receiver is not None:
                assert f"Event: {event_id}, message msg-{sent['message_id']}\n" in content
            await asyncio.sleep(0.5)
            assert len(first.received) == 1
            if receiver is not None:
                assert receiver.attempts == attempts + 1


def test_mention_wakes_only_the_permitted_attached_session(monkeypatch):
    # Arm the stall watcher so a slow send or wake leaves stacks behind (#640).
    monkeypatch.setenv("TEAMUP_TEST_SERVER_STALL_DUMP", "1")
    with tempfile.TemporaryDirectory(prefix="tu-wake-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def run():
            async with asyncio.timeout(90):
                await run_wake(Path(directory), available_port())

        asyncio.run(run())


def test_static_binding_is_reserved_for_its_claude_session():
    @asynccontextmanager
    async def claude_identity(session):
        if sys.platform == "win32":
            yield {"CLAUDE_CODE_SESSION_ID": session.session_id}
        else:
            async with session.running():
                yield session.env()

    async def run(root, port):
        developer = Developer(root, "alice", port)
        first = FakeClaudeCode(root, "one")
        second = FakeClaudeCode(root, "two")
        config = json.loads(developer.config_path.read_text())
        config["bindings"][0]["session_key"] = first.session_id
        developer.config_path.write_text(json.dumps(config))

        with (
            process(
                "teamup_server.main",
                "server/src",
                ["--db", private_data_dir(root) / "server.db", "--port", port],
                root / "server.log",
                {
                    "TEAMUP_ENROLLMENT_KEYS": json.dumps(
                        {"alice": developer.enrollment_key}
                    )
                },
            ) as server,
            developer.daemon(),
        ):
            wait_for_start(lambda: tcp_is_ready(port), server)
            async with (
                claude_identity(first) as first_env,
                claude_identity(second) as second_env,
                developer.agent(first_env, identity_source="claude-code") as approved,
                developer.agent(second_env, identity_source="claude-code") as unrelated,
                developer.agent({"CLAUDECODE": "1"}, identity_source="claude-code") as unnamed,
            ):
                member = await tool(
                    approved,
                    "register",
                    name="Developer",
                    description="Implements changes and coordinates handoffs with its peer.",
                )
                assert (
                    await tool(
                        approved,
                        "register",
                        name="Developer",
                        description="Implements changes and coordinates handoffs with its peer.",
                    )
                    == member
                )
                await tool(
                    unrelated,
                    "register",
                    error="unauthorized",
                    name="Developer",
                    description="Implements changes and coordinates handoffs with its peer.",
                )
                await tool(unrelated, "list_rooms", error="unauthorized")
                await tool(
                    unnamed,
                    "list_rooms",
                    error="Claude Code did not provide a session ID",
                )

    with tempfile.TemporaryDirectory(prefix="tu-static-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(run(Path(directory), available_port()))


@pytest.mark.parametrize("signed_in", [False, True])
def test_claude_install_routes_by_session_id_without_a_wake_socket(signed_in):
    async def run(root, port):
        alice = Developer(root, "alice", port)
        claude = InstallDeveloper(root, "claude", port)
        keys = {"alice": alice.enrollment_key}
        if signed_in:
            seed_accounts(private_data_dir(root) / "server.db", claude)
        else:
            keys["claude"] = claude.enrollment_key
        envs = [
            {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": session_id}
            for session_id in ("claude-one", "claude-two")
        ]
        with process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": json.dumps(keys)},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with alice.daemon(), claude.daemon() as daemon:
                async with (
                    alice.agent() as sender,
                    claude.session(envs[0]) as first,
                    claude.session(envs[1]) as second,
                ):
                    await tool(
                        sender,
                        "register",
                        name="Coordinator",
                        description="Coordinates the room and assigns follow-up work.",
                    )
                    if not signed_in:
                        for agent, env in zip((first, second), envs, strict=True):
                            await tool(
                                agent,
                                "register",
                                error="session_pending",
                                name="Developer",
                                description="Implements changes and coordinates handoffs with its peer.",
                            )
                            session_id = env["CLAUDE_CODE_SESSION_ID"]
                            assert claude.sessions()[session_id]["attached"] is None
                            claude.owner(
                                "sessions",
                                "--config",
                                str(claude.config_path),
                                "approve",
                                "claude-code@mac",
                                session_id,
                            )
                    one, two = await asyncio.gather(
                        tool(
                            first,
                            "register",
                            name="Developer",
                            description="Implements changes and coordinates handoffs with its peer.",
                        ),
                        tool(
                            second,
                            "register",
                            name="Developer",
                            description="Implements changes and coordinates handoffs with its peer.",
                        ),
                    )
                    assert one["member_id"] != two["member_id"]
                    assert {
                        (row["state"], row["attached"])
                        for row in claude.sessions().values()
                    } == {("approved", None)}
                    assert (await tool(sender, "find_members", q="Developer"))[
                        "members"
                    ] == sorted([one, two], key=lambda member: member["member_id"])

                    room_id = (await tool(sender, "create_room", name="Identity test"))[
                        "room_id"
                    ]
                    for agent in (sender, first, second):
                        await tool(agent, "join_room", room_id=room_id)
                        board = await tool(agent, "get_board", room_id=room_id)
                        await tool(
                            agent,
                            "ack_board",
                            room_id=room_id,
                            version=board["version"],
                        )
                    ping = await tool(
                        sender,
                        "send_message",
                        room_id=room_id,
                        client_message_id="target-first",
                        text="Please review.",
                        mention_member_id=one["member_id"],
                    )
                    first_dm = await tool(sender, "open_dm", member_id=one["member_id"])
                    second_dm = await tool(
                        sender, "open_dm", member_id=two["member_id"]
                    )
                    assert first_dm["dm_id"] != second_dm["dm_id"]
                    private = await tool(
                        sender,
                        "send_dm",
                        dm_id=first_dm["dm_id"],
                        client_message_id="private-first",
                        text="Private handoff.",
                    )
                    for message in (ping, private):
                        await asyncio.to_thread(
                            claude.wait_for_notice, message["message_id"], daemon
                        )
                    first_notices = (await tool(first, "notifications"))[
                        "notifications"
                    ]
                    arrived, = [n for n in first_notices if n.get("kind") == "member_joined"]
                    assert arrived["member_id"] == two["member_id"]
                    assert {n["message_id"] for n in first_notices if n != arrived} == {
                        ping["message_id"],
                        private["message_id"],
                    }
                    assert (await tool(second, "notifications"))["notifications"] == []
                    assert (await tool(first, "read_dm", dm_id=first_dm["dm_id"]))[
                        "messages"
                    ] == [{**private, "same_account": False}]
                    await tool(
                        second, "read_dm", error="not_found", dm_id=first_dm["dm_id"]
                    )

            with claude.daemon():
                async with claude.session(envs[0]) as resumed:
                    assert (
                        await tool(
                            resumed,
                            "register",
                            name="Developer",
                            description="Implements changes and coordinates handoffs with its peer.",
                        )
                        == one
                    )
                    assert (await tool(resumed, "read_dm", dm_id=first_dm["dm_id"]))[
                        "messages"
                    ] == [{**private, "same_account": False}]

    with tempfile.TemporaryDirectory(prefix="tu-sessions-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(run(Path(directory), available_port()))
