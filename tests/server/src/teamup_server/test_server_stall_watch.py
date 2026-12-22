"""The test-only Server stall watcher dumps on demand, and only when asked."""

import os
import subprocess
import sys
from pathlib import Path
from time import sleep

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


def test_watcher_arms_with_the_flag_and_a_trigger(tmp_path):
    result = _child(
        {
            "TEAMUP_TEST_SERVER_STALL_DUMP": "1",
            "TEAMUP_TEST_SERVER_STALL_TRIGGER": str(tmp_path / "server.stall-dump"),
        }
    )
    assert "stall-watch armed: on demand" in result.stderr


def test_live_server_dumps_every_thread_when_the_test_asks(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMUP_TEST_SERVER_STALL_DUMP", "1")
    database = tmp_path / "team.sqlite3"
    trigger = Path(f"{database}.stall-dump")
    with live_server(database) as (client, _):
        assert client.get("/v1/members/me").status_code == 401
        trigger.write_text("dump\n", encoding="utf-8")
        sleep(2.0)
        text = Path(f"{database}.stderr.log").read_text(
            encoding="utf-8", errors="replace"
        )
    assert "stall-watch armed: on demand" in text
    assert "most recent call first" in text
    assert not trigger.exists()
