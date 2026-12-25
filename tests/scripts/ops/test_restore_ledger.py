"""Restoring a database together with its ledger copy (#897).

Contract: docs/modules/server-backup.md, "Backing up the reconciliation ledger".
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from teamup_server.private_paths import create_private_directory, require_private

from tests._env import PROCESS_START_TIMEOUT, minimal_env

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/ops/restore_backup.py"
LEDGER = b'{"seq":1}\n'


@pytest.fixture
def pair(tmp_path):
    snapshot, ledger = tmp_path / "primary.sqlite3", tmp_path / "primary.reconciliation.jsonl"
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("CREATE TABLE sample(value)")
    ledger.write_bytes(LEDGER)
    create_private_directory(tmp_path / "restore")
    return snapshot, ledger


def restore(pair, *, digest=None, ledger_digest=None, with_ledger=True, target=None, ledger_target=None):
    snapshot, ledger = pair
    target = target or snapshot.parent / "restore"
    command = [
        sys.executable, str(SCRIPT), "--snapshot", snapshot, "--destination", target / "teamup.db",
        "--sha256", digest or hashlib.sha256(snapshot.read_bytes()).hexdigest(),
    ]
    if with_ledger:
        command += [
            "--ledger", ledger, "--ledger-destination", (ledger_target or target) / "ledger.jsonl",
            "--ledger-sha256", ledger_digest or hashlib.sha256(LEDGER).hexdigest(),
        ]
    result = subprocess.run(
        command, capture_output=True, text=True, check=False, env=minimal_env(),
        timeout=PROCESS_START_TIMEOUT,
    )
    return result, sorted(path.name for path in target.iterdir())


def test_both_files_are_restored_privately(pair):
    result, names = restore(pair)
    assert result.returncode == 0, result.stderr
    assert names == ["ledger.jsonl", "teamup.db"]
    copy = pair[0].parent / "restore/ledger.jsonl"
    assert copy.read_bytes() == LEDGER
    require_private(copy, directory=False)


@pytest.mark.parametrize("wrong", ["digest", "ledger_digest"])
def test_half_a_pair_is_never_restored(pair, wrong):
    result, names = restore(pair, **{wrong: "0" * 64})
    assert result.returncode == 1
    assert "checksum mismatch" in result.stderr
    assert names == []


def test_an_existing_ledger_is_kept_and_stops_the_restore(pair):
    existing = pair[0].parent / "restore/ledger.jsonl"
    existing.write_bytes(b"live\n")
    result, names = restore(pair)
    assert result.returncode == 1
    assert names == ["ledger.jsonl"]
    assert existing.read_bytes() == b"live\n"


@pytest.mark.parametrize("folder", ["destination", "both"])
def test_a_ledger_is_not_restored_into_a_shared_folder(pair, folder):
    target = pair[0].parent / "shared"
    target.mkdir(mode=0o755)
    result, names = restore(pair, ledger_target=target, target=target if folder == "both" else None)
    assert result.returncode == 1
    assert "private" in result.stderr
    assert names == [] and list(target.iterdir()) == []


def test_a_database_restored_alone_names_the_stored_ledger(pair):
    result, names = restore(pair, with_ledger=False)
    assert (result.returncode, names) == (0, ["teamup.db"])
    assert pair[1].name in result.stderr
    pair[1].unlink()
    (pair[0].parent / "restore/teamup.db").unlink()
    result, _ = restore(pair, with_ledger=False)
    assert (result.returncode, result.stderr) == (0, "")


def test_an_interruption_right_after_the_publication_takes_the_ledger_back(pair, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup
    from teamup_server import private_paths

    owner, name = (
        (private_paths.WindowsPublishFile, "rename_into") if sys.platform == "win32"
        else (restore_backup.os, "link")
    )
    publish = getattr(owner, name)
    destination = pair[0].parent / "restore/ledger.jsonl"

    def interrupted(*args):
        publish(*args)
        assert destination.exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(owner, name, interrupted)
    with pytest.raises(KeyboardInterrupt):
        restore_backup.publish_ledger(pair[1], destination, hashlib.sha256(LEDGER).hexdigest())
    assert list(destination.parent.iterdir()) == []


@pytest.mark.parametrize("failure", ["fsync", "cleanup"])
def test_a_failure_after_the_publication_takes_the_ledger_back(pair, monkeypatch, failure):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    destination = pair[0].parent / "restore/ledger.jsonl"

    def fail(real):
        def run(*args, **options):
            result = real(*args, **options)
            if destination.exists():
                raise OSError("injected")
            return result
        return run

    if failure == "cleanup":
        cleanup = restore_backup.TemporaryDirectory
        monkeypatch.setattr(cleanup, "cleanup", fail(cleanup.cleanup))
    else:
        monkeypatch.setattr(restore_backup.os, "fsync", fail(os.fsync))
    digest = hashlib.sha256(LEDGER).hexdigest()
    with pytest.raises(OSError, match="injected"):
        restore_backup.publish_ledger(pair[1], destination, digest)
    assert list(destination.parent.iterdir()) == []
    monkeypatch.undo()
    restore_backup.publish_ledger(pair[1], destination, digest)
    assert destination.read_bytes() == LEDGER


def test_a_folder_of_another_user_gets_no_ledger(pair, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    user = os.geteuid()
    monkeypatch.setattr(restore_backup.os, "geteuid", lambda: user + 1)
    destination = pair[0].parent / "restore/ledger.jsonl"
    with pytest.raises(restore_backup.RestoreError, match="owned by the current user"):
        restore_backup.publish_ledger(pair[1], destination, hashlib.sha256(LEDGER).hexdigest())
    assert list(destination.parent.iterdir()) == []


def test_an_existing_database_keeps_the_ledger_from_being_published(pair):
    existing = pair[0].parent / "restore/teamup.db"
    existing.write_bytes(b"live")
    result, names = restore(pair)
    assert result.returncode == 1
    assert "new destination" in result.stderr
    assert names == ["teamup.db"]
    assert existing.read_bytes() == b"live"


# Restores the pair once for each line that a restore executes, and stops it at that line.
STOP_AT_EVERY_STEP = """
import argparse, builtins, hashlib, json, sys
from pathlib import Path

