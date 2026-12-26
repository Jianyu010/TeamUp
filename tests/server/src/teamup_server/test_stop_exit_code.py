"""The exit code of a real Server process after a stop signal (#837)."""

import signal
import sys
import time
from threading import Thread

import httpx
import pytest
import test_contract
from test_contract import (
    GRACEFUL_EXIT_CODES,
    KEYS,
    credential,
    live_server,
    stop_server,
)

STUCK_SECONDS = 60
# The real main(), with short limits. The first enrollment never leaves its write turn.
STUCK_SERVER = f"""
import signal, sys, time
from pathlib import Path
from threading import Thread
from teamup_server import main
from teamup_server.collaboration import Collaboration

def enroll(self, *args, **kwargs):
    with self._transaction(write=True):
        print("stuck", flush=True)
        time.sleep({STUCK_SECONDS})

Collaboration.enroll = enroll
main._STORAGE_CLOSE_TIMEOUT_SECONDS = main._STORAGE_CLOSE_WAIT_SECONDS = 1.0

def interrupt_when_asked():
    asked = Path(sys.argv[sys.argv.index("--db") + 1]).with_name("interrupt")
    while not asked.exists():
        time.sleep(0.05)
    signal.raise_signal(signal.SIGINT)

if sys.platform == "win32":
    Thread(target=interrupt_when_asked, daemon=True).start()
main.main()
"""


def interrupt(process):
    """Ctrl+C. Windows cannot send it to one process, so that process raises it itself."""
    if sys.platform == "win32":
        process.stderr_log.with_name("interrupt").touch()
        return
    process.send_signal(signal.SIGINT)


@pytest.mark.parametrize("stop", [stop_server, interrupt])
def test_a_stop_that_cannot_close_the_storage_exits_with_5(tmp_path, monkeypatch, stop):
    monkeypatch.setattr(
        test_contract, "server_command",
        lambda db_path, *extra: [sys.executable, "-c", STUCK_SERVER, "--db", str(db_path), *extra],
    )

    def enroll(url):
        with pytest.raises(httpx.HTTPError):
            httpx.post(
                f"{url}/v1/members", timeout=STUCK_SECONDS, trust_env=False,
                headers={"Authorization": f"Bearer {KEYS['alice']}"},
                json={
                    "harness_instance_id": "harness", "session_key": "session",
                    "name": "Worker", "description": "Works.",
                    "member_token": credential("worker"),
                },
            ).raise_for_status()

    with live_server(tmp_path / "team.sqlite3", stdout=test_contract.subprocess.PIPE) as (
        client, process,
    ):
        request = Thread(target=enroll, args=(str(client.base_url),), daemon=True)
        request.start()
        assert process.stdout.readline() == "stuck\n"
        started = time.monotonic()
        stop(process)
        assert process.wait(timeout=STUCK_SECONDS) == 5
        # Not only the code: the stuck request must not hold the process either.
        assert time.monotonic() - started < STUCK_SECONDS / 2
        request.join(10)
        assert not request.is_alive()
        log = process.stderr_log.read_text()
    assert log.count("The storage was not released, so the Server exits with code 5") == 1


def test_a_clean_stop_keeps_the_exit_status_of_its_signal(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as (_, process):
        stop_server(process)
        assert process.wait(timeout=30) in GRACEFUL_EXIT_CODES
        assert "exits with code" not in process.stderr_log.read_text()
