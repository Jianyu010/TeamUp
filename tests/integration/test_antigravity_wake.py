"""Antigravity Desktop delivery through the ordinary Client and Server."""

import asyncio
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_harnesses.antigravity import ANTIGRAVITY_TIMEOUT
from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import (
    InstallDeveloper,
    complete_denied,
    harness_states,
    register_sender,
    until,
)

DENIED = "TeamUp Antigravity denied test mention"

# The ``sitecustomize`` of the Client that waits for agentapi in offline-unknown: 5 seconds
# instead of the product's 15. The stand-in needs far less to start and to write its line.
SHORTER_WAIT = "from teamup_harnesses import antigravity\n\nantigravity.ANTIGRAVITY_TIMEOUT = 5\n"


async def run_antigravity_wake(root, port, conversation, command, message, *, sidecar_env=None):
    sender = Developer(root, "alice", port)
    recipient = Developer(root, "bob", port)
    config = json.loads(recipient.config_path.read_text())
    config["bindings"][0].update(
        harness_instance_id="antigravity-test", session_key=conversation, harness="antigravity",
    )
    config["antigravity_command"] = command
    recipient.config_path.write_text(json.dumps(config))
    keys = json.dumps({"alice": sender.enrollment_key, "bob": recipient.enrollment_key})
    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        sender.daemon(),
        process(
            "teamup_client.main", "client/shared/src",
            ["serve", "--config", recipient.config_path], recipient.log, sidecar_env,
        ) as client,
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        wait_for_start(lambda: client_is_ready(recipient.socket_path, client), client)
        async with (
            sender.agent() as alice,
            recipient.agent({"TEAMUP_ANTIGRAVITY_CONVERSATION": conversation}, identity_source=None) as bob,
        ):
            owner, room_id = await register_sender(alice, "Antigravity Wake verification")
            member = await tool(
                bob, "register", name="Desktop reviewer", description="Disposable wake fixture",
            )
            await tool(bob, "join_room", room_id=room_id)
            board = await tool(bob, "get_board", room_id=room_id)
            await tool(bob, "ack_board", room_id=room_id, version=board["version"])

            # Every membership has wake by default (#336); the owner opts out first so this test can check denial and a narrow grant.
            InstallDeveloper.owner(
                recipient, "wake", "--config", str(recipient.config_path),
                "antigravity-test", conversation,
            )
            denied = await tool(
                alice, "send_message", room_id=room_id, client_message_id="denied",
                text=DENIED, mention_member_id=member["member_id"],
            )
            await until(
                lambda: harness_states(recipient).get(denied["message_id"]) == "not_allowed"
            )
            await complete_denied(
                lambda **kw: tool(bob, "notifications", **kw), denied["message_id"]
            )
            InstallDeveloper.owner(
                recipient, "wake", "--config", str(recipient.config_path),
                "antigravity-test", conversation, "--room", room_id, "--sender", owner["member_id"],
            )
            allowed = await tool(
                alice, "send_message", room_id=room_id, client_message_id="allowed",
                text=message, mention_member_id=member["member_id"],
            )
            await until(
                lambda: harness_states(recipient).get(allowed["message_id"]) == "submitted",
                timeout=20,
            )
            return {"denied": "not_allowed", "allowed": "submitted"}


