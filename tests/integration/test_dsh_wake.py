"""Exercise the DSH wake setup through TeamUp, MCP and the shipped Node bridge."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from test_kimi_wake import harness_states
from test_loop import (
    ROOT,
    Developer,
    available_port,
    process,
    tcp_is_ready,
    tool,
    wait_for,
)
from test_wake import until

from tests._source import CLIENT_PYTHONPATH

DSH_INSTANCE = "dsh@desktop"
PLUGIN = ROOT / "client/shared/harnesses/dsh-wake-plugin"


def configure_dsh(client, state_path, session_id):
    config = json.loads(client.config_path.read_text())
    config["dsh_state"] = str(state_path)
    config["bindings"][0].update(
        harness_instance_id=DSH_INSTANCE, session_key=session_id, harness="dsh"
    )
    client.config_path.write_text(json.dumps(config))


def grant_dsh_wake(client, session_id, room_id, sender_id):
    return subprocess.run(
        [
            sys.executable, "-m", "teamup_client.main", "wake",
            "--config", str(client.config_path), DSH_INSTANCE, session_id,
            "--room", room_id, "--sender", sender_id,
        ],
        cwd=ROOT,
        env=os.environ | {"PYTHONPATH": CLIENT_PYTHONPATH},
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )


@contextmanager
def running_bridge(state_path):
    node = shutil.which("node")
    assert node is not None, "Node.js is required for the DSH wake integration test"
    profile = state_path.parent
    shutil.copytree(PLUGIN, profile / "node_modules/teamup-dsh-wake")
    capture = profile / "prompts.jsonl"
    runner = profile / "run.mjs"
    runner.write_text(
        """
import { appendFileSync } from 'node:fs';
import { startWakeBridge } from 'teamup-dsh-wake';

const [statePath, capture] = process.argv.slice(2);
const bridge = await startWakeBridge({
  async prompt(request) {
    appendFileSync(capture, JSON.stringify(request) + '\\n', 'utf8');
  },
}, { statePath });
process.once('SIGTERM', async () => {
  await bridge.close();
  process.exit(0);
});
""",
        encoding="utf-8",
    )
    log_path = profile / "bridge.log"
    with log_path.open("wb") as log:
        child = subprocess.Popen([node, str(runner), str(state_path), str(capture)], stderr=log)
        try:
            wait_for(state_path.is_file, child)
            yield capture
        except BaseException:
            sys.stderr.write(log_path.read_text(errors="replace"))
            raise
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


async def run_dsh_wake(root, port):
    state_path = root / "dsh" / "teamup-wake.state.json"
    session_id = str(uuid.uuid4())
    alice = Developer(root, "alice", port)
    bob = Developer(root, "bob", port)
    configure_dsh(bob, state_path, session_id)
    keys = json.dumps({"alice": alice.enrollment_key, "bob": bob.enrollment_key})

    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", root / "server.db", "--port", port],
            root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        alice.daemon(),
    ):
        wait_for(lambda: tcp_is_ready(port), server)
        async with alice.agent() as sender:
            owner = await tool(
                sender, "register", name="Owner", description="Owns the room and its review."
            )
            room_name = "DSH wake acceptance"
            rule = "Share actionable review findings."
            room = await tool(sender, "create_room", name=room_name, rules=rule)
            room_id, sender_id = room["room_id"], owner["member_id"]
            board = await tool(sender, "get_board", room_id=room_id)
            await tool(sender, "ack_board", room_id=room_id, version=board["version"])

            async def mention(key, text):
                return await tool(
                    sender, "send_message", room_id=room_id, client_message_id=key,
                    text=text, mention_member_id=member["member_id"],
                )

            assert not state_path.exists()
            with bob.daemon() as daemon:
                async with bob.agent({"TEAMUP_DSH_SESSION": session_id}) as recipient:
                    member = await tool(
                        recipient, "register", name="DSH reviewer",
                        description="Reviews changes and reports actionable findings.",
                    )
                    await tool(recipient, "join_room", room_id=room_id)
                    board = await tool(recipient, "get_board", room_id=room_id)
                    await tool(recipient, "ack_board", room_id=room_id, version=board["version"])

                    rejected = grant_dsh_wake(bob, session_id, room_id, sender_id)
                    assert rejected.returncode == 1, rejected
                    assert json.loads(rejected.stderr)["error"]["code"] == "wake_unsupported"
                    quiet = await mention("before-bridge", "Check the polling fallback")
                    quiet_id = quiet["message_id"]
                    await until(lambda: harness_states(bob).get(quiet_id) == "not_allowed")
                    quiet_event = bob.wait_for_notice(quiet_id, daemon)["event_id"]
                    notices = (await tool(recipient, "notifications"))["notifications"]
                    [notice] = [entry for entry in notices if entry.get("message_id") == quiet_id]
                    assert notice == {
                        "event_id": quiet_event, "message_id": quiet_id,
                        "room_id": room_id, "sender_member_id": sender_id,
                    }
                    # Grants recheck unhandled notices, so finish this polled mention first.
                    await tool(recipient, "notifications", complete_event_ids=[quiet_event])

            # Restart the same Client after the plugin writes state, without a new DSH MCP call.
            with running_bridge(state_path) as capture, bob.daemon() as daemon:
                granted = grant_dsh_wake(bob, session_id, room_id, sender_id)
                assert granted.returncode == 0, granted.stderr
                assert json.loads(granted.stdout) == {"rooms": [room_id], "senders": [sender_id]}

                body = "Review the DSH wake handoff."
                wake = await mention("after-bridge", body)
                message_id = wake["message_id"]
                await until(lambda: harness_states(bob).get(message_id) == "submitted", timeout=15)
                event_id = bob.wait_for_notice(message_id, daemon)["event_id"]

                [request] = [json.loads(line) for line in capture.read_text().splitlines()]
                assert request["sessionId"] == session_id
                assert request["mode"] == "queue"
                [content] = request["content"]
                assert content["type"] == "text"
                prompt = content["text"]
                assert prompt.startswith("[TeamUp mention")
                assert f"(member {sender_id})" in prompt
                assert f"Room: {room_name} (room_id {room_id})" in prompt
                assert f"Event: {event_id}, message msg-{message_id}" in prompt
                assert f'client_message_id "wake-{event_id}"' in prompt
                assert f"Message:\n{body}\n" in prompt
                assert f"Rules: {rule}" in prompt


def test_dsh_wake_falls_back_to_polling_until_the_bridge_is_installed():
    async def scenario(root):
        async with asyncio.timeout(90):
            await run_dsh_wake(root, available_port())

    with tempfile.TemporaryDirectory(prefix="tu-dsh-", dir="/tmp") as directory:
        asyncio.run(scenario(Path(directory)))
