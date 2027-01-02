"""Independent Clients share only the TeamUp Server. The target owns execution."""

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client.ipc import call
from teamup_server.collaboration import Collaboration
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
from test_managed_workers import harnesses, launch

from tests._env import assert_isolated_drivers, minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH
from tests.scenarios._room_sync import COMMANDS, LoopbackRelay
from tests.scenarios._stack import make_certificate

posix_supervisor = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def owner(dev, kinds, *command, refused=False):
    paths = os.pathsep.join(str(Path(value["executable"]).parent) for value in kinds.values())
    result = subprocess.run(
        [sys.executable, "-m", "teamup_client.main", *command, "--config", dev.config_path],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, **({"PATH": paths} if kinds else {})}, home=dev.config_path.parent),
        capture_output=True, text=True, timeout=30, check=False,
    )
    if refused:
        assert result.returncode != 0
        return result.stderr
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def setup(root, port, db, same_account):
    source = Developer(root, "alice", port)
    target = Developer(root, "bob", port)
    if same_account:
        seed_accounts(db, source)
        token = Collaboration(db, {}).login("alice", "a sufficiently long password")["access_token"]
    else:
        token = seed_accounts(db, source, target)["bob"]
    config = json.loads(target.config_path.read_text())
    config.pop("enrollment_key", None)
    config["account_token"] = token
    config["bindings"][0].update(harness="codex", harness_instance_id="target")
    assert_isolated_drivers(config)
    target.config_path.write_text(json.dumps(config))
    return source, target


