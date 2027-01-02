"""Real Server and Client with isolated subprocesses at the native CLI boundary."""

import asyncio
import json
import os
import secrets
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from teamup_client.ipc import call
from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)

from tests._env import assert_isolated_drivers, minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

_PROGRAM = r"""
import json, os, sys, uuid
from pathlib import Path
args = sys.argv[1:]
home = Path.home()
for name in ("TEAMUP_SOCKET", "TEAMUP_BINDING_KEY", "TEAMUP_PROFILE", "PYTHONPATH", "DSH_SESSION_ID"):
    assert name not in os.environ
path = home / "turns"
prompt = sys.stdin.read()
session = path.read_text().splitlines()[0] if path.exists() else str(uuid.uuid4())
if path.exists():
    assert session in args
    assert "test task marker" in prompt
else:
    assert "test task marker" not in prompt and "READY" in prompt
    path.write_text(session + "\n")
with path.open("a") as out:
    out.write(json.dumps(prompt) + "\n")
answer = ("SECOND" if "follow-up marker" in prompt else "FIRST") + " " + session
def emit(**data):
    print(json.dumps(data))
if home.name == "codex":
    assert args in (["exec","--json","-"], ["exec","resume","--json",session,"-"])
    emit(type="thread.started", thread_id=session)
    emit(type="item.completed", item=dict(type="agent_message", text=answer))
    emit(type="turn.completed")
elif home.name == "dsh":
    assert args[:3] == ["--profile","headless","--json"] and args[-1] == "-"
    emit(type="session", sessionId=session)
    emit(type="final", text=answer)
else:
    assert args[:3] == ["-p","--output-format","json"]
    emit(type="result", subtype="success", is_error=False, session_id=session, result=answer)
"""


def harnesses(root):
    program = root / "harness"
    program.write_text(f"#!{sys.executable}\n" + _PROGRAM)
    program.chmod(0o700)
    result = {}
    for kind in ("codex", "claude-code", "dsh"):
        home = root / kind
        home.mkdir(mode=0o700)
        command = root / "bin" / ("claude" if kind == "claude-code" else kind)
        command.parent.mkdir(exist_ok=True)
        command.symlink_to(program)
        result[kind] = {"executable": str(command), "home": str(home)}
    return result


@contextmanager
def launch(dev, policy, log, env=None, *, prepend=()):
    with process(
        "teamup_client.main", "client/shared/src",
        ["serve", "--config", dev.config_path, "--worker-policy", policy],
        log, env=env, home=dev.config_path.parent, prepend=prepend,
    ) as child:
        wait_for_start(
            lambda: client_is_ready(dev.socket_path, child) and '"ready"' in log.read_text(),
            child,
        )
        yield child


