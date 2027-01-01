"""The native Windows row of step 1 of workers inside the one normal Client (#993).

docs/modules/managed-workers.md at 3f350fe159a6c01a95f0d2a0497a9b2873cf9c20 merged into
experimental 772d5ebb88f93b8ffd026eec2174ba7142b023f4, "Simple use cases for #993", row 4 of
step 1: "Native Windows | no journal file, no permission record and no process; the status works
and says that the platform is not supported". "Seeing the manager" gives the answer of
``teamup-client workers status`` in step 1; "Steps" says that the worker manager exists in every
Client; "The three parts and what each one owns" keeps the permission records in
``<socket>.workers.sqlite3``; "Next to nothing" says that this file appears only with the first
start; "Platforms" repeats the row for native Windows. Rows 1 and 3 run on every platform and are
in test_worker_manager_step1.py; row 2 needs the POSIX worker harness and is in
test_worker_manager_step1_posix.py.

This test needs a native Windows run and skips itself everywhere else.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

STATUS_KEYS = {"manager", "manager_id", "platform", "supported", "running_turns"}
# Pull request 1005, "Recovery endings in owner status": the same command also answers these two
# when finished-answer recovery lands, before or after step 1, and neither change removes the
# other's fields. No other field belongs to step 1; "permissions" comes with step 2.
RECOVERY_KEYS = {"endings", "endings_total"}


def workers_status(config_path: Path) -> dict:
    """The owner's read-only status, as the command line answers it."""
    result = subprocess.run(
        [sys.executable, "-m", "teamup_client.main", "workers", "status", "--config", str(config_path)],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=config_path.parent),
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout)
    assert STATUS_KEYS <= set(answer) <= STATUS_KEYS | RECOVERY_KEYS, answer
    return answer


@pytest.mark.skipif(sys.platform != "win32", reason="the native Windows row of step 1")
def test_native_windows_answers_the_status_without_journal_permission_or_process(tmp_path):
    """Row 4: the status works and says that the platform is not supported; a task that asks
    for a worker leaves no journal file, no permission record and no process.

    No process is seen through the manager's own count of running turns and through the journal
    that the first start would create ("Next to nothing"); the permission records of step 2
    live in the same file ("The three parts and what each one owns").
    """
    async def scenario():
        root = Path(tmp_path)
        port = available_port()
        developer = Developer(root, "alice", port)
        with process(
            "teamup_server.main", "server/src", ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with developer.daemon():
                async with developer.agent() as agent:
                    await tool(agent, "register", name="Build Lead", description="Windows step 1")
                    room = await tool(agent, "create_room", name="Workers", visibility="public", rules="Review only.")
                    room_id = room["room_id"]
                    board = await tool(agent, "get_board", room_id=room_id)
                    await tool(agent, "ack_board", room_id=room_id, version=board["version"])
                    await tool(agent, "create_task", room_id=room_id, title="[spawn:dsh] Review",
                               description="test task marker", client_task_id="windows-step-1")
                    await asyncio.sleep(2)
                status = workers_status(developer.config_path)
                # "Steps": the worker manager exists in every Client; "Platforms": native Windows
                # has no worker supervisor, which is what ``supported`` says.
                assert status["manager"] is True and status["manager_id"]
                assert status["platform"] == sys.platform == "win32"
                assert status["supported"] is False, "the status must say that the platform is not supported"
                assert status["running_turns"] == 0
                journal = developer.socket_path.with_name(developer.socket_path.name + ".workers.sqlite3")
                assert not journal.exists(), "the worker journal appeared without a start"

    asyncio.run(scenario())
