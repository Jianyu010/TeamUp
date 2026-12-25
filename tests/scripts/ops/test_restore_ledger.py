"""Restoring a database together with its ledger copy (#897).

Contract: docs/modules/server-backup.md, "Backing up the reconciliation ledger".
"""

import hashlib
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tests._env import PROCESS_START_TIMEOUT, minimal_env

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/ops/restore_backup.py"
LEDGER = b'{"seq":1}\n'


@pytest.fixture
def pair(tmp_path):
    snapshot, ledger = tmp_path / "primary.sqlite3", tmp_path / "primary.reconciliation.jsonl"
    with closing(sqlite3.connect(snapshot)) as db, db:
        db.execute("CREATE TABLE sample(value)")
    ledger.write_bytes(LEDGER)
    (tmp_path / "restore").mkdir(mode=0o700)
    return snapshot, ledger


def restore(pair, *, digest=None, ledger_digest=None, with_ledger=True):
    snapshot, ledger = pair
    target = snapshot.parent / "restore"
    command = [
        sys.executable, str(SCRIPT), "--snapshot", snapshot, "--destination", target / "teamup.db",
        "--sha256", digest or hashlib.sha256(snapshot.read_bytes()).hexdigest(),
    ]
    if with_ledger:
        command += [
            "--ledger", ledger, "--ledger-destination", target / "ledger.jsonl",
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
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600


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


def test_a_database_restored_alone_names_the_stored_ledger(pair):
    result, names = restore(pair, with_ledger=False)
    assert (result.returncode, names) == (0, ["teamup.db"])
    assert pair[1].name in result.stderr
    pair[1].unlink()
    (pair[0].parent / "restore/teamup.db").unlink()
    result, _ = restore(pair, with_ledger=False)
    assert (result.returncode, result.stderr) == (0, "")