from teamup_server.private_paths import create_private_directory

folder, scripts, snapshot, copy, error = sys.argv[1:]
sys.path.insert(0, scripts)
import restore_backup, snapshot_sqlite

error = getattr(builtins, error)
sources = {restore_backup.__file__, snapshot_sqlite.__file__}


def run(stop_at):
    target = create_private_directory(Path(folder) / f"stop-{stop_at}")
    database, ledger = target / "teamup.db", target / "ledger.jsonl"
    arguments = argparse.Namespace(
        snapshot=Path(snapshot), destination=database, timeout_seconds=60,
        sha256=hashlib.sha256(Path(snapshot).read_bytes()).hexdigest(),
        ledger=Path(copy), ledger_destination=ledger,
        ledger_sha256=hashlib.sha256(Path(copy).read_bytes()).hexdigest(),
    )
    steps, alone, failure = 0, [], None

    def each_line(_frame, event, _argument):
        nonlocal steps
        if event == "line":
            steps += 1
            if database.exists() and not ledger.exists():
                alone.append(steps)
            if steps == stop_at:
                raise error("stopped")
        return each_line

    sys.settrace(lambda frame, *_: each_line if frame.f_code.co_filename in sources else None)
    try:
        restore_backup.restore_pair(arguments)
    except BaseException as exc:
        failure = repr(exc)
    finally:
        sys.settrace(None)
    return steps, alone, failure


whole = run(0)
print(json.dumps([whole, *(run(step) for step in range(1, whole[0] + 1))]))
"""


@pytest.mark.parametrize("error", ["KeyboardInterrupt", "OSError"])
def test_a_stop_at_any_step_leaves_no_database_without_its_ledger(pair, error):
    # In a process of its own: a handle that a stop leaves open on Windows ends with it.
    result = subprocess.run(
        [sys.executable, "-c", STOP_AT_EVERY_STEP, pair[0].parent, SCRIPT.parent, *pair, error],
        capture_output=True, text=True, check=False, env=minimal_env(),
        timeout=PROCESS_START_TIMEOUT,
    )
    assert result.returncode == 0, result.stderr
    (total, _, failure), *stopped = runs = json.loads(result.stdout)
    assert failure is None
    assert len(stopped) == total > 50
    ends = []
    for step, (_, alone, _) in enumerate(runs):
        assert alone == [], step
        database, ledger = (
            pair[0].parent / f"stop-{step}" / name for name in ("teamup.db", "ledger.jsonl")
        )
        ends.append((database.exists(), ledger.exists()))
        assert ends[-1] != (True, False), step
        if ledger.exists():
            assert ledger.read_bytes() == LEDGER, step
    assert ends[0] == (True, True)
    assert {(False, False), (True, True)} <= set(ends[1:])


def test_only_the_file_of_this_run_is_taken_back(pair, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    destination = pair[0].parent / "restore/ledger.jsonl"

    def replaced(*_args):
        destination.unlink()
        destination.write_bytes(b"of somebody else")
        raise restore_backup.RestoreError("injected")

    monkeypatch.setattr(restore_backup, "restore_database", replaced)
    arguments = restore_backup.argparse.Namespace(
        ledger=pair[1], ledger_destination=destination,
        ledger_sha256=hashlib.sha256(LEDGER).hexdigest(),
        snapshot=pair[0], destination=destination.with_name("teamup.db"),
        sha256="0" * 64, timeout_seconds=30,
    )
    keep = destination.with_name("keep")  # So that the new file cannot get the old number.
    publish = restore_backup.publish_ledger

    def publish_and_keep(*args):
        created = publish(*args)
        os.link(destination, keep)
        return created

    monkeypatch.setattr(restore_backup, "publish_ledger", publish_and_keep)
    with pytest.raises(restore_backup.RestoreError, match="injected"):
        restore_backup.restore_pair(arguments)
    assert destination.read_bytes() == b"of somebody else"
