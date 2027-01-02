"""Background worker turns: another policy of the installation, and a keeper that never reports.

docs/modules/managed-workers.md, "The second check, when a Client starts again", "Who may
receive an interruption notice", "What the lead sees" and "The start of a turn". Issue 1020,
package 5: F37 with its limits, F22, F23 and F4. The Server, the Client and the journal are
real; only the native CLI and the silent keeper are stand-ins.
"""

import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress

import pytest
from teamup_client.ipc import call
from test_worker_client_loss import (
    alive,
    client,
    held,
    journal,
    kill_client,
    lab,  # noqa: F401 - the fixture
    messages,
    process_field,
    turns,
    wait_until,
)

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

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


def lead_call(lab, method, **params):  # noqa: F811
    """The lead's own session, in any room."""
    return asyncio.run(call(lab.dev.socket_path, lab.dev.binding_key, method, params))


def authorize_for(lab, room, lead, allowed=("dsh",)):  # noqa: F811
    """Replace the loaded grant by one for this installation and workspace, in another room
    or under another lead."""
    subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "authorize",
         "--config", lab.dev.config_path, "--install", "workers", "--lead", *lead,
         "--room", room, "--workspace", lab.root / "workspace", "--quota", str(len(allowed)),
         "--homes", lab.root, "--allow", *allowed, "--output", lab.policy],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(lab.root / "bin")},
                        home=lab.dev.config_path.parent),
        stdout=subprocess.DEVNULL, timeout=30, check=True,
    )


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


def another_room(lab):  # noqa: F811
    """A real second room of the same lead, with its Board acknowledged, and the grant for it."""
    lab.dev.socket_path.unlink(missing_ok=True)
    with lab.dev.daemon():
        room = lead_call(lab, "create_room", name="Other workers", visibility="public",
                         rules="Review only.")["room_id"]
        board = lead_call(lab, "get_board", room_id=room)
        lead_call(lab, "ack_board", room_id=room, version=board["version"])
        lab.policy.unlink()
        authorize_for(lab, room, ("desktop", "test-agent"))
    return room


def another_lead(lab, room):  # noqa: F811
    """A real second member of the same account, with a session of its own, in the room, and
    the grant that names it as the lead."""
    config = json.loads(lab.dev.config_path.read_text())
    key = secrets.token_urlsafe(32)
    config["bindings"].append({
        "harness_instance_id": "second", "session_key": "lead2", "binding_key": key,
        "member_token": secrets.token_urlsafe(32), "harness": "codex",
    })
    lab.dev.config_path.write_text(json.dumps(config))
    lab.dev.socket_path.unlink(missing_ok=True)
    with lab.dev.daemon():
        asyncio.run(call(lab.dev.socket_path, key, "register", {
            "name": "Second Lead", "description": "Stands in for the lead in this test."}))
        asyncio.run(call(lab.dev.socket_path, key, "join_room", {
            "room_id": room, "client_request_id": "join-second-lead"}))
        board = asyncio.run(call(lab.dev.socket_path, key, "get_board", {"room_id": room}))
        asyncio.run(call(lab.dev.socket_path, key, "ack_board", {
            "room_id": room, "version": board["version"]}))
        lab.policy.unlink()
        authorize_for(lab, room, ("second", "lead2"))


@pytest.mark.parametrize("case", ["another installation", "another room", "another lead",
                                  "no ids under the same policy"])