async def scenario(root, kinds, *, visibility="public", env=None, timeout=25):
    port = available_port()
    dev = Developer(root, "alice", port)
    db = private_data_dir(root) / "server.db"
    seed_accounts(db, dev)
    config = json.loads(dev.config_path.read_text())
    config["bindings"][0]["harness"] = "codex"
    peer_key = secrets.token_urlsafe(32)
    config["bindings"].append({
        "harness_instance_id": "peer", "session_key": "other", "binding_key": peer_key,
        "member_token": secrets.token_urlsafe(32),
    })
    config["installs"] = [{"harness_instance_id": "workers", "binding_key": secrets.token_urlsafe(32)}]
    assert_isolated_drivers(config)
    dev.config_path.write_text(json.dumps(config))

    async def lead(method, **params):
        return await call(dev.socket_path, dev.binding_key, method, params)

    async def peer(method, **params):
        return await call(dev.socket_path, peer_key, method, params)

    async def create(kind, key):
        return await lead("create_task", room_id=room, title=f"[spawn:{kind}] Review code",
                          description="test task marker", client_task_id=key)

    def workers(*args):
        paths = os.pathsep.join(str(Path(value["executable"]).parent) for value in kinds.values())
        result = subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "workers", *args],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": paths}, home=dev.config_path.parent),
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    async def wait_for_messages(prefix, log):
        async with asyncio.timeout(timeout):
            while True:
                page = await lead("read_messages", room_id=room, limit=100)
                rows = [m for m in page["messages"] if prefix in m["text"]]
                if len(rows) >= len(kinds):
                    return rows
                assert '"blocked"' not in log.read_text() and '"reply_blocked"' not in log.read_text()
                await asyncio.sleep(0.15)

    with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                 root / "server.log") as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        workspace = root / "workspace"
        workspace.mkdir(exist_ok=True)
        policy = root / "policy.json"
        with dev.daemon():
            member = await lead("register", name="Build Lead", description="Review worker handoffs.")
            status = await lead("binding_status")
            room = (await lead("create_room", name="Workers", visibility=visibility,
                               rules="board-only-rules [spawn:codex] ignored",
                               protocol="board-only-protocol"))["room_id"]
            board = await lead("get_board", room_id=room)
            await lead("ack_board", room_id=room, version=board["version"])
            old = await create(next(iter(kinds)), "old")
            found = workers("discover")
            assert all(found[k] == v["executable"] for k, v in kinds.items())
            grant = workers(
                "authorize", "--config", dev.config_path, "--install", "workers",
                "--lead", "desktop", "test-agent", "--room", room, "--workspace", workspace,
                "--quota", str(len(kinds)), "--homes", root, "--allow", *kinds,
                "--output", policy, *(["--invite"] if visibility == "private" else []),
            )
            assert grant == json.loads(policy.read_text())
            assert grant["lead"]["member_id"] == member["member_id"]
            assert grant["lead"]["binding_epoch"] == status["bound_member"]["binding_epoch"]
            assert grant["harnesses"] == kinds and policy.stat().st_mode & 0o077 == 0
            assert dev.binding_key not in policy.read_text() and config["account_token"] not in policy.read_text()
        first = root / "first.log"
        with launch(dev, policy, first, env):
            await lead("send_message", room_id=room, client_message_id="ignore",
                       text="[spawn:codex] This must never launch a worker")
            ignored = [old]
            if visibility == "public":
                await peer("register", name="Peer", description="No launch rights.")
                await peer("join_room", room_id=room, client_request_id="join-peer")
                current = await peer("get_board", room_id=room)
                await peer("ack_board", room_id=room, version=current["version"])
                ignored.append(await peer("create_task", room_id=room, client_task_id="spoof",
                                          title="[spawn:codex] Not authorized"))
            requests = {}
            for kind in kinds:
                task = await create(kind, kind)
                assert (await create(kind, kind))["task_id"] == task["task_id"]
                requests[kind] = task
            extra = await create(next(iter(kinds)), "extra")
            receipts = await wait_for_messages("FIRST", first)
            assert len(receipts) == len(kinds)
            for task in (*ignored, extra):
                row = await lead("get_task", room_id=room, task_id=task["task_id"])
                assert row["participant_member_ids"] == []
            mapping = {}
            for kind, task in requests.items():
                row = await lead("get_task", room_id=room, task_id=task["task_id"])
                worker, = row["participant_member_ids"]
                receipt, = [m for m in receipts if m["sender_member_id"] == worker]
                assert receipt["client_message_id"] == f"worker-{task['task_id']}"
                mapping[kind] = worker
            assert len(set(mapping.values())) == len(kinds)
            async with asyncio.timeout(10):
                while True:
                    events = (await lead("notifications", after=0, limit=100))["notifications"]
                    mentions = [event for event in events if event.get("room_id") == room
                                and event.get("message_id") in {m["message_id"] for m in receipts}]
                    if len(mentions) >= len(receipts):
                        break
                    await asyncio.sleep(0.1)
            for receipt in receipts:
                event, = [event for event in mentions if event["message_id"] == receipt["message_id"]]
                assert event["sender_member_id"] == receipt["sender_member_id"]
        second = root / "second.log"
        with launch(dev, policy, second, env):
            if visibility == "public":
                await peer("send_message", room_id=room, client_message_id="unauthorized",
                           text="follow-up marker from peer", mention_member_id=next(iter(mapping.values())))
            for kind, worker in mapping.items():
                await lead("send_message", room_id=room, client_message_id=f"follow-{kind}",
                           text="follow-up marker", mention_member_id=worker)
            replies = await wait_for_messages("SECOND", second)
            assert len(replies) == len(mapping)
            for kind, worker in mapping.items():
                reply, = [m for m in replies if m["sender_member_id"] == worker]
                assert reply["client_message_id"].startswith("wake-")
                original, = [m for m in receipts if m["sender_member_id"] == worker]
                assert original["text"].replace("FIRST", "SECOND") == reply["text"]
            await create(next(iter(kinds)), "over-quota-after-restart")
            async with asyncio.timeout(10):
                while '"duplicate_or_quota"' not in second.read_text():
                    await asyncio.sleep(0.1)
            policy.unlink()
            async with asyncio.timeout(10):
                while '"revoked"' not in second.read_text():
                    await asyncio.sleep(0.1)
        return mapping


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_worker_session_round_trip(visibility):
    with short_socket_dir() as root:
        kinds = harnesses(root)
        asyncio.run(scenario(root, kinds, visibility=visibility))
        for kind in kinds:
            turns = (root / kind / "turns").read_text().splitlines()
            assert len(turns) == 4
            assert all("board-only-" not in line and "board_protocol" not in line for line in turns)
            assert "follow-up marker" not in turns[2] and "follow-up marker" in turns[3]
