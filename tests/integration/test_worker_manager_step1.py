"""Workers inside the one normal Client, step 1 (#993; docs/modules/managed-workers.md,
"Workers inside the one normal Client").

Step 1 says: the worker manager exists in every Client and starts nothing without a
permission. Permissions are step 2, so the use cases step 1 can prove alone are the ones
that start no worker: a normally started Client stays the same process and starts no second
Client; a member joining or leaving a room changes nothing; and a task that today would
launch a worker starts nothing, because there is no permission. The rows that need a
permission, the names of the three refusals, and an operation that shows the manager itself
wait for step 2 and for the answers on pull request 1000.

The harness is the isolated Client and Server of test_worker_client_loss. Its fixture ends
with ``workers authorize``, which today stops the running Client so that the owner starts it
again with the policy; the tests here then start the owner's normal Client, ``serve --config``
without any worker option, and wait for its socket. A second Client on the same profile is
refused by design, which is the rule behind #993. The harness is POSIX-only, as the
fixture's stand-in harness is.
"""

from __future__ import annotations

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


def assert_nothing_started(home):
    assert turns(home) == 0, "a turn ran"
    assert not (home / "cli").exists() and not (home / "child").exists(), "a worker process was recorded"


def test_a_normal_client_stays_one_process_and_starts_nothing_for_a_spawn_task(lab):
    """A normally started Client gets a task that would launch a worker today. Without a
    permission nothing starts; the Client's process number stays the same; nobody answers in
    the room; the task stays open."""
    home = lab.root / "dsh"
    with normal_client(lab, "normal") as (proc, log):
        pid = proc.pid
        task = lab.create("dsh")
        time.sleep(3)  # nothing is expected; the wait only gives a wrong start time to show
        assert proc.poll() is None and proc.pid == pid  # the Client's process number stays
        assert_nothing_started(home)
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
        assert not [m for m in messages(lab) if m["sender_member_id"] != lab.leader], "somebody answered"
        assert "Traceback" not in log.read_text()
    assert_nothing_started(home)


def test_a_member_leaving_and_joining_changes_nothing(lab):
    """A member joins or leaves a room: the worker manager is neither created, ended nor
    restarted. Visible in step 1: the Client stays the same process and nothing starts."""
    home = lab.root / "dsh"
    with normal_client(lab, "normal") as (proc, _):
        pid = proc.pid
        lab.call("leave_room", client_request_id="leave-1")
        lab.call("join_room", client_request_id="join-1")
        lab.call("ack_board", version=lab.call("get_board")["version"])
        assert proc.poll() is None and proc.pid == pid
        assert_nothing_started(home)


def test_no_permission_means_no_start(lab):
    """No permission: nothing starts for a task that asks for a worker. Which of the three
    refusals this is cannot be asserted until the contract names it (pull request 1000)."""
    home = lab.root / "dsh"
    with normal_client(lab, "normal") as (proc, log):
        lab.create("dsh")
        time.sleep(3)
        assert_nothing_started(home)
        assert proc.poll() is None
        assert "Traceback" not in log.read_text()