def test_an_entry_that_is_not_this_policy_s_origin_gets_no_notice(lab, case):  # noqa: F811
    """F37: "If any ID is missing or differs, the Client sends nothing. It never infers the
    origin from a matching digest or fills in missing IDs from today's policy." The process
    proof applies to every entry, so the leftover group is still stopped. The other room and
    the other lead are real: a message to the entry's own room or lead would be seen."""
    home = lab.root / "dsh"
    task = leftover_group(lab, home)
    rooms = [task["room_id"]]
    if case == "another room":
        rooms.append(another_room(lab))
    elif case == "another lead":
        another_lead(lab, task["room_id"])
    elif case == "another installation":
        second_policy(lab)
    with journal(lab) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(launches)")}
        if case == "no ids under the same policy" and {"install_id", "room_id", "lead_id"} <= columns:
            # A record like one written by a Client that kept no IDs, under the policy
            # that is loaded.
            db.execute("UPDATE launches SET install_id=NULL, room_id=NULL, lead_id=NULL "
                       "WHERE task=?", (task["task_id"],))
        elif case == "another installation" and {"install_id", "room_id", "lead_id"} <= columns:
            db.execute("UPDATE launches SET install_id=? WHERE task=?",
                       ("another-installation", task["task_id"]))
    with client(lab, "after"):
        log = lab.root / "after.log"
        wait_until(lambda: '"leftover_stopped"' in log.read_text())
        assert not alive(home / "cli") and not alive(home / "child")
        # Nothing follows in the time in which a notice goes out, in either room.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            for room in rooms:
                assert not lead_call(lab, "read_messages", room_id=room, limit=100)["messages"], (
                    "the lead was told about an entry of another origin")
            time.sleep(0.02)
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"


# --- a save that succeeds after the gate is gone ------------------------------------------------

_HOLD_GATE = """
    CREATE TRIGGER hold_gate BEFORE UPDATE OF pid ON launches WHEN NEW.pid IS NOT NULL
    BEGIN
        SELECT pause_identity(NEW.pid, NEW.pgid, NEW.started);
    END;
"""


def assert_the_turn_was_not_started(lab, home, task, pid):  # noqa: F811
    """What the Client shows after a save that came too late for its gate."""
    log = lab.root / "late.log"
    wait_until(lambda: '"blocked"' in log.read_text())
    lines = [line for line in log.read_text().splitlines() if '"blocked"' in line]
    assert len(lines) == 1, lines
    entry = json.loads(lines[0])
    assert entry["task_number"] == task["task_number"]
    # "That line contains the fixed text `Worker turn was not started` and no private
    # details."
    assert "Worker turn was not started" in lines[0], lines[0]
    # One redacted line: no path, no process number, no key.
    assert str(lab.root) not in lines[0] and str(pid) not in lines[0]
    assert lab.dev.binding_key not in lines[0]
    # The CLI never ran, and the record of a process that never started is cleared.
    assert turns(home) == 0 and not (home / "cli").exists() and not (home / "child").exists()
    wait_until(lambda: recorded(lab, task) == (None, None, None))
    # As for a failed write: no reply, no notice, and the task stays open.
    assert not messages(lab)
    assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"


def test_a_save_that_succeeds_after_the_gate_and_its_keeper_ended_fails_the_turn(lab):  # noqa: F811
    """F22 and F23: "The journal write succeeds after the gate's 2 seconds have elapsed".
    The gate does not wait longer and its keeper ends with it; the save then completes."""
    from teamup_harnesses.keeper import ended

    home = lab.root / "dsh"
    (home / "hold").write_text("1")
    with client(lab, "late", checkpoint=True) as proc:
        with journal(lab) as db:
            db.executescript(_HOLD_GATE)
        task = lab.create("dsh")
        try:
            wait_until(lambda: (lab.root / "writing").exists())
            pid, group, started = json.loads((lab.root / "identity").read_text())
            assert pid == group == os.getpgid(pid) and started not in ("", "None")
            keeper = int(process_field(lab, pid, "ppid"))
            # The gate's two seconds begin when its own program runs, not when its number
            # is reported, so the test waits for the end itself.
            wait_until(lambda: ended(keeper))
            assert turns(home) == 0
            (lab.root / "continue").touch()
            assert_the_turn_was_not_started(lab, home, task, pid)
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