async def cross_client(root, kinds, *, same_account, visibility, env=None, timeout=35, tls=None,
                       interrupt=None):
    port = available_port()
    db = private_data_dir(root) / "server.db"
    source, target = setup(root, port, db, same_account)
    server_args = ["--db", db, "--port", port]
    if tls:
        cert, key = tls
        server_args += ["--tls-cert", cert, "--tls-key", key]
        for client in (source, target):
            config = json.loads(client.config_path.read_text())
            config.update(server_url=f"https://127.0.0.1:{port}", ca_file=str(cert))
            assert_isolated_drivers(config)
            client.config_path.write_text(json.dumps(config))
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    policy = root / "grant.json"
    owner(target, kinds, "init-install", "teamup-workers")
    receiver = owner(target, kinds, "workers", "init-receiver")
    assert set(receiver) == {"session_key", "harness_instance_id"}
    owner(target, kinds, "workers", "init-receiver", refused=True)
    source_snapshot = source.config_path.read_bytes()

    async def lead(method, **params):
        return await call(source.socket_path, source.binding_key, method, params)

    async def host(method, **params):
        return await call(target.socket_path, target.binding_key, method, params)

    async def board(agent, room):
        current = await agent("get_board", room_id=room)
        await agent("ack_board", room_id=room, version=current["version"])

    async def dispatch(agent, kind, route, key):
        return await agent(
            "create_task", room_id=room, client_task_id=key,
            title=f"[spawn:{kind}{route}] Review code", description="test task marker",
        )

    async def messages(marker, log):
        async with asyncio.timeout(timeout):
            while True:
                page = await lead("read_messages", room_id=room, limit=100)
                replies = [m for m in page["messages"] if marker in m["text"]]
                if len(replies) >= len(kinds):
                    return replies
                assert '"blocked"' not in log.read_text() and '"reply_blocked"' not in log.read_text()
                await asyncio.sleep(0.15)

    with process("teamup_server.main", "server/src", server_args,
                 root / "server.log") as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        with source.daemon():
            sender = await lead("register", name="Build Lead", description="Request reviews.")
            with target.daemon():
                local = await host("register", name="Review Host", description="Owns this room.")
                room = (await host("create_room", name="Build", visibility=visibility,
                                   rules="board-only-rules", protocol="board-only-protocol"))["room_id"]
                await board(host, room)
                if visibility == "private":
                    await host("invite_to_room", room_id=room, member_id=sender["member_id"],
                               client_request_id="authorize-requester")
                await lead("join_room", room_id=room, client_request_id="join")
                await board(lead, room)
                if visibility == "private":
                    # Use the room owner's binding so named invitations work.
                    target_id = local["member_id"]
                    flags = ["--receiver", "target", "test-agent", "--invite"]
                else:
                    ready = owner(target, kinds, "workers", "receive", "--room", room)
                    target_id = ready["receiver_member_id"]
                    assert owner(target, kinds, "workers", "receive", "--room", room) == ready
                    flags = []
                args = [
                    "workers", "authorize", "--room", room, "--workspace", workspace, "--homes", root,
                    "--quota", str(len(kinds) + 1), "--max-followups", "1",
                    "--allow", *kinds, "--output", policy, *flags,
                ]
                for other in (target_id, str(uuid4())):
                    owner(target, kinds, *args, "--remote-lead", other, refused=True)
                    assert not policy.exists()
                if not same_account:
                    failure = owner(target, kinds, *args, "--remote-lead", sender["member_id"], refused=True)
                    assert "same TeamUp account" in failure
                    assert not policy.exists()
                    if visibility == "private":
                        return
                    # Model a previously authorized file with valid room generations.
                    # The receiver must check the account again when loading it.
                    grant = owner(target, kinds, *args, "--remote-lead", local["member_id"])
                    roster = (await host("list_room_members", room_id=room))["members"]
                    lead_row, = [r for r in roster if r["member_id"] == sender["member_id"]]
                    grant["remote_lead"].update(member_id=sender["member_id"], membership_id=lead_row["membership_id"])
                    policy.write_text(json.dumps(grant))
                else:
                    grant = owner(target, kinds, *args, "--remote-lead", sender["member_id"])
                assert grant["receiver"]["member_id"] == target_id
                assert grant["remote_lead"]["member_id"] == sender["member_id"]
                assert grant["max_followups"] == 1
                assert source.binding_key not in policy.read_text()
                assert target.binding_key not in policy.read_text()
                assert "lead" not in grant
                destination = "@" + target_id
                first_kind = next(iter(kinds))
                old = await dispatch(lead, first_kind, destination, "old")

            first = root / "first.log"
            if not same_account:
                with process("teamup_client.main", "client/shared/src",
                             ["serve", "--config", target.config_path, "--worker-policy", policy],
                             first, home=target.config_path.parent) as child:
                    wait_for_start(lambda: client_is_ready(target.socket_path, child), child)
                    task = await dispatch(lead, first_kind, destination, "legacy")
                    async with asyncio.timeout(12):
                        while first.read_text().count('"reason": "unauthorized"') < 1:
                            await asyncio.sleep(0.1)
                    assert '"ready"' not in first.read_text()
                    row = await lead("get_task", room_id=room, task_id=task["task_id"])
                    assert not row["participant_member_ids"]
                return
            with launch(target, policy, first, env) as client:
                ignored = [
                    old,
                    await dispatch(lead, first_kind, "", "no-destination"),
                    await dispatch(lead, first_kind, "@" + str(uuid4()), "wrong-host"),
                    await dispatch(host, first_kind, destination, "spoof"),
                ]
                await lead("send_message", room_id=room, client_message_id="ignore",
                           text=f"[spawn:{first_kind}{destination}] plain chat")
                tasks = {}
                for kind in kinds:
                    task = await dispatch(lead, kind, destination, kind)
                    assert (await dispatch(lead, kind, destination, kind))["task_id"] == task["task_id"]
                    tasks[kind] = task
                if interrupt:
                    await interrupt(root, policy, room, lead, host, client)
                    return
                results = await messages("FIRST", first)
                assert len(results) == len(tasks)
                roster = (await lead("list_room_members", room_id=room))["members"]
                owners = {row["member_id"]: row["owner_username"] for row in roster}
                assert owners[sender["member_id"]] == "alice"
                mapping = {}
                for kind, task in tasks.items():
                    live = await lead("get_task", room_id=room, task_id=task["task_id"])
                    worker, = live["participant_member_ids"]
                    assert owners[worker] == "alice"
                    receipt, = [m for m in results if m["sender_member_id"] == worker]
                    assert receipt["client_message_id"] == "worker-" + task["task_id"]
                    mapping[kind] = worker
                assert len(set(mapping.values())) == len(tasks)
                for task in ignored:
                    row = await lead("get_task", room_id=room, task_id=task["task_id"])
                    assert row["participant_member_ids"] == []
                async with asyncio.timeout(10):
                    while first.read_text().count('"active"') < len(kinds):
                        await asyncio.sleep(0.1)
            second = root / "second.log"
            with launch(target, policy, second, env):
                await host("send_message", room_id=room, text="Unauthorized follow-up marker",
                           client_message_id="host", mention_member_id=mapping[first_kind])
                for kind, worker in mapping.items():
                    await lead("send_message", room_id=room, text="follow-up marker",
                               client_message_id="again-" + kind, mention_member_id=worker)
                replies = await messages("SECOND", second)
                assert len(replies) == len(mapping)
                for worker in mapping.values():
                    answer, = [m for m in replies if m["sender_member_id"] == worker]
                    original, = [m for m in results if m["sender_member_id"] == worker]
                    assert answer["client_message_id"].startswith("wake-")
                    assert answer["text"] == original["text"].replace("FIRST", "SECOND")
                await lead("send_message", room_id=room, text="Over budget follow-up marker",
                           client_message_id="over-limit", mention_member_id=mapping[first_kind])
                async with asyncio.timeout(12):
                    while '"followup_quota"' not in second.read_text():
                        await asyncio.sleep(0.1)
                if visibility == "public":
                    # The member ID still matches, but the old consent ended when it left.
                    await lead("leave_room", room_id=room, client_request_id="end-grant")
                    await lead("join_room", room_id=room, client_request_id="new-membership")
                    await board(lead, room)
                    denied = await dispatch(lead, first_kind, destination, "stale")
                    async with asyncio.timeout(12):
                        while '"waiting"' not in second.read_text():
                            await asyncio.sleep(0.1)
                    live = await lead("get_task", room_id=room, task_id=denied["task_id"])
                    assert live["participant_member_ids"] == []
                policy.unlink()
                async with asyncio.timeout(10):
                    while '"revoked"' not in second.read_text():
                        await asyncio.sleep(0.1)
            assert source.config_path.read_bytes() == source_snapshot
            return mapping