def test_antigravity_sidecar_only_targets_the_permitted_conversation():
    with tempfile.TemporaryDirectory(prefix="tu-agy-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        root = Path(directory)
        argv_log = root / "agentapi.jsonl"
        fake_agentapi = root / "agentapi.py"
        fake_agentapi.write_text(
            "import json, os, sys\n"
            "assert os.environ['ANTIGRAVITY_CSRF_TOKEN'] == 'fixture-token'\n"
            "with open(sys.argv[1], 'a') as file:\n"
            "    file.write(json.dumps(sys.argv[2:]) + '\\n')\n"
        )
        conversation = str(uuid4())
        message = "Review this disposable TeamUp message"
        states = asyncio.run(run_antigravity_wake(
            root, available_port(), conversation,
            [sys.executable, str(fake_agentapi), str(argv_log)], message,
            sidecar_env={
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:12345",
                "ANTIGRAVITY_CSRF_TOKEN": "fixture-token",
            },
        ))
        assert states == {"denied": "not_allowed", "allowed": "submitted"}
        [argv] = [json.loads(line) for line in argv_log.read_text().splitlines()]
        assert argv[:3] == ["send-message", "--title=TeamUp mention", conversation]
        assert len(argv) == 4
        assert message in argv[3] and DENIED not in argv[3]
        assert "Room board v1:" in argv[3]


@pytest.mark.parametrize(("offline", "outcome"), [
    pytest.param(False, "submitted", id="online-burst"),
    pytest.param(True, "submitted", id="offline-backlog"),
    pytest.param(True, "failed", id="offline-failure"),
    pytest.param(True, "unknown", id="offline-unknown"),
])
def test_antigravity_mention_delivery_through_client(offline, outcome):
    async def scenario(root):
        port = available_port()
        sender, recipient = Developer(root, "sender", port), Developer(root, "recipient", port)
        conversation = str(uuid4())
        log = root / "agentapi.jsonl"
        script = root / "fake-agentapi.py"
        script.write_text(
            "import json, sys\n"
            "with open(sys.argv[1], 'a', encoding='utf-8') as out:\n"
            "    out.write(json.dumps(sys.argv[2:], ensure_ascii=False) + '\\n')\n"
            + ("sys.exit(2)\n" if outcome == "failed" else
               "import time; time.sleep(60)\n" if outcome == "unknown" else ""),
            encoding="utf-8",
        )
        config = json.loads(recipient.config_path.read_text())
        config["bindings"][0].update(
            harness_instance_id="antigravity-test", session_key=conversation, harness="antigravity",
        )
        config["antigravity_command"] = [sys.executable, str(script), str(log)]
        recipient.config_path.write_text(json.dumps(config), encoding="utf-8")
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:12345", "ANTIGRAVITY_CSRF_TOKEN": "fixture-token"}
        keys = json.dumps({"alice": sender.enrollment_key, "bob": recipient.enrollment_key})
        args = ["serve", "--config", recipient.config_path]
        hooks = []
        # Windows waits once for both mentions and keeps the product's own limit.
        if outcome == "unknown" and sys.platform != "win32":
            # The shorter wait would hide a product limit that leaves agentapi too little time,
            # or that two mentions can't wait for within this test.
            assert 5 <= ANTIGRAVITY_TIMEOUT <= 30
            hooks = [root / "shorter-wait"]
            hooks[0].mkdir()
            (hooks[0] / "sitecustomize.py").write_text(SHORTER_WAIT, encoding="ascii")
        with process("teamup_server.main", "server/src", ["--db", private_data_dir(root) / "server.db", "--port", port],
                     root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys}) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with sender.daemon():
                async with sender.agent() as alice:
                    owner, room_id = await register_sender(alice, "Synthetic Antigravity merge")
                    messages = ['第一条 "quoted" \\path 😀', '第二条 "quoted" \\tail 🚀']
                    sent = []

                    async def send_mentions():
                        for index, text in enumerate(messages):
                            sent.append(await tool(alice, "send_message", room_id=room_id,
                                client_message_id=f"ag-merge-{index}", text=text, mention_member_id=member["member_id"]))
                            if not offline and index == 0:
                                await asyncio.sleep(0.05)

                    async def wait_for_handoffs():
                        await until(lambda: all(harness_states(recipient).get(item["message_id"]) == outcome
                            for item in sent), timeout=80 if sys.platform != "win32" and outcome == "unknown" else 50)
                        database = recipient.socket_path.with_name(f"{recipient.socket_path.name}.notices.sqlite3")
                        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
                            event_ids = [db.execute("SELECT event_id FROM notices WHERE message_id = ?",
                                (item["message_id"],)).fetchone()[0] for item in sent]
                        await asyncio.sleep(0.5)
                        return event_ids

                    with process("teamup_client.main", "client/shared/src", args, recipient.log, env) as client:
                        wait_for_start(lambda: client_is_ready(recipient.socket_path, client), client)
                        async with recipient.agent({"TEAMUP_ANTIGRAVITY_CONVERSATION": conversation}) as bob:
                            member = await tool(bob, "register", name="Merge worker", description="Isolated batching test")
                            await tool(bob, "join_room", room_id=room_id)
                            board = await tool(bob, "get_board", room_id=room_id)
                            await tool(bob, "ack_board", room_id=room_id, version=board["version"])
                            InstallDeveloper.owner(recipient, "wake", "--config", str(recipient.config_path),
                                "antigravity-test", conversation, "--room", room_id, "--sender", owner["member_id"])
                            if not offline:
                                await send_mentions()
                                event_ids = await wait_for_handoffs()
                    if offline:
                        recipient.socket_path.unlink(missing_ok=True)
                        await send_mentions()
                        with process("teamup_client.main", "client/shared/src", args, recipient.log, env,
                                     prepend=hooks) as client:
                            wait_for_start(lambda: client_is_ready(recipient.socket_path, client), client)
                            async with recipient.agent({"TEAMUP_ANTIGRAVITY_CONVERSATION": conversation}):
                                event_ids = await wait_for_handoffs()
                        if outcome != "submitted":
                            recipient.socket_path.unlink(missing_ok=True)
                            with process("teamup_client.main", "client/shared/src", args, recipient.log, env) as client:
                                wait_for_start(lambda: client_is_ready(recipient.socket_path, client), client)
                                async with recipient.agent({"TEAMUP_ANTIGRAVITY_CONVERSATION": conversation}):
                                    await asyncio.sleep(2)
                                    assert all(harness_states(recipient).get(item["message_id"]) == outcome
                                               for item in sent)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert len(calls) == (1 if sys.platform == "win32" else 2)
        for argv in calls:
            assert argv[:3] == ["send-message", "--title=TeamUp mention", conversation]
            assert len(argv) == 4
            assert "Room board v1:" in argv[3]
        if sys.platform == "win32":
            text = calls[0][3]
            assert all(message in text for message in messages)
            assert text.index(messages[0]) < text.index(messages[1])
            assert all(f"Event: {event_id}, message msg-{item['message_id']}" in text
                       for event_id, item in zip(event_ids, sent, strict=True))
            assert "wake-<event_id>" in text
        else:
            assert all(message in argv[3] for message, argv in zip(messages, calls, strict=True))

    with tempfile.TemporaryDirectory(prefix="tu-ag-merge-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(scenario(Path(directory)))