def test_a_save_that_succeeds_after_the_gate_ended_and_before_its_keeper_noticed(lab):  # noqa: F811
    """F22 and F23, the other moment: the gate has ended by itself, but its keeper has not
    noticed yet, so a "go" could still be written. None goes out, and the turn fails as one
    that was not started."""
    from teamup_harnesses.keeper import ended

    home = lab.root / "dsh"
    (home / "hold").write_text("1")
    with client(lab, "late", checkpoint=True) as proc:
        with journal(lab) as db:
            db.executescript(_HOLD_GATE)
        task = lab.create("dsh")
        keeper = None
        try:
            wait_until(lambda: (lab.root / "writing").exists())
            pid, _group, _started = json.loads((lab.root / "identity").read_text())
            keeper = int(process_field(lab, pid, "ppid"))
            os.kill(keeper, signal.SIGSTOP)  # The keeper cannot notice that its gate ends.
            wait_until(lambda: ended(pid))
            assert turns(home) == 0
            (lab.root / "continue").touch()
            time.sleep(0.5)  # The Client has had its chance to write "go".
            os.kill(keeper, signal.SIGCONT)
            assert_the_turn_was_not_started(lab, home, task, pid)
            assert proc.poll() is None
        finally:
            (lab.root / "continue").touch()
            if keeper is not None:
                with suppress(ProcessLookupError):
                    os.kill(keeper, signal.SIGCONT)
            with journal(lab) as db:
                db.execute("DROP TRIGGER IF EXISTS hold_gate")


@pytest.mark.parametrize("keeper_stopped", [False, True], ids=["keeper ended", "keeper has not noticed"])
def test_a_late_save_fails_the_turn_as_not_started(tmp_path, monkeypatch, keeper_stopped):
    """F22 and F23 at the turn itself: "The turn fails with `Worker turn was not started`
    instead of `BrokenPipeError`". The save completes only after the gate has ended by
    itself: once its keeper has ended too, or while the keeper is stopped and cannot notice."""
    from teamup_harnesses import workers
    from teamup_harnesses.keeper import ended

    async def run():
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec
        keepers = []
        records = []

        async def tracked(factory, *args, **kwargs):
            child, protocol = await spawn(factory, *args, **kwargs)
            keepers.append(child)
            return child, protocol

        def record(pid, pgid, started):
            keeper = keepers[0].get_pid()
            if keeper_stopped:
                os.kill(keeper, signal.SIGSTOP)
            deadline = time.monotonic() + 8
            while not ended(pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ended(pid), "the gate did not end by itself"
            if not keeper_stopped:
                while not ended(keeper) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert ended(keeper), "the keeper did not end with its gate"
            records.append((pid, pgid, started))
            return True

        monkeypatch.setattr(loop, "subprocess_exec", tracked)
        turn = asyncio.create_task(workers.run_turn(
            "dsh", tmp_path / "unused", tmp_path, tmp_path, "probe", "original", record=record,
        ))
        try:
            if keeper_stopped:
                async with asyncio.timeout(15):
                    while not records:
                        await asyncio.sleep(0.01)
                await asyncio.sleep(0.5)  # The Client has had its chance to write "go".
                os.kill(keepers[0].get_pid(), signal.SIGCONT)
            with pytest.raises(ValueError, match="Worker turn was not started"):
                await asyncio.wait_for(turn, 15)
        finally:
            if keepers and keepers[0].get_returncode() is None:
                with suppress(ProcessLookupError):
                    os.kill(keepers[0].get_pid(), signal.SIGCONT)
            await asyncio.gather(turn, return_exceptions=True)
        assert records, "the save never began"

    asyncio.run(run())


def test_a_go_that_can_no_longer_be_written_fails_the_turn_as_not_started(tmp_path, monkeypatch):
    """"If writing "go" fails because the gate has already ended, the same outcome and stderr
    text apply." The gate ends between the Client's last look and its write."""
    from teamup_harnesses import workers

    write, tried = os.write, []

    def broken(fd, data):
        if data != b"g":
            return write(fd, data)
        tried.append(fd)
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(os, "write", broken)
    with pytest.raises(ValueError, match="Worker turn was not started"):
        asyncio.run(asyncio.wait_for(workers.run_turn(
            "dsh", tmp_path / "unused", tmp_path, tmp_path, "probe", "original",
            record=lambda *identity: True,
        ), 15))
    assert tried, "no go was written"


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
