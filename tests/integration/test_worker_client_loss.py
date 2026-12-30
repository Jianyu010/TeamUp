"""A real Client can die without a finally block. Only temporary native stand-ins run."""

import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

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
from test_managed_workers import harnesses

from tests._env import assert_isolated_drivers, minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

# The normal stand-in has already logged this prompt. Each process owns an
# independent lock. Cleanup asks survivors to exit, never signals a saved PID.
_HOLD = """
import fcntl, time
if (home / "hold").read_text() == str(len(path.read_text().splitlines()) - 1):
    keeper = os.getppid()
    role = "cli" if os.fork() else "child"
    with (home / role).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write(json.dumps([os.getpid(), os.getpgrp(), keeper]))
        lock.flush()
        (home / (role + ".ready")).touch()
        deadline = time.monotonic() + 60
        while home.exists() and not (home / "stop").exists() and time.monotonic() < deadline:
            if role == "cli" and (home / "exit").exists():
                break
            time.sleep(.01)
    os._exit(0)
"""


def alive(path):
    import fcntl

    if not path.exists():
        return False
    with path.open() as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def wait_until(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for worker observation"
        time.sleep(0.01)


def turns(home):
    path = home / "turns"
    return len(path.read_text().splitlines()) - 1 if path.exists() else 0


@contextmanager
def client(lab, name, *, offline=False):
    log = lab.root / (name + ".log")
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            marker = '"waiting"' if offline else '"ready"'
            wait_for_start(lambda: client_is_ready(lab.dev.socket_path) and marker in log.read_text(), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


@pytest.fixture
def lab():
    with short_socket_dir() as root:
        port = available_port()
        dev = Developer(root, "alice", port)
        db = private_data_dir(root) / "server.db"
        seed_accounts(db, dev)
        config = json.loads(dev.config_path.read_text())
        config["bindings"][0]["harness"] = "codex"
        config["installs"] = [{"harness_instance_id": "workers", "binding_key": secrets.token_urlsafe(32)}]
        assert_isolated_drivers(config)
        dev.config_path.write_text(json.dumps(config))
        kinds = harnesses(root)
        program = root / "harness"
        program.write_text(program.read_text().replace("def emit", _HOLD + "\ndef emit"))
        policy = root / "policy.json"
        workspace = root / "workspace"
        workspace.mkdir()

        def lead(method, **params):
            return asyncio.run(call(dev.socket_path, dev.binding_key, method, params))

        def room_call(method, **params):
            return lead(method, room_id=room, **params)

        def create(kind):
            return room_call("create_task", title=f"[spawn:{kind}] Review", description="test task marker",
                             client_task_id=secrets.token_hex(8))

        def authorize(allowed):
            subprocess.run(
                [sys.executable, "-m", "teamup_client.main", "workers", "authorize",
                 "--config", dev.config_path, "--install", "workers", "--lead", "desktop", "test-agent",
                 "--room", room, "--workspace", workspace, "--quota", str(len(allowed)),
                 "--homes", root, "--allow", *allowed, "--output", policy],
                env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(root / "bin")},
                                home=dev.config_path.parent),
                stdout=subprocess.DEVNULL, timeout=30, check=True,
            )

        with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                     root / "server.log") as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with dev.daemon():
                member = lead("register", name="Build Lead", description="Review worker handoffs.")
                room = lead("create_room", name="Workers", visibility="public", rules="Review only.")["room_id"]
                room_call("ack_board", version=room_call("get_board")["version"])
                authorize(["dsh"])
            homes = [root / kind for kind in kinds]
            try:
                yield SimpleNamespace(root=root, dev=dev, policy=policy, create=create, call=room_call,
                                      leader=member["member_id"], authorize=authorize, server=server, db=db, port=port)
            finally:
                for home in homes:
                    (home / "stop").touch()
                wait_until(lambda: not any(alive(h / role) for h in homes for role in ("cli", "child")), 3)


def held(home):
    wait_until(lambda: all((home / (role + ".ready")).exists() for role in ("cli", "child")))
    cli, group, keeper = json.loads((home / "cli").read_text())
    assert cli == group == json.loads((home / "child").read_text())[1]
    assert alive(home / "cli") and alive(home / "child")
    return keeper


def kill_client(proc, homes, *, group=False):
    assert proc.poll() is None and os.getpgid(proc.pid) == proc.pid != os.getpgrp()
    deadline = time.monotonic() + 2
    if group:
        os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.kill()
    assert proc.wait(timeout=2) == -signal.SIGKILL
    assert_groups_stopped(homes, deadline)


def assert_groups_stopped(homes, deadline):
    while True:
        survivors = [(h.name, role) for h in homes for role in ("cli", "child") if alive(h / role)]
        if not survivors:
            return
        assert time.monotonic() < deadline, f"still running after two seconds: {survivors}"
        time.sleep(0.01)


@pytest.mark.parametrize("mode", ["client", "group", "several", "child"])
def test_client_loss_stops_every_turn_without_restart(lab, mode):
    kinds = ["dsh", "codex"] if mode == "several" else ["dsh"]
    if mode == "several":
        with lab.dev.daemon():
            lab.policy.unlink()
            lab.authorize(kinds)
    homes = [lab.root / kind for kind in kinds]
    with client(lab, "receiver") as proc:
        for kind, home in zip(kinds, homes, strict=True):
            (home / "hold").write_text("2")
            lab.create(kind)
        for home in homes:
            held(home)
        if mode == "child":
            # Freeze the Client so its ordinary cleanup cannot win this race.
            os.kill(proc.pid, signal.SIGSTOP)
            (homes[0] / "exit").touch()
            wait_until(lambda: not alive(homes[0] / "cli"))
        kill_client(proc, homes, group=mode == "group")
        assert all(turns(home) == 2 for home in homes)


