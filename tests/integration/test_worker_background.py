"""Background worker turns: another policy of the installation, and a keeper that never reports.

docs/modules/managed-workers.md, "The second check, when a Client starts again", "Who may
receive an interruption notice", "What the lead sees" and "The start of a turn". Issue 1020,
package 5: F37 with its limits, F22, F23 and F4. The Server, the Client and the journal are
real; only the native CLI and the silent keeper are stand-ins.
"""

import asyncio
import json
import os
import signal
import sys
import threading
import time
import uuid

import pytest
from test_worker_client_loss import (
    alive,
    client,
    held,
    journal,
    kill_client,
    lab,  # noqa: F401 - the fixture
    messages,
    turns,
    wait_until,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def recorded(lab, task):  # noqa: F811
    """The process record of a task in the journal."""
    with journal(lab) as db:
        return db.execute("SELECT pid, pgid, started FROM launches WHERE task=?",
                          (task["task_id"],)).fetchone()


def test_the_next_client_of_the_installation_tells_the_lead_about_another_policy(lab):  # noqa: F811
    """F37: "The next Client of the same installation that finds the interrupted turn in its
    journal tells the lead in the room, as the worker's member." The installation is the same
    under a second policy, so the grant differs while the room, the lead and the workspace
    stay."""
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        kill_client(proc, [home])
    first = lab.policy.read_bytes()
    # The killed Client left its socket file behind. Without removing it, the
    # readiness check of the next daemon sees a socket that nobody listens on.
    lab.dev.socket_path.unlink(missing_ok=True)
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["dsh", "codex"])
    assert lab.policy.read_bytes() != first, "the second grant is the first one again"

    with client(lab, "after"):
        log = lab.root / "after.log"
        # The second check covers every entry, also one of another policy.
        wait_until(lambda: '"leftover_unproven"' in log.read_text())
        assert not alive(home / "cli") and not alive(home / "child")
        deadline = time.monotonic() + 10
        while not messages(lab):
            assert time.monotonic() < deadline, "the next Client of the installation did not tell the lead"
            time.sleep(0.01)
        result, = messages(lab)
        worker, = lab.call("get_task", task_id=task["task_id"])["participant_member_ids"]
        assert result["sender_member_id"] == worker
        assert result["client_message_id"] == f"worker-{task['task_id']}"
        assert result["mention_member_id"] == lab.leader
        assert result["text"] == (
            f"TeamUp · the worker for task #{task['task_number']} was interrupted when its Client "
            "stopped. This answer will not come."
        )
        # The reported turn is settled, so no later Client reports it again.
        wait_until(lambda: recorded(lab, task) == (None, None, None))
    # "Once the Client settles the interruption in the journal, starting it again sends
    # no second notice." The next Client is ready, and nothing follows in the time in
    # which a notice goes out.
    lab.dev.socket_path.unlink(missing_ok=True)
    with client(lab, "again"):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            assert [m["client_message_id"] for m in messages(lab)] == [f"worker-{task['task_id']}"]
            time.sleep(0.02)


# --- the limits of the notice -------------------------------------------------------------------


def leftover_group(lab, home):  # noqa: F811
    """A turn whose Client and keeper are both lost, with the CLI's group still running."""
    (home / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        keeper = held(home)
        # Lose both supervisors before either can clean up.
        os.kill(keeper, signal.SIGSTOP)
        try:
            proc.kill()
            proc.wait(timeout=2)
        finally:
            os.kill(keeper, signal.SIGKILL)
    assert alive(home / "cli") and alive(home / "child")
    return task


def second_policy(lab):  # noqa: F811
    """A second grant for the same installation, room, lead and workspace, with another quota."""
    first = lab.policy.read_bytes()
    # The killed Client left its socket file behind. Without removing it, the readiness
    # check of the next daemon sees a socket that nobody listens on.
    lab.dev.socket_path.unlink(missing_ok=True)
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["dsh", "codex"])
    assert lab.policy.read_bytes() != first, "the second grant is the first one again"


@pytest.mark.parametrize("case", ["another installation", "another room", "another lead",
                                  "no ids under the same policy"])
def test_an_entry_that_is_not_this_policy_s_origin_gets_no_notice(lab, case):  # noqa: F811
    """F37: "If any ID is missing or differs, the Client sends nothing. It never infers the
    origin from a matching digest or fills in missing IDs from today's policy." The process
    proof applies to every entry, so the leftover group is still stopped."""
    home = lab.root / "dsh"
    task = leftover_group(lab, home)
    if case != "no ids under the same policy":
        second_policy(lab)
    with journal(lab) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(launches)")}
        if case == "no ids under the same policy":
            # A record like one written by a Client that kept no IDs, under the policy
            # that is loaded.
            if {"install_id", "room_id", "lead_id"} <= columns:
                db.execute("UPDATE launches SET install_id=NULL, room_id=NULL, lead_id=NULL "
                           "WHERE task=?", (task["task_id"],))
        elif {"install_id", "room_id", "lead_id"} <= columns:
            # The same installation, room and lead as the loaded policy, except for one.
            column, other = {
                "another installation": ("install_id", "another-installation"),
                "another room": ("room_id", str(uuid.uuid4())),
                "another lead": ("lead_id", str(uuid.uuid4())),
            }[case]
            db.execute(f"UPDATE launches SET {column}=? WHERE task=?", (other, task["task_id"]))
    with client(lab, "after"):
        log = lab.root / "after.log"
        wait_until(lambda: '"leftover_stopped"' in log.read_text())
        assert not alive(home / "cli") and not alive(home / "child")
        # Nothing follows in the time in which a notice goes out.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            assert not messages(lab), "the lead was told about an entry of another origin"
            time.sleep(0.02)
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"


