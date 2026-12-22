"""Acceptance for explicit Kimi conversation identity and control wake delivery."""

import asyncio
import json
import os
import secrets
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import websockets
from test_loop import (
    Developer,
    available_port,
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


def conversation():
    return f"agent:main:main:conversation:{uuid.uuid4()}"


class FakeKimi:
    def __init__(self, root):
        self.profile = root / "kimi-runner-state.json"
        self.requests = []
        self.token = secrets.token_urlsafe(24)

    @asynccontextmanager
    async def running(self):
        async def handler(socket):
            assert socket.request.headers.get("Authorization") == f"Bearer {self.token}"
            request = json.loads(await socket.recv())
            self.requests.append(request)
            await socket.send(json.dumps({
                "jsonrpc": "2.0", "id": request["id"],
                "result": {
                    "conversationKey": request["params"]["conversationKey"],
                    "turnId": f"turn-{len(self.requests)}",
                },
            }))

        server = await websockets.serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        self.profile.write_text(json.dumps({
            "lifecycleStatus": "running",
            "control": {"endpoint": {
                "url": f"ws://127.0.0.1:{port}/control", "host": "127.0.0.1",
                "port": port, "pid": os.getpid(),
                "auth": {"mode": "loopback-dev-token", "token": self.token},
            }},
        }))
        try:
            yield self
        finally:
            server.close()
            await server.wait_closed()


def configure(root, port, control_state):
    alice = Developer(root, "alice", port)
    bob = Developer(root, "bob", port)
    first, second = conversation(), conversation()
    second_key = secrets.token_urlsafe(32)
    data = json.loads(bob.config_path.read_text())
    data["kimi_state"] = control_state
    data["bindings"] = [
        {
            "harness_instance_id": "kimi@mac", "session_key": first, "harness": "kimi",
            "binding_key": bob.binding_key, "member_token": secrets.token_urlsafe(32),
        },
        {
            "harness_instance_id": "kimi@mac", "session_key": second, "harness": "kimi",
            "binding_key": second_key, "member_token": secrets.token_urlsafe(32),
        },
    ]
    bob.config_path.write_text(json.dumps(data))
    return alice, bob, first, second, second_key


async def run_kimi_wake(root, port):
    kimi = FakeKimi(root)
    async with kimi.running():
        alice, bob, first, second, second_key = configure(root, port, str(kimi.profile))
        keys = json.dumps({"alice": alice.enrollment_key, "bob": bob.enrollment_key})
        with (
            process(
                "teamup_server.main", "server/src",
                ["--db", private_data_dir(root) / "server.db", "--port", port], root / "server.log",
                {"TEAMUP_ENROLLMENT_KEYS": keys},
            ) as server,
            alice.daemon(), bob.daemon(),
        ):
            wait_for_start(lambda: tcp_is_ready(port), server)
            async with (
                alice.agent() as sender,
                bob.agent({"TEAMUP_KIMI_CONVERSATION": first}, identity_source=None) as reviewer,
                bob.agent({
                    "TEAMUP_BINDING_KEY": second_key, "TEAMUP_KIMI_CONVERSATION": second,
                }) as other,
            ):
                owner, room_id = await register_sender(sender, "Kimi wake")
                member = await tool(
                    reviewer, "register", name="Kimi reviewer",
                    description="Reviews changes and reports actionable findings.",
                )
                await tool(
                    other, "register", name="Other Kimi",
                    description="Verifies that unrelated conversations stay untouched.",
                )
                for agent in (reviewer, other):
                    await tool(agent, "join_room", room_id=room_id)
                    await tool(agent, "get_board", room_id=room_id)
                    await tool(agent, "ack_board", room_id=room_id, version=1)

                # Every membership has wake by default (#336); the owner opts out first so this test can check denial and a narrow grant.
                for conversation_id in (first, second):
                    InstallDeveloper.owner(
                        bob, "wake", "--config", str(bob.config_path), "kimi@mac", conversation_id,
                    )
                quiet = await tool(
                    sender, "send_message", room_id=room_id, client_message_id="quiet",
                    text="No permission yet", mention_member_id=member["member_id"],
                )
                await until(lambda: harness_states(bob).get(quiet["message_id"]) == "not_allowed")
                assert kimi.requests == []
                await complete_denied(
                    lambda **kw: tool(reviewer, "notifications", **kw), quiet["message_id"]
                )

                InstallDeveloper.owner(
                    bob, "wake", "--config", str(bob.config_path), "kimi@mac", first,
                    "--room", room_id, "--sender", owner["member_id"],
                )
                ping = await tool(
                    sender, "send_message", room_id=room_id, client_message_id="wake",
                    text="Please review the Kimi adapter", mention_member_id=member["member_id"],
                )
                requests = await until(lambda: kimi.requests)
                assert len(requests) == 1
                assert requests[0]["method"] == "conversations.send"
                assert requests[0]["params"]["conversationKey"] == first
                prompt = requests[0]["params"]["text"]
                assert "Please review the Kimi adapter" in prompt
                assert f"msg-{ping['message_id']}" in prompt and "wake-" in prompt
                await until(lambda: harness_states(bob).get(ping["message_id"]) == "submitted")
                assert all(
                    request["params"]["conversationKey"] != second for request in kimi.requests
                )

            # A declared static binding rejects another conversation's reference.
            async with bob.agent({"TEAMUP_KIMI_CONVERSATION": second}, identity_source=None) as wrong:
                await tool(wrong, "notifications", error="unauthorized")


def test_kimi_wake_targets_only_the_permitted_conversation():
    with tempfile.TemporaryDirectory(prefix="tu-kimi-wake-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        async def run():
            async with asyncio.timeout(90):
                await run_kimi_wake(Path(directory), available_port())
        asyncio.run(run())


def test_kimi_lease_survives_client_restart_without_an_mcp_call():
    async def run(root, port):
        kimi = FakeKimi(root)
        async with kimi.running():
            alice, bob, first, _, _ = configure(root, port, str(kimi.profile))
            keys = json.dumps({"alice": alice.enrollment_key, "bob": bob.enrollment_key})
            with (
                process(
                    "teamup_server.main", "server/src",
                    ["--db", private_data_dir(root) / "server.db", "--port", port], root / "server.log",
                    {"TEAMUP_ENROLLMENT_KEYS": keys},
                ) as server,
                alice.daemon(),
            ):
                wait_for_start(lambda: tcp_is_ready(port), server)
                async with alice.agent() as sender:
                    _, room_id = await register_sender(sender, "Kimi restart")
                    with bob.daemon():
                        async with bob.agent({"TEAMUP_KIMI_CONVERSATION": first}, identity_source=None) as agent:
                            member = await tool(
                                agent, "register", name="Kimi reviewer",
                                description="Reviews changes after a Client restart.",
                            )
                            await tool(agent, "join_room", room_id=room_id)
                            await tool(agent, "get_board", room_id=room_id)
                            await tool(agent, "ack_board", room_id=room_id, version=1)
                        InstallDeveloper.owner(
                            bob, "wake", "--config", str(bob.config_path), "kimi@mac", first,
                            "--room", room_id,
                        )

                    # No Kimi MCP process or tool call exists in the new Client run.
                    with bob.daemon():
                        report = InstallDeveloper.owner(
                            bob, "sessions", "--config", str(bob.config_path),
                        )["sessions"]
                        restored = next(item for item in report if item["session_key"] == first)
                        assert restored["attached"] == "kimi"
                        await tool(
                            sender, "send_message", room_id=room_id, client_message_id="restart",
                            text="Wake after restart", mention_member_id=member["member_id"],
                        )
                        [request] = await until(lambda: kimi.requests)
                        assert request["method"] == "conversations.send"
                        assert request["params"]["conversationKey"] == first
                        assert "Wake after restart" in request["params"]["text"]

    with tempfile.TemporaryDirectory(prefix="tu-kimi-restart-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        async def scenario():
            async with asyncio.timeout(90):
                await run(Path(directory), available_port())
        asyncio.run(scenario())
