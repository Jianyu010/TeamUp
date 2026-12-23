"""The test-only stall watcher dumps on demand, and only when asked."""

import subprocess
import sys
from contextlib import closing
from sqlite3 import connect

import httpx
import pytest
from test_contract import KEYS, credential, live_server

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests.server.src.teamup_server._live_server import (
    STALL_DUMP_FLAG,
    STALL_LOG_ENV,
    STALL_TRIGGER_ENV,
    STALL_WATCH,
    _TailClient,
    _TimedClient,
    stall_watch_env,
)


def _child_stderr(env):
    return subprocess.run(
        [sys.executable, "-c", "pass"],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=PROCESS_START_TIMEOUT,
    ).stderr


def test_watcher_stays_silent_without_the_flag(tmp_path):
    env = minimal_env({
        "PYTHONPATH": str(STALL_WATCH),
        STALL_TRIGGER_ENV: str(tmp_path / "stall-dump"),
    })
    assert "stall-watch" not in _child_stderr(env)
    env = stall_watch_env(minimal_env(), tmp_path / "stall-dump")
    assert env[STALL_DUMP_FLAG] == "1"
    assert "stall-watch armed: on demand" in _child_stderr(env)


def test_live_server_is_not_watched_without_the_flag(tmp_path, monkeypatch):
    monkeypatch.delenv(STALL_DUMP_FLAG, raising=False)
    database = tmp_path / "team.sqlite3"
    with live_server(database) as (client, _):
        assert type(client) is _TailClient
    log = (tmp_path / "team.sqlite3.stderr.log").read_text(encoding="utf-8")
    assert "stall-watch" not in log


def test_the_blocked_server_frame_reaches_the_failure_report(tmp_path, monkeypatch):
    """Stall a real Server: hold the database lock it needs for a write."""
    monkeypatch.setenv(STALL_DUMP_FLAG, "1")
    kept = tmp_path / "stalls.log"
    monkeypatch.setenv(STALL_LOG_ENV, str(kept))
    database = tmp_path / "team.sqlite3"
    with live_server(database) as (client, _):
        assert type(client) is _TimedClient
        with closing(connect(database)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            # Shorter than the Server's own 5 s SQLite busy timeout.
            with pytest.raises(httpx.ReadTimeout) as failure:
                client.post(
                    "/v1/members",
                    headers={"Authorization": f"Bearer {KEYS['alice']}"},
                    json={
                        "harness_instance_id": "shared-harness",
                        "session_key": "stalled",
                        "name": "Stalled",
                        "description": "Waits for the database lock.",
                        "member_token": credential("member-stalled"),
                    },
                    timeout=1.0,
                )
            blocker.rollback()
    [report] = failure.value.__notes__
    assert "Stalled request: POST /v1/members after" in report
    stacks = report.partition("Server stacks at the timeout:")[2]
    assert "most recent call first" in stacks
    assert "in _transaction" in stacks
    assert KEYS["alice"] not in report
    assert credential("member-stalled") not in report
    log = kept.read_text(encoding="utf-8")
    assert "::test_the_blocked_server_frame_reaches_the_failure_report" in log
    assert "in _transaction" in log
    assert KEYS["alice"] not in log
    assert credential("member-stalled") not in log
