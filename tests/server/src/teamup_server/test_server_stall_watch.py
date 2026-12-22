"""The test-only Server stall watcher arms only when the harness asks for it."""

import os
import subprocess
import sys
from pathlib import Path

from test_contract import _STALL_WATCH, live_server


def _child(env_extra):
    env = {**os.environ, **env_extra, "PYTHONPATH": str(_STALL_WATCH)}
    return subprocess.run(
        [sys.executable, "-c", "pass"],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_watcher_stays_silent_without_the_flag():
    assert "stall-watch armed" not in _child({}).stderr


def test_watcher_arms_with_the_flag():
    result = _child(
        {
            "TEAMUP_TEST_SERVER_STALL_DUMP": "1",
            "TEAMUP_TEST_SERVER_STALL_SECONDS": "30",
        }
    )
    assert "stall-watch armed: 30.0s" in result.stderr


def test_live_server_arms_the_watcher_when_asked(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMUP_TEST_SERVER_STALL_DUMP", "1")
    monkeypatch.setenv("TEAMUP_TEST_SERVER_STALL_SECONDS", "30")
    database = tmp_path / "team.sqlite3"
    with live_server(database) as (client, _):
        assert client.get("/v1/members/me").status_code == 401
    text = Path(f"{database}.stderr.log").read_text(encoding="utf-8", errors="replace")
    assert "stall-watch armed: 30.0s" in text
