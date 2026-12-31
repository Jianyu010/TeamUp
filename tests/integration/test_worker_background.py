"""Background worker turns: another policy of the installation, and a keeper that never reports.

docs/modules/managed-workers.md, "The second check, when a Client starts again", "What the lead
sees" and "The start of a turn". Issue 1020, package 5: F37 and F4. The Server, the Client and
the journal are real; only the native CLI and the silent keeper are stand-ins.
"""

import asyncio
import os
import sys
import threading
import time

import pytest
from test_worker_client_loss import (
    alive,
    client,
    held,
    journal,
    kill_client,
    lab,  # noqa: F401 - the fixture
    messages,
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