@posix_supervisor
@pytest.mark.parametrize("same_account,visibility", [
    (True, "public"), (True, "private"), (False, "public"), (False, "private"),
])
def test_cross_client_workers(same_account, visibility):
    with short_socket_dir() as root:
        kinds = harnesses(root)
        tls = make_certificate(root) if visibility == "private" else None
        asyncio.run(cross_client(root, kinds, same_account=same_account, visibility=visibility, tls=tls))
        for kind in kinds:
            if not same_account:
                assert not (root / kind / "turns").exists()
                continue
            turns = (root / kind / "turns").read_text().splitlines()
            assert len(turns) == 4
            assert all("board-only-" not in line and "board_rules" not in line for line in turns)
            assert "follow-up marker" in turns[-1] and "Unauthorized" not in turns[-1]


@posix_supervisor
@pytest.mark.parametrize("stop", ["local-revocation", "remote-departure"])
def test_authority_loss_interrupts_only_the_owned_turn(stop):
    import fcntl

    async def interrupt(root, policy, room, lead, host, client):
        async with asyncio.timeout(18):
            while not (root / "running").exists():
                await asyncio.sleep(0.1)
            if stop == "local-revocation":
                policy.unlink()
            else:
                await lead("leave_room", room_id=room, client_request_id="withdraw")
            # Only the native command holds this lock. Its release proves it exited.
            with (root / "turn.lock").open() as stream:
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.1)
            messages = (await host("read_messages", room_id=room))["messages"]
            assert not any(m.get("client_message_id", "").startswith("worker-") for m in messages)

    with short_socket_dir() as root:
        kinds = harnesses(root)
        (root / "harness").write_text(f"#!{sys.executable}\n" + r"""
import fcntl, os, sys, time
from pathlib import Path
root = Path.home().parent
prompt = sys.stdin.read()
if "test task marker" in prompt:
    with (root / "turn.lock").open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        (root / "running").touch()
        time.sleep(60)
print('{"type":"session","sessionId":"test-owned"}')
print('{"type":"final","text":"READY"}')
""")
        asyncio.run(cross_client(root, {"dsh": kinds["dsh"]}, same_account=True,
                                 visibility="public", interrupt=interrupt))


