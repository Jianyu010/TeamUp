"""Restoring a database together with its ledger copy (#897).

Contract: docs/modules/server-backup.md, "Backing up the reconciliation ledger".
"""

import hashlib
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
