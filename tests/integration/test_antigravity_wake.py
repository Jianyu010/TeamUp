"""Antigravity Desktop delivery through the ordinary Client and Server."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    process,
    tcp_is_ready,
    tool,
    wait_for,
)
from test_wake import (
    InstallDeveloper,
    complete_denied,
    harness_states,
    register_sender,
    until,
)

DENIED = "TeamUp Antigravity denied test mention"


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
            ["--db", root / "server.db", "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        sender.daemon(),
        process(
            "teamup_client.main", "client/shared/src",
            ["serve", "--config", recipient.config_path], recipient.log, sidecar_env,
        ) as client,
    ):
        wait_for(lambda: tcp_is_ready(port), server)
        wait_for(lambda: client_is_ready(recipient.socket_path, client), client)
        async with (
            sender.agent() as alice,
            recipient.agent({"TEAMUP_ANTIGRAVITY_CONVERSATION": conversation}) as bob,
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