@posix_supervisor
def test_client_shutdown_does_not_wait_for_detached_stdout():
    async def interrupt(root, policy, room, lead, host, client):
        try:
            async with asyncio.timeout(18):
                while not (root / "detached").exists():
                    await asyncio.sleep(0.05)
            # Exercise the Client's SIGTERM handler before fixture teardown
            # can force a hung Client to exit.
            client.terminate()
            assert await asyncio.to_thread(client.wait, timeout=4) == 0
            assert not (root / "writer-exited").exists()
        finally:
            (root / "release").touch()
        async with asyncio.timeout(3):
            while not (root / "writer-exited").exists():
                await asyncio.sleep(0.05)

    with short_socket_dir() as root:
        kinds = harnesses(root)
        (root / "harness").write_text(f"#!{sys.executable}\n" + r"""
import os, sys, time
from pathlib import Path
root = Path.home().parent
sys.stdin.read()
if os.fork() == 0:
    os.setsid()
    (root / "detached").touch()
    deadline = time.monotonic() + 12
    while not (root / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    (root / "writer-exited").touch()
    os._exit(0)
time.sleep(15)
""")
        asyncio.run(cross_client(root, {"dsh": kinds["dsh"]}, same_account=True,
                                 visibility="public", interrupt=interrupt))


async def two_targets(root):
    port = available_port()
    source = Developer(root, "lead", port)
    targets = [Developer(root, name, port) for name in ("east", "west")]
    db = private_data_dir(root) / "server.db"
    seed_accounts(db, source)
    for target in targets:
        config = json.loads(target.config_path.read_text())
        config.pop("enrollment_key", None)
        config["account_token"] = Collaboration(db, {}).login("lead", "a sufficiently long password")["access_token"]
        config["bindings"][0]["harness_instance_id"] = target.config_path.parent.name
        assert_isolated_drivers(config)
        target.config_path.write_text(json.dumps(config))

    async def lead(method, **params):
        return await call(source.socket_path, source.binding_key, method, params)

    with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                 root / "server.log") as server, ExitStack() as clients:
        wait_for_start(lambda: tcp_is_ready(port), server)
        clients.enter_context(source.daemon())
        sender = await lead("register", name="Lead", description="Direct reviews to named hosts.")
        room = (await lead("create_room", name="Multi-host"))["room_id"]
        board = await lead("get_board", room_id=room)
        await lead("ack_board", room_id=room, version=board["version"])
        routes = {}
        for target in targets:
            directory = target.config_path.parent
            workspace = directory / "workspace"
            workspace.mkdir()
            kinds = {"dsh": harnesses(directory)["dsh"]}
            owner(target, kinds, "init-install", "teamup-workers")
            owner(target, kinds, "workers", "init-receiver")
            policy = directory / "grant.json"
            with target.daemon():
                result = owner(target, kinds, "workers", "receive", "--room", room, "--name", "Build Host")
                routes[directory] = result["receiver_member_id"]
                owner(target, kinds, "workers", "authorize", "--room", room, "--remote-lead",
                      sender["member_id"], "--workspace", workspace, "--homes", directory,
                      "--allow", "dsh", "--output", policy)
            clients.enter_context(launch(target, policy, directory / "supervisor.log"))
        assert len(set(routes.values())) == 2
        jobs = {}
        for directory, receiver in routes.items():
            jobs[directory] = await lead(
                "create_task", room_id=room, client_task_id=directory.name,
                title=f"[spawn:dsh@{receiver}] Review", description=f"test task marker for {directory.name}",
            )
        async with asyncio.timeout(25):
            while True:
                messages = (await lead("read_messages", room_id=room))["messages"]
                receipts = {m["client_message_id"]: m for m in messages if "FIRST" in m["text"]}
                if len(receipts) >= 2:
                    break
                await asyncio.sleep(0.1)
        members = (await lead("list_room_members", room_id=room))["members"]
        owners = {m["member_id"]: m["owner_username"] for m in members}
        for directory, job in jobs.items():
            live = await lead("get_task", room_id=room, task_id=job["task_id"])
            worker, = live["participant_member_ids"]
            assert owners[worker] == "lead"
            assert receipts["worker-" + job["task_id"]]["sender_member_id"] == worker
            turns = (directory / "dsh" / "turns").read_text().splitlines()
            assert len(turns) == 3 and f"test task marker for {directory.name}" in turns[-1]


