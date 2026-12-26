"""Weekly NP-10 must capture through the real tools and tell late backups from broken ones."""

import asyncio
import hashlib
import sqlite3
import subprocess
import sys
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest

from tests._private import provision_private_root
from tests.scenarios import _stack
from tests.scenarios.perf import recovery
from tests.scenarios.perf.benchmarks import ran_out_of_time


def test_np10_captures_a_running_server_through_the_real_receiver(monkeypatch):
    # Only the weekly run uses this path as a whole, so a change of the tools shows here (#915).
    with closing(_stack.Workspace()) as ws:
        scratch, receiver = ws.path("capture"), ws.path("receiver")
        if sys.platform == "win32":
            provision_private_root(receiver)
        else:
            scratch.mkdir(mode=0o700)
            receiver.mkdir(mode=0o700)
        ledger = ws.path("reconciliation.jsonl")
        if sys.platform != "win32":
            ledger.touch(mode=0o600)
        options = ("--reconciliation-ledger", str(ledger))
        server = _stack.Server(ws, {}, server_args=options).start()
        if sys.platform != "win32":
            with monkeypatch.context() as patch:
                patch.setattr(recovery, "WRITE_DURING_SNAPSHOT_WITHIN", 0.05)
                with pytest.raises(AssertionError, match="no source write"):
                    recovery._capture_and_receive(server.db, scratch, receiver)
            (scratch / "copying").unlink()
            (scratch / "written").touch()  # Stands for the write that NP-10 makes now.
        snapshot, digest, _, started, published, verified, window, _ = (
            recovery._capture_and_receive(server.db, scratch, receiver)
        )
        assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == digest
        with closing(sqlite3.connect(snapshot)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("SELECT count(*) FROM rooms").fetchone() == (0,)
        assert started <= window[0] < window[1] <= published <= verified


@pytest.mark.parametrize("script", ["snapshot_sqlite.py", "restore_backup.py"])
def test_real_sqlite_deadline_message(tmp_path, script):
    root = tmp_path / "private"
    if sys.platform == "win32":
        provision_private_root(root)
    else:
        root.mkdir(mode=0o700)
    source = root / "source.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE sample(value)")
    destination = root / "copy.db"
    args = [source, destination]
    if script == "restore_backup.py":
        args = [
            "--snapshot",
            source,
            "--sha256",
            hashlib.sha256(source.read_bytes()).hexdigest(),
            "--destination",
            destination,
        ]
    # Exercise the tools' actual exception handling and stderr, including the prefix.
    with pytest.raises(TimeoutError) as caught:
        # Too small to change the clock's value, so it has passed even if the clock never ticks.
        recovery._run_cli(script, *args, "--timeout-seconds", "1e-300")
    assert ran_out_of_time(caught.value)
    assert not destination.exists()


@pytest.mark.parametrize("script", ["snapshot_sqlite.py", "restore_backup.py"])
def test_only_exact_timeout_is_excused(monkeypatch, script):
    run = Mock()
    monkeypatch.setattr(recovery._stack, "run_process", run)
    message = recovery.SQLITE_TIMEOUTS[script] + "\n"
    for code, stderr in [
        (1, "Private staging was retained and could not be removed\n" + message),
        (1, "integrity check failed\n"),
        (4, message),
        (1, next(v for k, v in recovery.SQLITE_TIMEOUTS.items() if k != script) + "\n"),
    ]:
        run.return_value = subprocess.CompletedProcess([], code, "", stderr)
        with pytest.raises(AssertionError) as caught:
            recovery._run_cli(script)
        assert not ran_out_of_time(caught.value)


def test_outer_deadline(monkeypatch):
    run = Mock(side_effect=subprocess.TimeoutExpired("snapshot_sqlite.py", 70))
    monkeypatch.setattr(recovery._stack, "run_process", run)
    monkeypatch.setattr(recovery._stack, "allow", lambda seconds: seconds * 2)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        recovery._run_cli("snapshot_sqlite.py")
    assert run.call_args.kwargs["timeout"] == 70
    assert ran_out_of_time(caught.value)


@pytest.mark.parametrize(
    "write_error", [AssertionError("wrong answer"), TimeoutError()]
)
def test_capture_timeout_preserves_concurrent_error(monkeypatch, write_error):
    capture_error = TimeoutError("capture expired")
    monkeypatch.setattr(
        recovery, "_capture_and_receive", Mock(side_effect=capture_error)
    )
    monkeypatch.setattr(
        recovery, "_send_backup_messages", AsyncMock(side_effect=write_error)
    )
    with pytest.raises(ExceptionGroup) as caught:
        asyncio.run(recovery._live_capture(None, None, None, None, None, 0, 1))
    write, capture = caught.value.exceptions
    assert write is write_error
    # Python 3.12 recreates TimeoutError when crossing the worker thread boundary.
    assert type(capture) is TimeoutError
    assert capture.args == capture_error.args
    assert ran_out_of_time(caught.value) is isinstance(write_error, TimeoutError)
