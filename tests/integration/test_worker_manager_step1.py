"""Workers inside the one normal Client, step 1 (#993; docs/modules/managed-workers.md at
3f350fe159a6c01a95f0d2a0497a9b2873cf9c20 merged into experimental
772d5ebb88f93b8ffd026eec2174ba7142b023f4, "Workers inside the one normal Client (#993)").

The rows the contract marks as step 1 in "Simple use cases for #993", through public
interfaces with a real isolated Client and Server:

1. "A normally started Client, without the option": the manager exists; ``manager_id`` is new
   at this start and stays the same until the Client ends; ``teamup-client workers status``
   shows it ("Seeing the manager").
2. "The same Client, with no permission": no process, no thread, no timer and no file;
   ``<socket>.workers.sqlite3`` does not exist; nothing new is said in a room ("Next to
   nothing").
3. "A member joins or leaves a room": the worker manager is not created, ended or restarted,
   and ``manager_id`` stays the same (rule 1 of "The three parts and what each one owns").
4. "Native Windows": no journal file, no permission record and no process; the status works
   and says that the platform is not supported. That row needs a native Windows run and is in
   test_worker_manager_step1_windows.py.

"No thread and no timer" of row 2 cannot be seen from outside a Client process, so nothing
here asserts them; the process, the file and the room are seen.

The harness is the isolated Client and Server of test_worker_client_loss. Its fixture runs a
Client only around ``workers authorize`` and stops it when that block ends; the tests here then
start the owner's normal Client, ``serve --config`` without any worker option, and wait for its
socket. The harness is POSIX-only, as the fixture's stand-in harness is.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest
from test_worker_client_loss import client_is_ready, messages, turns, wait_until
from test_worker_client_loss import lab as _lab_fixture

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture  # the isolated Client and Server fixture this module runs on
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker harness")
STATUS_KEYS = {"manager", "manager_id", "platform", "supported", "running_turns"}
# Pull request 1005, "Recovery endings in owner status": the same command also answers these two
# when finished-answer recovery lands, before or after step 1, and neither change removes the
# other's fields. No other field belongs to step 1; "permissions" comes with step 2.
RECOVERY_KEYS = {"endings", "endings_total"}


@contextmanager
def normal_client(lab, name):
    """The owner's normal Client on the fixture's profile: no worker policy, no worker option."""
    log = lab.root / f"{name}.log"
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_until(lambda: client_is_ready(lab.dev.socket_path))
            yield child, log
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def workers_status(lab) -> dict:
    """The owner's read-only status, as the command line answers it."""
    result = subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "status", "--config", lab.dev.config_path],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    assert STATUS_KEYS <= set(answer) <= STATUS_KEYS | RECOVERY_KEYS, answer
    return answer


def assert_nothing_started(lab):
    home = lab.root / "dsh"
    assert turns(home) == 0, "a turn ran"
    assert not (home / "cli").exists() and not (home / "child").exists(), "a worker process was recorded"
    assert workers_status(lab)["running_turns"] == 0


def test_a_normal_client_has_a_manager_whose_id_lives_as_long_as_the_client(lab):
    """Row 1 and "Seeing the manager": the manager exists in a Client started without the
    option; its id is new at this start, survives a task that would launch a worker, and is new
    again after a restart."""
    with normal_client(lab, "first") as (_proc, log):
        first = workers_status(lab)
        assert first["manager"] is True and first["manager_id"]
        assert first["platform"] == sys.platform and first["supported"] is True
        task = lab.create("dsh")
        time.sleep(2)
        assert workers_status(lab)["manager_id"] == first["manager_id"]
        assert_nothing_started(lab)
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
        assert "Traceback" not in log.read_text()
    with normal_client(lab, "second") as (_proc, _):
        again = workers_status(lab)
        assert again["manager"] is True
        assert again["manager_id"] != first["manager_id"], "the id survived a restart of the Client"


def test_without_a_permission_the_manager_starts_nothing_and_says_nothing(lab):
    """Row 2 and "Next to nothing": no permission: no process, no journal file, nothing new in
    the room."""
    # "<socket>.workers.sqlite3 next to the Client's socket": the socket's own name plus the
    # suffix, which is how the Client names the file (client/shared/src/teamup_client/_workers.py).
    journal = lab.dev.socket_path.with_name(lab.dev.socket_path.name + ".workers.sqlite3")
    with normal_client(lab, "normal") as (_proc, log):
        said_before = [m["message_id"] for m in messages(lab)]
        lab.create("dsh")
        time.sleep(2)
        assert_nothing_started(lab)
        assert not journal.exists(), "the worker journal appeared without a start"
        assert [m["message_id"] for m in messages(lab)] == said_before, "something new was said in the room"
        assert "Traceback" not in log.read_text()


def test_a_member_leaving_and_joining_keeps_the_same_manager(lab):
    """Row 3 and rule 1 of "The three parts and what each one owns": a member joins or leaves a
    room: the manager is not created, ended or restarted."""
    with normal_client(lab, "normal") as (_proc, _):
        before = workers_status(lab)["manager_id"]
        lab.call("leave_room", client_request_id="leave-1")
        lab.call("join_room", client_request_id="join-1")
        lab.call("ack_board", version=lab.call("get_board")["version"])
        assert workers_status(lab)["manager_id"] == before
        assert_nothing_started(lab)
