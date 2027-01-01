"""Row 2 of step 1 of workers inside the one normal Client (#993), on the POSIX worker harness.

docs/modules/managed-workers.md at 3f350fe159a6c01a95f0d2a0497a9b2873cf9c20 merged into
experimental 772d5ebb88f93b8ffd026eec2174ba7142b023f4, "Simple use cases for #993", row 2 of
step 1: "The same Client, with no permission | no process, no thread, no timer and no file;
`<socket>.workers.sqlite3` does not exist; nothing new is said in a room" ("Next to nothing").

"No process" is seen through the stand-in harness of test_worker_client_loss: its turn log and
the lock files its CLI and its child write when they run. That harness is POSIX-only, so this
row runs on POSIX only, and .github/ci/policy.json says so for native Windows. "No thread and no
timer" cannot be seen from outside a Client process, and nothing here asserts them.

Rows 1 and 3 need only a normally started Client and are in test_worker_manager_step1.py; row 4
is native Windows and is in test_worker_manager_step1_windows.py.

The harness is the isolated Client and Server of test_worker_client_loss. Its fixture runs a
Client only around ``workers authorize`` and stops it when that block ends; the test here then
starts the owner's normal Client, ``serve --config`` without any worker option, and waits for its
socket.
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