@posix_supervisor
def test_two_receivers_with_identical_names_only_launch_their_own_task():
    with short_socket_dir() as root:
        asyncio.run(two_targets(root))


@contextmanager
def private_room(root):
    """A private room, and a target whose receiver doesn't belong to it yet.

    Nothing here starts a worker, so this also runs on native Windows. There
    ``init-receiver`` refuses to write the profile, so the binding is added by hand.
    """
    port = available_port()
    db = private_data_dir(root) / "server.db"
    with (
        LoopbackRelay(SimpleNamespace(url=f"http://127.0.0.1:{port}")) as relay,
        process("teamup_server.main", "server/src", ["--db", db, "--port", port], root / "server.log") as server,
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        source = Developer(root, "alice", port)
        target = Developer(root, "bob", relay.listener.server_port)
        seed_accounts(db, source, target)
        config = json.loads(target.config_path.read_text())
        config["bindings"].append({
            "binding_key": secrets.token_urlsafe(32), "member_token": secrets.token_urlsafe(32),
            "harness_instance_id": "teamup-worker-receiver", "session_key": "receiver-test",
        })
        assert_isolated_drivers(config)
        target.config_path.write_text(json.dumps(config))

        def lead(method, **params):
            return asyncio.run(call(source.socket_path, source.binding_key, method, params))

        with source.daemon(), target.daemon():
            lead("register", name="Lead", description="Owns this room.")
            room = lead("create_room", name="Build", visibility="private")["room_id"]
            lead("ack_board", room_id=room, version=lead("get_board", room_id=room)["version"])

            def joins():
                """The operation of every join request that reached the Server."""
                return [x.operation_id for x in relay.calls(COMMANDS, "POST") if x.kind == "join_room"]

            def receive(*, refused=False):
                """One explicit run, and the join requests it sent."""
                before = len(joins())
                answer = owner(target, {}, "workers", "receive", "--room", room, refused=refused)
                return answer, joins()[before:]

            def invite(member):
                lead("invite_to_room", room_id=room, member_id=member, client_request_id="admit")

            def members():
                return [m["member_id"] for m in lead("list_room_members", room_id=room)["members"]]

            yield SimpleNamespace(relay=relay, room=room, receive=receive, joins=joins, invite=invite,
                                  members=members)


def refused_receiver(answer):
    """The member the owner has to admit. Only the refusal names it."""
    found = re.search(r"Receiver (\S+) could not join \(forbidden\)", answer)
    assert found, answer
    return found[1]


def test_a_receiver_refused_by_a_private_room_joins_once_it_is_invited():
    """The error says to check room admission, so the same command must work afterwards (#1001)."""
    with short_socket_dir() as root, private_room(root) as lab:
        answer, first = lab.receive(refused=True)
        member = refused_receiver(answer)
        # Still not invited: every run asks the Server again, once.
        answer, second = lab.receive(refused=True)
        assert refused_receiver(answer) == member
        assert len(first) == len(second) == 1 and first != second
        assert member not in lab.members()

        lab.invite(member)
        ready, third = lab.receive()
        assert ready["receiver_member_id"] == member and ready["room_id"] == lab.room
        assert len(third) == 1 and third[0] not in first + second
        assert lab.members().count(member) == 1
        # A run that succeeded can be repeated, with the same result.
        assert lab.receive()[0] == ready
        assert lab.members().count(member) == 1


@pytest.mark.parametrize("arrived", [False, True], ids=["request-lost", "answer-lost"])
def test_a_receiver_join_with_an_unknown_outcome_is_repeated_and_not_replaced(arrived):
    """After a refusal and an invitation, the second request is the one in doubt (#1001)."""
    with short_socket_dir() as root, private_room(root) as lab:
        answer, refused = lab.receive(refused=True)
        member = refused_receiver(answer)
        lab.invite(member)

        with (
            ThreadPoolExecutor(1) as pool,
            lab.relay.pause_exchange(COMMANDS, "POST", before=not arrived, drop=True) as pause,
        ):
            run = pool.submit(lab.receive, refused=True)
            assert pause.reached.wait(20), "the second join was never sent"
            lab.relay.online.clear()  # nothing of this run gets through any more
            pause.release.set()
            answer, _ = run.result(30)
        assert f"Receiver {member} could not join" in answer
        assert "(forbidden)" not in answer, "an unknown outcome was reported as a refusal"
        assert (member in lab.members()) is arrived

        lab.relay.online.set()
        deadline = time.monotonic() + 30
        while True:
            try:
                ready, _ = lab.receive()
                break
            except AssertionError:  # the Client is still connecting again
                assert time.monotonic() < deadline
                time.sleep(0.5)
        assert ready["receiver_member_id"] == member
        assert lab.members().count(member) == 1
        assert pause.kind == "join_room" and pause.operation_id not in refused
        assert set(lab.joins()) - set(refused) == {pause.operation_id}, "the request in doubt was replaced"


def test_a_lost_receiver_join_that_is_then_refused_does_not_block_the_next_one():
    """Never invited, the first join is lost and its repeat refused. That ends it for good as
    unknown, and after the invitation the owner still has to get in with the same command (#1001)."""
    with short_socket_dir() as root, private_room(root) as lab:
        with (
            ThreadPoolExecutor(1) as pool,
            lab.relay.pause_exchange(COMMANDS, "POST", before=True, drop=True) as pause,
        ):
            run = pool.submit(lab.receive, refused=True)
            assert pause.reached.wait(20), "the first join was never sent"
            lab.relay.online.clear()
            pause.release.set()
            answer, _ = run.result(30)
        found = re.search(r"Receiver (\S+) could not join", answer)
        assert found and lab.joins() == [], answer
        member = found[1]

        lab.relay.online.set()
        deadline = time.monotonic() + 30
        while not lab.joins():  # by this command, or by the Client itself once it is connected
            assert time.monotonic() < deadline, "the lost join was never repeated"
            lab.receive(refused=True)
            time.sleep(0.5)
        assert lab.joins()[0] == pause.operation_id, "the join in doubt was replaced"
        # Whoever repeated it, this run has seen how it ended.
        ended, _ = lab.receive(refused=True)
        before = lab.joins()

        lab.invite(member)
        ready, sent = lab.receive()
        assert ready["receiver_member_id"] == member
        assert len(sent) == 1 and sent[0] not in before
        assert lab.members().count(member) == 1
        assert lab.receive()[0] == ready
        assert lab.members().count(member) == 1
        assert "room admission" in ended and "again" in ended, "the owner wasn't told what to do"
