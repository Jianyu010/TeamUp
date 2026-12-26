import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from tests._env import PROCESS_START_TIMEOUT

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/ops/restore_backup.py"


# Windows file names cannot contain "?", and a file there has no POSIX mode bits.
WINDOWS = sys.platform == "win32"


def assert_private(path: Path) -> None:
    if WINDOWS:
        from teamup_server.private_paths import require_private

        require_private(path, directory=False)
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# A folder made by a plain mkdir is refused on both: on POSIX for its mode, on Windows because
# it only inherits its access list or, on some runners, belongs to another owner. These are
# the two categories teamup_server.private_paths can raise for it.
NOT_PRIVATE = (
    ("private_path_acl_unsafe", "private_path_owner_mismatch")
    if WINDOWS
    else ("destination directory must be private",)
)


@pytest.fixture
def snapshot(tmp_path):
    source = tmp_path / "stored snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as database:
        database.execute("CREATE TABLE messages (body TEXT)")
        database.execute("INSERT INTO messages VALUES ('saved message')")
        database.commit()
    return source


def run_restore(
    source: Path, destination: Path, digest: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--snapshot",
            str(source),
            "--sha256",
            digest,
            "--destination",
            str(destination),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=PROCESS_START_TIMEOUT,
    )


def test_restores_verified_snapshot_to_private_standalone_file(tmp_path, snapshot):
    original = snapshot.read_bytes()
    destination = tmp_path / ("restored #.sqlite3" if WINDOWS else "restored #?.sqlite3")

    result = run_restore(snapshot, destination, hashlib.sha256(original).hexdigest())

    assert result.returncode == 0, result.stderr
    assert snapshot.read_bytes() == original
    assert_private(destination)
    with closing(sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)) as copy:
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert copy.execute("SELECT body FROM messages").fetchall() == [
            ("saved message",)
        ]
    assert set(tmp_path.iterdir()) == {snapshot, destination}


@pytest.mark.parametrize(
    ("digest", "error"),
    [("a" * 64, "checksum mismatch"), ("A" * 64, "lowercase hexadecimal")],
)
def test_rejects_invalid_digest_without_leaving_staging(
    tmp_path, snapshot, digest, error
):
    original = snapshot.read_bytes()

    result = run_restore(snapshot, tmp_path / "restored.sqlite3", digest)

    assert result.returncode != 0
    assert error in result.stderr.lower()
    assert snapshot.read_bytes() == original
    assert set(tmp_path.iterdir()) == {snapshot}


@pytest.mark.parametrize("invalid", ["corrupt", "foreign key violation"])
def test_rejects_invalid_sqlite_even_with_matching_digest(tmp_path, snapshot, invalid):
    if invalid == "corrupt":
        snapshot.write_bytes(b"test data instead of a valid SQLite database")
    else:
        with closing(sqlite3.connect(snapshot)) as database:
            database.executescript("""
                PRAGMA foreign_keys = OFF;
                CREATE TABLE parent (id INTEGER PRIMARY KEY);
                CREATE TABLE child (parent_id INTEGER REFERENCES parent (id));
                INSERT INTO child VALUES (123);
            """)
    original = snapshot.read_bytes()

    result = run_restore(
        snapshot, tmp_path / "restored.sqlite3", hashlib.sha256(original).hexdigest()
    )

    assert result.returncode != 0
    assert "sqlite validation" in result.stderr.lower()
    assert snapshot.read_bytes() == original
    assert set(tmp_path.iterdir()) == {snapshot}


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_preserves_existing_destination_or_sidecar(tmp_path, snapshot, suffix):
    destination = tmp_path / "restored.sqlite3"
    existing = destination.with_name(destination.name + suffix)
    existing.write_bytes(b"keep this existing file")
    original = snapshot.read_bytes()

    result = run_restore(snapshot, destination, hashlib.sha256(original).hexdigest())

    assert result.returncode != 0
    assert "new destination" in result.stderr.lower()
    assert existing.read_bytes() == b"keep this existing file"
    assert snapshot.read_bytes() == original
    assert set(tmp_path.iterdir()) == {snapshot, existing}


def test_rejects_shared_destination_directory(tmp_path, snapshot):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)

    result = run_restore(
        snapshot,
        shared / "restored.sqlite3",
        hashlib.sha256(snapshot.read_bytes()).hexdigest(),
    )

    assert result.returncode != 0
    assert any(reason in result.stderr.lower() for reason in NOT_PRIVATE)
    assert not list(shared.iterdir())


def test_rejects_fifo_as_snapshot_without_waiting_for_writer(tmp_path):
    source = tmp_path / "pipe"
    os.mkfifo(source)

    result = run_restore(source, tmp_path / "restored.sqlite3", "a" * 64)

    assert result.returncode != 0
    assert "regular file" in result.stderr.lower()
    assert set(tmp_path.iterdir()) == {source}


def test_published_unconfirmed_maps_to_exit_4(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    def fail(*_args, **_kwargs):
        raise restore_backup.PublishedUnconfirmed("destination published")

    monkeypatch.setattr(restore_backup, "restore_database", fail)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "restore_backup.py",
            "--snapshot",
            "snapshot",
            "--sha256",
            "a" * 64,
            "--destination",
            "destination",
        ],
    )
    assert restore_backup.main() == 4


def _restore_argv():
    return [
        "restore_backup.py",
        "--snapshot",
        "snapshot",
        "--sha256",
        "a" * 64,
        "--destination",
        "destination",
    ]


def test_published_staging_retained_is_exit_0_with_warning(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    def fail(*_args, **_kwargs):
        raise restore_backup.PublishedStagingRetained()

    monkeypatch.setattr(restore_backup, "restore_database", fail)
    monkeypatch.setattr(sys, "argv", _restore_argv())
    assert restore_backup.main() == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        "private staging retained and could not be removed"
        in captured.err
    )
    assert "destination" not in captured.err


def test_unconfirmed_publication_with_retained_staging_exits_4(
    monkeypatch, capsys
):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    def fail(*_args, **_kwargs):
        exc = restore_backup.PublishedUnconfirmed("published but unverified")
        exc.add_note("private_path_staging_retained")
        raise exc

    monkeypatch.setattr(restore_backup, "restore_database", fail)
    monkeypatch.setattr(sys, "argv", _restore_argv())
    assert restore_backup.main() == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Restore published unconfirmed" in captured.err
    assert "private staging retained and could not be removed" in captured.err


def test_timeout_with_retained_staging_warns_without_paths(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    def fail(*_args, **_kwargs):
        error = TimeoutError("SQLite backup timed out")
        error.add_note("private_path_staging_retained")
        raise error

    monkeypatch.setattr(restore_backup, "restore_database", fail)
    monkeypatch.setattr(sys, "argv", _restore_argv())
    assert restore_backup.main() == 1
    captured = capsys.readouterr()
    assert "Restore failed" in captured.err
    assert "private staging retained" in captured.err
    assert "snapshot" not in captured.err
    assert "destination" not in captured.err


def test_the_ledger_options_belong_together(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import restore_backup

    argv = _restore_argv()
    monkeypatch.setattr(sys, "argv", [*argv, "--ledger", "ledger.jsonl"])
    with pytest.raises(SystemExit) as stopped:
        restore_backup.main()
    assert stopped.value.code == 2
    assert "belong together" in capsys.readouterr().err
