"""With the watcher armed, a slow tool call leaves the blocked frames in the logs."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from sqlite3 import connect

import pytest
import test_loop
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import PROCESS_START_TIMEOUT, isolated_home, minimal_env

# A value held by the blocked frames. A dump must name the frames, never this.
PRIVATE_NAME = "planted-private-name"


class _Failed(Exception):
    """Stands in for the test failure that follows a slow call."""


async def run(root, port):
    developer = Developer(root, "alice", port)
    database = private_data_dir(root) / "server.db"
    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", database, "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": f'{{"alice": "{developer.enrollment_key}"}}'},
            home=isolated_home(),
        ) as server,
        developer.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with developer.agent() as agent:
            await tool(
                agent, "register", name="Backend",
                description="Owns backend behavior and service handoffs.",
            )
            with closing(connect(database)) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                call = asyncio.create_task(tool(agent, "create_room", name=PRIVATE_NAME))
                # Inside the Server's 5 s busy timeout, so the call then succeeds.
                await asyncio.sleep(2.5)
                blocker.rollback()
            await call
        raise _Failed


def test_a_slow_tool_call_puts_the_blocked_server_frame_in_the_report(
    monkeypatch, capsys, tmp_path
):
    kept = tmp_path / "stalls.log"
    monkeypatch.setenv("TEAMUP_TEST_STALL_DUMP_LOG", str(kept))
    monkeypatch.setenv("TEAMUP_TEST_SERVER_STALL_DUMP", "1")
    monkeypatch.setattr(test_loop, "STALL_DUMP_AFTER", 1.0)
    short = None if sys.platform == "win32" else "/tmp"  # Unix socket path limit
    with tempfile.TemporaryDirectory(prefix="tu-stall-", dir=short) as directory:

        async def scenario():
            async with asyncio.timeout(90):
                await run(Path(directory), available_port())

        with pytest.raises(_Failed):
            asyncio.run(scenario())
    report = capsys.readouterr().err
    assert "stall-watch: teamup_create_room still running after 1s" in report
    assert "asking 2 processes for stacks" in report
    assert "in _transaction" in report
    assert "in submit_room_command" in report
    assert PRIVATE_NAME not in report
    # A test that recovers and passes shows no output, so the file is what remains.
    log = kept.read_text(encoding="utf-8")
    assert "=== tests/integration/test_stall_dump_on_slow_call.py::test_a_slow_tool_call" in log
    assert "teamup_create_room still running after 1s" in log
    assert "--- -m teamup_server.main" in log and "--- -m teamup_client.main" in log
    assert "in submit_room_command" in log
    assert PRIVATE_NAME not in log


def test_processes_are_not_watched_without_the_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("TEAMUP_TEST_SERVER_STALL_DUMP", raising=False)
    log = tmp_path / "help.log"
    with process("teamup_server.main", "server/src", ["--help"], log) as child:
        assert test_loop._STALL_TRIGGERS == []
        assert child.wait(timeout=PROCESS_START_TIMEOUT) == 0
    assert "stall-watch" not in log.read_text(encoding="utf-8")


IDLE = "import sys; sys.stdin.read()"  # exits once its input is closed


def stop(child):
    """Killing a Windows virtual environment's Python would leave the real one running."""
    child.stdin.close()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)
    child.stderr.close()


def test_the_windows_client_watcher_also_dumps_on_demand(tmp_path):
    """On Windows the Client imports its own ``sitecustomize``, which chains."""
    trigger = tmp_path / "client.stall-dump"
    env = minimal_env({
        "PYTHONPATH": os.pathsep.join(
            (str(test_loop._STALL_WATCH), str(test_loop._ON_DEMAND_WATCH))
        ),
        "TEAMUP_TEST_SERVER_STALL_DUMP": "1",
        "TEAMUP_TEST_SERVER_STALL_TRIGGER": str(trigger),
    })
    child = subprocess.Popen(
        [sys.executable, "-c", IDLE],
        env=env, stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert "stall-watch armed: on demand" in child.stderr.readline()
        trigger.touch()
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while trigger.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not trigger.exists()
    finally:
        stop(child)
    dump = Path(f"{trigger}.out").read_text(encoding="utf-8")
    # Every thread is in it: the sleeping main thread and the watcher itself.
    assert dump.count("most recent call first") >= 2
    assert "in <module>" in dump and "in dump" in dump


def test_the_slow_flush_sitecustomize_keeps_the_client_watcher(tmp_path):
    """A slow-flush child comes first on PYTHONPATH, so it loads the watcher itself."""
    config = tmp_path / "client.json"
    config.write_text(json.dumps({"socket_path": str(tmp_path / "client.sock")}))
    child = subprocess.Popen(
        [sys.executable, "-c", IDLE, "serve", "--config", str(config)],
        env=minimal_env({
            "PYTHONPATH": str(Path(__file__).resolve().parent / "_slow_flush"),
            "TEAMUP_TEST_SLOW_FLUSH_FILE": str(tmp_path / "control"),
            "TEAMUP_TEST_CLIENT_STALL_DUMP": "1",
        }),
        stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        # The watcher arms before the main code runs, and IDLE exits once its
        # input is closed: the child ends by itself, within the start budget.
        child.stdin.close()
        child.wait(timeout=PROCESS_START_TIMEOUT)
        assert "stall-watch armed" in child.stderr.read()
    finally:
        stop(child)


def test_processes_that_dump_together_all_reach_the_shared_log(tmp_path):
    kept = tmp_path / "stalls.log"
    triggers = [tmp_path / f"child-{index}.stall-dump" for index in range(6)]
    children = []
    try:
        for trigger in triggers:
            children.append(subprocess.Popen(
                [sys.executable, "-c", IDLE],
                env=minimal_env({
                    "PYTHONPATH": str(test_loop._ON_DEMAND_WATCH),
                    "TEAMUP_TEST_SERVER_STALL_DUMP": "1",
                    "TEAMUP_TEST_SERVER_STALL_TRIGGER": str(trigger),
                    "TEAMUP_TEST_STALL_DUMP_LOG": str(kept),
                }),
                stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        for child in children:
            assert "stall-watch armed: on demand" in child.stderr.readline()
        for trigger in triggers:
            trigger.touch()
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while any(map(Path.exists, triggers)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not any(map(Path.exists, triggers))
    finally:
        for child in children:
            stop(child)
    log = kept.read_text(encoding="utf-8")
    # Not `child.pid`: a Windows virtual environment starts the real Python as another process.
    kept_dumps = re.findall(r"^--- -c, pid \d+: (.*?\n)\n(?=--- |\Z)", log, re.DOTALL | re.MULTILINE)
    dumps = [Path(f"{trigger}.out").read_text(encoding="utf-8") for trigger in triggers]
    assert sorted(kept_dumps) == sorted(dumps)