def messages(lab):
    return lab.call("read_messages", limit=100)["messages"]


def mention(lab, worker, key):
    return lab.call("send_message", client_message_id=key, text="follow-up marker",
                    mention_member_id=worker)


def assert_redacted(log, lab, home):
    lines = [line for line in log.read_text().splitlines() if "interrupt" in line.lower()]
    assert lines, "missing interruption diagnostic"
    for line in lines:
        assert str(lab.root) not in line and lab.dev.binding_key not in line
        assert str(json.loads((home / "cli").read_text())[0]) not in line


@pytest.mark.parametrize("phase", ["probe", "first", "followup", "answered"])
def test_restart_preserves_budget_and_does_not_replay(lab, phase):
    home = lab.root / "dsh"
    expected = {"probe": 1, "first": 2, "followup": 3, "answered": 2}[phase]
    (home / "hold").write_text("0" if phase == "answered" else str(expected))
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        if phase in ("followup", "answered"):
            wait_until(lambda: any("FIRST" in m["text"] for m in messages(lab)))
            original, = messages(lab)
            if phase == "followup":
                mention(lab, original["sender_member_id"], "follow")
        if phase != "answered":
            held(home)
        proc.kill()
        assert proc.wait(timeout=2) == -signal.SIGKILL
    with client(lab, "after"):
        lab.create("dsh")
        log = lab.root / "after.log"
        wait_until(lambda: '"duplicate_or_quota"' in log.read_text())
        assert turns(home) == expected
        row = lab.call("get_task", task_id=task["task_id"])
        assert row["status"] == "open"
        if phase == "probe":
            assert not messages(lab)
            assert_redacted(log, lab, home)
        elif phase == "answered":
            assert [m["message_id"] for m in messages(lab)] == [original["message_id"]]
        else:
            worker, = row["participant_member_ids"]
            results = [m for m in messages(lab) if m["sender_member_id"] == worker and "FIRST" not in m["text"]]
            assert len(results) == 1, "expected one interruption message"
            result, = results
            assert result["text"] == (
                f"TeamUp · the worker for task #{task['task_number']} was interrupted when its Client "
                "stopped. This answer will not come."
            )
            assert result["mention_member_id"] == lab.leader
            if phase == "first":
                assert result["client_message_id"] == f"worker-{task['task_id']}"
            else:
                assert result["client_message_id"].startswith("wake-")
                mention(lab, worker, "next")
                wait_until(lambda: any("SECOND" in m["text"] for m in messages(lab)))
                assert turns(home) == expected + 1
        assert not alive(home / "cli") and not alive(home / "child")


def test_keeper_loss_after_cli_start_fails_the_turn(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "keeper") as proc:
        lab.create("dsh")
        keeper = held(home)
        assert keeper != proc.pid, "CLI still belongs directly to the Client"
        assert proc.poll() is None
        parent = subprocess.check_output(["/bin/ps", "-o", "ppid=", "-p", str(keeper)], text=True,
                                     env=minimal_env(home=lab.root))
        assert int(parent) == proc.pid and alive(home / "cli")
        deadline = time.monotonic() + 2
        os.kill(keeper, signal.SIGKILL)
        assert_groups_stopped([home], deadline)
        wait_until(lambda: '"blocked"' in (lab.root / "keeper.log").read_text())
        assert proc.poll() is None and turns(home) == 2 and not messages(lab)


def test_restart_retries_interruption_when_server_returns(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        proc.kill()
        proc.wait(timeout=2)
    lab.server.terminate()
    lab.server.wait(timeout=5)
    with client(lab, "offline", offline=True), process(
        "teamup_server.main", "server/src", ["--db", lab.db, "--port", lab.port], lab.root / "again.log",
    ) as server:
        wait_for_start(lambda: tcp_is_ready(lab.port), server)
        wait_until(lambda: '"ready"' in (lab.root / "offline.log").read_text())
        wait_until(lambda: messages(lab), 8)
        result, = messages(lab)
        assert result["client_message_id"] == f"worker-{task['task_id']}"
        assert "was interrupted" in result["text"]
        assert turns(home) == 2


def test_second_client_cannot_stop_a_supervised_worker(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "owner") as proc:
        lab.create("dsh")
        held(home)
        other = subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert other.returncode != 0 and "already in use" in other.stderr
        assert proc.poll() is None and alive(home / "cli") and alive(home / "child")
        assert turns(home) == 2


def test_older_journal_still_accepts_new_work(lab):
    import sqlite3
    from contextlib import closing

    # The two original tables, before any process identity was recorded.
    path = lab.dev.socket_path.with_name(lab.dev.socket_path.name + ".workers.sqlite3")
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE launches (
                task TEXT PRIMARY KEY, grant_id TEXT NOT NULL, number INTEGER,
                kind TEXT, session TEXT UNIQUE, member TEXT, epoch INTEGER, state TEXT
            );
            CREATE TABLE replies (task TEXT, event INTEGER, state TEXT, PRIMARY KEY(task, event));
            INSERT INTO launches(task, grant_id, number, kind, state)
            VALUES ('past', 'old-policy', 19, 'dsh', 'starting');
        """)
    home = lab.root / "dsh"
    (home / "hold").write_text("0")
    with client(lab, "upgrade"):
        task = lab.create("dsh")
        wait_until(lambda: messages(lab))
        result, = messages(lab)
        assert result["client_message_id"] == f"worker-{task['task_id']}"
        assert "FIRST" in result["text"] and turns(home) == 2
