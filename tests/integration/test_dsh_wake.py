"""Exercise the DSH wake setup through TeamUp, MCP and the shipped Node bridge."""

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from test_loop import (
    ROOT,
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import harness_states, register_sender, until

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._source import CLIENT_PYTHONPATH

DSH_INSTANCE = "dsh@desktop"
PLUGIN = ROOT / "client/shared/harnesses/dsh-wake-plugin"

LEGACY_CONTROLLER = """
const controller = { async prompt(request) { record(request); } };
"""

TRACKED_CONTROLLER = """
let queued = null;
let claimed = null;
const history = [];
let sequence = 0;

function takeSignal(name) {
  const path = join(dirname(capture), name);
  if (!existsSync(path)) return false;
  unlinkSync(path);
  return true;
}

function event(type, data, extra = {}) {
  history.push({ type: 'event', event: { seq: history.length, type, data, ...extra } });
}

function claim() {
  const item = queued;
  queued = null;
  claimed = { item, turn: sequence };
  event('turn/start', { turn: claimed.turn });
  event('user/message', {
    id: item.id, role: 'user', source: { kind: 'user', rpcId: item.rpcId }, content: item.content,
  }, { surfaceOp: 'append' });
  record({ operation: 'claim', item });
}

const controller = {
  async prompt({ sessionId, requestId, content, mode }) {
    if (mode !== 'queue' || queued) throw new Error('unexpected second queue insertion');
    queued = { id: `item-${++sequence}`, rpcId: requestId, placement: 'queued', content };
    record({ operation: 'submit', sessionId, item: queued });
    return { accepted: true };
  },
  async state() {
    if (takeSignal('complete-turn')) {
      if (!claimed) claim();
      event('turn/end', { turn: claimed.turn, reason: { kind: 'completed' } });
      record({ operation: 'complete', item: claimed.item });
      claimed = null;
    }
    return {
      cursor: history.length - 1, active: Boolean(claimed || queued), running: Boolean(claimed),
      queue: queued ? [queued] : [], pendingInput: [],
    };
  },
  async events({ throughSeq = history.length - 1, beforeSeq = throughSeq + 1, maxMessages = 100 }) {
    const end = Math.min(throughSeq + 1, beforeSeq);
    const start = Math.max(0, end - maxMessages);
    return { cursor: throughSeq, records: history.slice(start, end), hasMore: start > 0 };
  },
  async updateQueue({ itemId, action }) {
    if (queued?.id === itemId && takeSignal('claim-before-edit')) claim();
    if (queued?.id !== itemId) {
      throw Object.assign(new Error('queued item not found'), { code: 'session/queue-item-not-found' });
    }
    if (action.kind !== 'edit') throw new Error('unexpected queue mutation');
    queued = { ...queued, content: action.content };
    record({ operation: 'edit', item: queued });
    return { accepted: true };
  },
};
"""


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
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        check=False,
        capture_output=True,
        text=True,
        timeout=PROCESS_START_TIMEOUT,
    )


