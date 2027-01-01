"""Workers inside the one normal Client, step 1 (#993; docs/modules/managed-workers.md at
3f350fe159a6c01a95f0d2a0497a9b2873cf9c20 merged into experimental
772d5ebb88f93b8ffd026eec2174ba7142b023f4, "Workers inside the one normal Client (#993)").

Rows 1 and 3 of "Simple use cases for #993", through public interfaces with a real isolated
Client and Server. Both need nothing but a normally started Client, so both run on every
platform the Client starts on:

1. "A normally started Client, without the option": the manager exists; ``manager_id`` is new at
   this start and stays the same until the Client ends; ``teamup-client workers status`` shows it
   ("Seeing the manager").
3. "A member joins or leaves a room": the worker manager is not created, ended or restarted,
   and ``manager_id`` stays the same (rule 1 of "The three parts and what each one owns").

Row 2 needs the POSIX worker harness to see that no worker process ran; it is in
test_worker_manager_step1_posix.py. Row 4 is native Windows; it is in
test_worker_manager_step1_windows.py.

Two cases of #1120 ("Bounded waits", and "An older Client that is already running"): a number
that can't be read is never printed as a count of zero. No Client answers on the profile, or a
running older Client doesn't know the operation: the command says so, the older Client stays as
it is, and no second profile is created.

The Client is the owner's normal one, ``serve --config`` without any worker option, started
through ``Developer.daemon`` of test_loop. The room is opened through the owner's interface of
that running Client.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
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

from tests._env import minimal_env, short_socket_dir
from tests._old_release import RELEASES, client_paths, unpack
from tests._source import CLIENT_PYTHONPATH

# "Seeing the manager": the five fields step 1 answers, and no other. "permissions" comes with
# step 2.
STATUS_KEYS = {"manager", "manager_id", "platform", "supported", "running_turns"}


@pytest.fixture
def lab():
    """A real Server and the owner's profile; each test starts its own normal Client."""
    with short_socket_dir() as root:
        port = available_port()
        dev = Developer(root, "alice", port)
        db = private_data_dir(root) / "server.db"
        seed_accounts(db, dev)
        with process("teamup_server.main", "server/src", ["--db", db, "--port", port], root / "server.log") as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            yield SimpleNamespace(root=root, dev=dev, port=port)


def lead(lab, method, **params):
    """One call on the owner interface of the running Client."""
    return asyncio.run(call(lab.dev.socket_path, lab.dev.binding_key, method, params))


def open_room(lab):
    """The lead's room, opened through the running Client."""
    lead(lab, "register", name="Build Lead", description="Step 1 rows")
    room = lead(lab, "create_room", name="Workers", visibility="public", rules="Review only.")["room_id"]
    lead(lab, "ack_board", room_id=room, version=lead(lab, "get_board", room_id=room)["version"])
    return room


def run_workers_status(config_path: Path):
    """The owner's status command as the command line runs it, whatever it answers."""
    return subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "status", "--config", str(config_path)],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=config_path.parent),
        capture_output=True, text=True, timeout=30, check=False,
    )


def assert_no_count(result) -> dict:
    """The command said why it can't answer, and printed no count. Returns what it said."""
    assert result.returncode != 0, f"the command answered: {result.stdout}"
    assert "running_turns" not in result.stdout, result.stdout
    error = json.loads(result.stderr.strip().splitlines()[-1])["error"]
    assert error["message"].strip(), error
    return error


def workers_status(config_path: Path) -> dict:
    """The owner's read-only status, as the command line answers it."""
    result = run_workers_status(config_path)
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    assert set(answer) == STATUS_KEYS, answer
    return answer


def test_a_normal_client_has_a_manager_whose_id_lives_as_long_as_the_client(lab):
    """Row 1 and "Seeing the manager": the manager exists in a Client started without the
    option; its id is new at this start, survives a task that would launch a worker, and is new
    again after a restart."""
    with lab.dev.daemon():
        room = open_room(lab)
        first = workers_status(lab.dev.config_path)
        assert first["manager"] is True and first["manager_id"]
        assert first["platform"] == sys.platform
        # "Platforms": macOS and WSL2 support a managed worker, native Windows does not.
        assert first["supported"] is (sys.platform != "win32")
        task = lead(lab, "create_task", room_id=room, title="[spawn:dsh] Review",
                    description="test task marker", client_task_id="step-1-row-1")
        time.sleep(2)
        later = workers_status(lab.dev.config_path)
        assert later["manager_id"] == first["manager_id"]
        assert later["running_turns"] == 0
        assert lead(lab, "get_task", room_id=room, task_id=task["task_id"])["status"] == "open"
        assert "Traceback" not in lab.dev.log.read_text()
    with lab.dev.daemon():
        again = workers_status(lab.dev.config_path)
        assert again["manager"] is True
        assert again["manager_id"] != first["manager_id"], "the id survived a restart of the Client"


def test_a_member_leaving_and_joining_keeps_the_same_manager(lab):
    """Row 3 and rule 1 of "The three parts and what each one owns": a member joins or leaves a
    room: the manager is not created, ended or restarted."""
    with lab.dev.daemon():
        room = open_room(lab)
        before = workers_status(lab.dev.config_path)["manager_id"]
        lead(lab, "leave_room", room_id=room, client_request_id="leave-1")
        lead(lab, "join_room", room_id=room, client_request_id="join-1")
        lead(lab, "ack_board", room_id=room, version=lead(lab, "get_board", room_id=room)["version"])
        after = workers_status(lab.dev.config_path)
        assert after["manager_id"] == before
        assert after["running_turns"] == 0


def test_a_client_that_does_not_answer_gives_no_count(lab):
    """#1120, "Bounded waits": no Client answers on the profile. The command says so and never
    prints a count of zero."""
    assert_no_count(run_workers_status(lab.dev.config_path))


def test_an_older_client_that_does_not_know_the_status_gives_no_count(lab, tmp_path):
    """#1120, "An older Client that is already running": it doesn't know the operation. The
    command says so and never prints a count of zero; the older Client stays as it is, and no
    second profile is created."""
    older = client_paths(unpack(RELEASES["v0.5.3"], tmp_path / "release"))
    with process(
        "teamup_client.main", "client/shared/src", ["serve", "--config", str(lab.dev.config_path)],
        lab.root / "older.log", home=lab.dev.config_path.parent, prepend=older,
    ) as child:
        wait_for_start(lambda: client_is_ready(lab.dev.socket_path, child), child)
        profiles = len(list(lab.root.rglob("client.json")))
        error = assert_no_count(run_workers_status(lab.dev.config_path))
        assert "update" in error["message"].lower(), error
        assert child.poll() is None, "the older Client was stopped"
        assert len(list(lab.root.rglob("client.json"))) == profiles, "a second profile was created"