# --- a save that succeeds after the gate is gone ------------------------------------------------


def test_a_save_that_succeeds_after_the_gate_fails_the_turn_as_not_started(lab):  # noqa: F811
    """F22 and F23: "The journal write succeeds after the gate's 2 seconds have elapsed".
    The gate does not wait longer, the CLI never runs, and the turn fails with
    `Worker turn was not started` instead of `BrokenPipeError`."""
    home = lab.root / "dsh"
    (home / "hold").write_text("1")
    with client(lab, "late", checkpoint=True) as proc:
        with journal(lab) as db:
            db.executescript("""
                CREATE TRIGGER hold_gate BEFORE UPDATE OF pid ON launches WHEN NEW.pid IS NOT NULL
                BEGIN
                    SELECT pause_identity(NEW.pid, NEW.pgid, NEW.started);
                END;
            """)
        task = lab.create("dsh")
        try:
            wait_until(lambda: (lab.root / "writing").exists())
            reported = time.monotonic()
            pid, group, started = json.loads((lab.root / "identity").read_text())
            assert pid == group == os.getpgid(pid) and started not in ("", "None")
            # The gate's two seconds are fixed by the contract, and nothing reports its
            # end to the test before the keeper reaps it: the save is held a little
            # longer than they are.
            while time.monotonic() - reported < 2.2:
                time.sleep(0.01)
            assert turns(home) == 0
            (lab.root / "continue").touch()
            log = lab.root / "late.log"
            wait_until(lambda: '"blocked"' in log.read_text())
            lines = [line for line in log.read_text().splitlines() if '"blocked"' in line]
            assert len(lines) == 1, lines
            entry = json.loads(lines[0])
            assert entry["task_number"] == task["task_number"]
            assert "not started" in entry["reason"].lower(), entry
            # One redacted line: no path, no process number, no key.
            assert str(lab.root) not in lines[0] and str(pid) not in lines[0]
            assert lab.dev.binding_key not in lines[0]
            # The CLI never ran, and the record of a process that never started is cleared.
            assert turns(home) == 0 and not (home / "cli").exists() and not (home / "child").exists()
            wait_until(lambda: recorded(lab, task) == (None, None, None))
            # As for a failed write: no reply, no notice, and the task stays open.
            assert not messages(lab)
            assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
            assert proc.poll() is None
        finally:
            (lab.root / "continue").touch()
            with journal(lab) as db:
                db.execute("DROP TRIGGER IF EXISTS hold_gate")
    # The launch counts: a second one for the same policy is refused.
    with client(lab, "again"):
        lab.create("dsh")
        wait_until(lambda: '"duplicate_or_quota"' in (lab.root / "again.log").read_text())
        assert turns(home) == 0


def test_a_keeper_that_never_reports_leaves_no_reader_behind(tmp_path, monkeypatch):
    """F4: after the wait for the keeper's report times out, `report_r` is closed while a
    thread is still blocked in its read. Once the turn has ended, that thread must have
    finished: on macOS the close wakes it, on Linux only the end of the keeper's group does.
    """
    from teamup_harnesses import workers

    async def run():
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec
        keepers = []
        records = []
        reading = threading.Event()
        finished = threading.Event()
        read_line = workers._read_line

        def tracked(fd):
            reading.set()
            try:
                return read_line(fd)
            finally:
                finished.set()

        async def silent_keeper(factory, program, *args, **kwargs):
            assert "teamup_harnesses.keeper" in args
            # Hold the real report descriptor open and never write to it. The sleep is a
            # final backstop, longer than the ten-second deadline of the report.
            child, protocol = await spawn(factory, sys.executable, "-c", "import time; time.sleep(18)", **kwargs)
            keepers.append(child)
            return child, protocol

        monkeypatch.setattr(workers, "_read_line", tracked)
        monkeypatch.setattr(loop, "subprocess_exec", silent_keeper)
        turn = asyncio.create_task(workers.run_turn(
            "dsh", tmp_path / "unused", tmp_path, tmp_path, "probe", "original",
            record=lambda *identity: records.append(identity) is None,
        ))
        try:
            done, _ = await asyncio.wait({turn}, timeout=13)
            assert done, "still waiting for the keeper after its ten-second report deadline"
            with pytest.raises(ValueError, match="Worker turn was not started"):
                await turn
            assert reading.is_set() and not records
            async with asyncio.timeout(1):
                while keepers[0].get_returncode() is None:
                    await asyncio.sleep(0.01)
            deadline = time.monotonic() + 5
            while not finished.is_set():
                assert time.monotonic() < deadline, "a thread is still blocked in the report read"
                await asyncio.sleep(0.01)
        finally:
            for child in keepers:
                if child.get_returncode() is None:
                    child.kill()
            await asyncio.gather(turn, return_exceptions=True)

    asyncio.run(run())