@contextmanager
def running_bridge(state_path, controller=LEGACY_CONTROLLER):
    node = shutil.which("node")
    assert node is not None, "Node.js is required for the DSH wake integration test"
    profile = state_path.parent
    shutil.copytree(PLUGIN, profile / "node_modules/teamup-dsh-wake", dirs_exist_ok=True)
    capture = profile / "prompts.jsonl"
    runner = profile / "run.mjs"
    runner.write_text(
        """
import { appendFileSync, existsSync, unlinkSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { startWakeBridge } from 'teamup-dsh-wake';

const [statePath, capture] = process.argv.slice(2);
const record = (row) => appendFileSync(capture, JSON.stringify(row) + '\\n', 'utf8');
"""
        + controller
        + """
// As with one TeamUp process per chat, the app refuses a chat that it does not have open.
const isLive = () => !existsSync(join(dirname(capture), 'chat-closed'));
const bridge = await startWakeBridge(controller, { statePath, isLive });
process.once('SIGTERM', async () => {
  await bridge.close();
  process.exit(0);
});
""",
        encoding="utf-8",
    )
    log_path = profile / "bridge.log"
    with log_path.open("wb") as log:
        child = subprocess.Popen(
            [node, str(runner), str(state_path), str(capture)],
            env=minimal_env(), stderr=log,
        )
        try:
            wait_for_start(state_path.is_file, child)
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
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        alice.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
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

    with tempfile.TemporaryDirectory(prefix="tu-dsh-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(scenario(Path(directory)))


def bridge_records(capture):
    if not capture.exists():
        return []
    return [
        json.loads(line)
        for line in capture.read_bytes().splitlines(keepends=True)
        if line.endswith(b"\n")
    ]


async def run_dsh_wake_batch(root, port):
    state_path = root / "dsh" / "teamup-wake.state.json"
    session_id = str(uuid.uuid4())
    alice = Developer(root, "alice", port)
    bob = Developer(root, "bob", port)
    configure_dsh(bob, state_path, session_id)
    keys = json.dumps({"alice": alice.enrollment_key, "bob": bob.enrollment_key})

    with running_bridge(state_path, TRACKED_CONTROLLER) as capture:
        capabilities = json.loads(state_path.read_text()).get("capabilities", [])
        assert "tracked-queue-v1" in capabilities

        with (
            process(
                "teamup_server.main", "server/src",
                ["--db", private_data_dir(root) / "server.db", "--port", port],
                root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys},
            ) as server,
            alice.daemon(),
            bob.daemon(),
        ):
            wait_for_start(lambda: tcp_is_ready(port), server)
            async with (
                alice.agent() as sender,
                bob.agent({"TEAMUP_DSH_SESSION": session_id}, identity_source=None) as recipient,
            ):
                room_name = "DSH tracked queue"
                owner, room_id = await register_sender(sender, room_name)
                member = await tool(
                    recipient, "register", name="DSH reviewer",
                    description="Reviews changes in tracked groups.",
                )
                await tool(recipient, "join_room", room_id=room_id)
                board = await tool(recipient, "get_board", room_id=room_id)
                await tool(recipient, "ack_board", room_id=room_id, version=board["version"])
                grant = grant_dsh_wake(bob, session_id, room_id, owner["member_id"])
                assert grant.returncode == 0, grant.stderr

                async def mention(key, body):
                    return (await tool(
                        sender, "send_message", room_id=room_id, client_message_id=key,
                        text=body, mention_member_id=member["member_id"],
                    ))["message_id"]

                def states_are(expected, *messages):
                    states = harness_states(bob)
                    return all(states.get(message_id) == expected for message_id in messages)

                def captured(operation):
                    return [row for row in bridge_records(capture) if row["operation"] == operation]

                first_body, second_body = "Read the first artifact.", "Read the second artifact."
                first = await mention("first", first_body)
                await until(lambda: states_are("in_flight", first), timeout=20)
                [initial] = captured("submit")
                assert initial["sessionId"] == session_id

                second = await mention("second", second_body)
                await until(lambda: states_are("in_flight", second), timeout=20)
                [edit] = captured("edit")
                grown = edit["item"]
                assert grown["id"] == initial["item"]["id"]
                assert grown["rpcId"] == initial["item"]["rpcId"]
                assert captured("submit") == [initial]
                [grown_content] = grown["content"]
                assert grown_content["type"] == "text"
                grouped = grown_content["text"]
                assert grouped.count(f"Room: {room_name} (room_id {room_id})") == 1
                assert "mention_count: 2\n" in grouped
                assert grouped.count("Room board v") == 1
                assert f"message msg-{first}\n" in grouped
                assert f"message msg-{second}\n" in grouped
                assert grouped.count(first_body) == grouped.count(second_body) == 1
                assert grouped.index(first_body) < grouped.index(second_body)

                # Queue growth checkpoints are 1, 2, 4, so the third mention waits.
                # Once the fourth arrives, let DSH claim inside updateQueue, after preflight.
                third_body, fourth_body = "Review the third artifact.", "Review the fourth artifact."
                third = await mention("third", third_body)
                await until(lambda: states_are("waiting", third), timeout=20)
                (capture.parent / "claim-before-edit").touch()
                fourth = await mention("fourth", fourth_body)
                [claim] = await until(lambda: captured("claim"), timeout=20)
                assert claim["item"] == grown
                await until(lambda: states_are("waiting", third, fourth), timeout=20)
                assert states_are("in_flight", first, second)
                assert captured("submit") == [initial]
                assert captured("edit") == [edit]

                (capture.parent / "complete-turn").touch()
                await until(lambda: states_are("in_flight", third, fourth), timeout=20)
                assert states_are("submitted", first, second)
                [_, tail_submission] = captured("submit")
                assert tail_submission["sessionId"] == session_id
                tail_item = tail_submission["item"]
                assert tail_item["id"] != grown["id"]
                assert tail_item["rpcId"] != grown["rpcId"]
                [tail_content] = tail_item["content"]
                assert tail_content["type"] == "text"
                tail_prompt = tail_content["text"]
                assert "mention_count: 2\n" in tail_prompt
                assert f"message msg-{third}\n" in tail_prompt
                assert f"message msg-{fourth}\n" in tail_prompt
                assert tail_prompt.count(third_body) == tail_prompt.count(fourth_body) == 1
                assert tail_prompt.index(third_body) < tail_prompt.index(fourth_body)
                assert first_body not in tail_prompt and second_body not in tail_prompt

                (capture.parent / "complete-turn").touch()
                await until(lambda: states_are("submitted", third, fourth), timeout=20)
                assert [(row["operation"], row["item"]["id"]) for row in bridge_records(capture)] == [
                    ("submit", grown["id"]), ("edit", grown["id"]), ("claim", grown["id"]),
                    ("complete", grown["id"]), ("submit", tail_item["id"]),
                    ("claim", tail_item["id"]), ("complete", tail_item["id"]),
                ]


def test_dsh_edits_one_queued_batch_and_preserves_the_claimed_revision():
    async def scenario(root):
        async with asyncio.timeout(90):
            await run_dsh_wake_batch(root, available_port())

    with tempfile.TemporaryDirectory(prefix="tu-dsh-batch-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(scenario(Path(directory)))
