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

Four cases of #1120 are here as well. "Seeing the manager": a Client with --worker-policy and one
running turn answers running_turns 1, and 0 again after the turn; a turn whose process has ended
while its row stays in the journal is not counted; a Client that runs but can't read the number,
because another connection holds its worker journal, says so and shows no count until the lock is
released. "Bounded waits": a Client that takes the connection and never answers gives no count of
zero.

The harness is the isolated Client and Server of test_worker_client_loss. Its fixture runs a
Client only around ``workers authorize`` and stops it when that block ends; the test here then
starts the owner's normal Client, ``serve --config`` without any worker option, and waits for its
socket.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager

import pytest
from test_worker_client_loss import (
    client,
    client_is_ready,
    held,
    kill_client,
    messages,
    turns,
    wait_until,
)
from test_worker_client_loss import lab as _lab_fixture

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture  # the isolated Client and Server fixture this module runs on
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker harness")
# "Seeing the manager": the five fields step 1 answers, and no other. "permissions" comes with
# step 2.
STATUS_KEYS = {"manager", "manager_id", "platform", "supported", "running_turns"}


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


def run_workers_status(lab):
    """The owner's status command as the command line runs it, whatever it answers."""
    return subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "status", "--config", lab.dev.config_path],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
        capture_output=True, text=True, timeout=30, check=False,
    )


def workers_status(lab) -> dict:
    """The owner's read-only status, as the command line answers it."""
    result = run_workers_status(lab)
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    assert set(answer) == STATUS_KEYS, answer
    return answer


def assert_nothing_started(lab):
    home = lab.root / "dsh"
    assert turns(home) == 0, "a turn ran"
    assert not (home / "cli").exists() and not (home / "child").exists(), "a worker process was recorded"
    assert workers_status(lab)["running_turns"] == 0


def test_without_a_permission_the_manager_starts_nothing_and_says_nothing(lab):
    """Row 2 and "Next to nothing": no permission: no process, no journal file, nothing new in
    the room. The profile has no journal before the Client starts."""
    # "<socket>.workers.sqlite3 next to the Client's socket": the socket's own name plus the
    # suffix, which is how the Client names the file (client/shared/src/teamup_client/_workers.py).
    journal = lab.dev.socket_path.with_name(lab.dev.socket_path.name + ".workers.sqlite3")
    assert not journal.exists(), "the profile already has a worker journal"
    with normal_client(lab, "normal") as (_proc, log):
        said_before = [m["message_id"] for m in messages(lab)]
        lab.create("dsh")
        time.sleep(2)
        assert_nothing_started(lab)
        assert not journal.exists(), "the worker journal appeared without a start"
        assert [m["message_id"] for m in messages(lab)] == said_before, "something new was said in the room"
        assert "Traceback" not in log.read_text()


def running_processes(lab) -> int:
    """How many turns the Client's own journal still records a process for."""
    with closing(sqlite3.connect(str(lab.dev.socket_path) + ".workers.sqlite3")) as db:
        return db.execute("SELECT COUNT(*) FROM launches WHERE pid IS NOT NULL").fetchone()[0]


def test_a_running_turn_is_counted_and_the_count_is_zero_again_after_it(lab):
    """#1120, "Seeing the manager": a Client with --worker-policy and one running turn answers
    running_turns 1, and 0 again after the turn."""
    home = lab.root / "dsh"
    (home / "hold").write_text("2")  # the first turn stays inside its harness
    with client(lab, "policy"):
        lab.create("dsh")
        held(home)
        assert running_processes(lab) == 1
        assert workers_status(lab)["running_turns"] == 1, "a running turn was not counted"
        (home / "exit").touch()  # the turn ends
        wait_until(lambda: running_processes(lab) == 0)
        assert workers_status(lab)["running_turns"] == 0, "an ended turn was counted"
        assert "Traceback" not in (lab.root / "policy.log").read_text()


def test_a_client_that_never_answers_gives_no_count(lab):
    """#1120, "Bounded waits": a Client that takes the connection and never answers. The command
    gives up, says so with worker_manager_unavailable, and never prints a count of zero."""
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(lab.dev.socket_path))
    os.chmod(lab.dev.socket_path, 0o600)  # a socket the Client's callers accept as its own
    listener.listen(1)
    try:
        started = time.monotonic()
        result = run_workers_status(lab)
        waited = time.monotonic() - started
    finally:
        listener.close()
    assert result.returncode != 0, f"the command answered: {result.stdout}"
    assert "running_turns" not in result.stdout, result.stdout
    error = json.loads(result.stderr.strip().splitlines()[-1])["error"]
    assert error["code"] == "worker_manager_unavailable", error
    assert waited < 20, f"the command waited {waited:.1f} s"


def test_a_turn_whose_process_has_ended_is_not_counted(lab):
    """#1120, "Seeing the manager": the turn's process has ended while its row stays in the
    journal, because the Client was killed and started again while the Server is away. The
    count is 0."""
    home = lab.root / "dsh"
    (home / "hold").write_text("2")  # the first turn stays inside its harness
    with client(lab, "before") as proc:
        lab.create("dsh")
        held(home)
        assert running_processes(lab) == 1
        kill_client(proc, [home])  # the Client dies; the turn's processes stop with it
    lab.server.terminate()  # the Server is away
    lab.server.wait(timeout=10)
    with client(lab, "after", offline=True):
        assert running_processes(lab) == 1, "the row of the ended turn is gone"
        assert workers_status(lab)["running_turns"] == 0, "a turn whose process has ended was counted"


def test_a_client_that_cannot_read_the_number_gives_no_count_until_it_can(lab):
    """#1120, "Seeing the manager": a Client that runs but can't read the number, because
    another connection holds its worker journal. The command says worker_manager_unavailable
    and shows no count; after the lock is released the number is there again."""
    home = lab.root / "dsh"
    (home / "hold").write_text("2")  # the first turn stays inside its harness
    with client(lab, "policy"):
        lab.create("dsh")
        held(home)
        assert workers_status(lab)["running_turns"] == 1
        journal = str(lab.dev.socket_path) + ".workers.sqlite3"
        with closing(sqlite3.connect(journal, autocommit=True, timeout=10)) as other:
            other.execute("BEGIN EXCLUSIVE")
            try:
                result = run_workers_status(lab)
            finally:
                other.execute("ROLLBACK")
        assert result.returncode != 0, f"the command answered: {result.stdout}"
        assert "running_turns" not in result.stdout, result.stdout
        error = json.loads(result.stderr.strip().splitlines()[-1])["error"]
        assert error["code"] == "worker_manager_unavailable", error
        assert workers_status(lab)["running_turns"] == 1, "the number did not come back"
