import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_server import private_paths

from scripts.ops import check_windows_migration, snapshot_sqlite
from tests._env import PROCESS_START_TIMEOUT, minimal_env

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/ops/snapshot_sqlite.py"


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


def run_snapshot(source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(source), str(destination)],
        check=False,
        capture_output=True,
        text=True,
        timeout=PROCESS_START_TIMEOUT,
    )


def test_copies_commits_in_live_wal_to_private_standalone_file(tmp_path):
    source = tmp_path / ("live with spaces #.db" if WINDOWS else "live with spaces #?.db")
    destination = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("CREATE TABLE messages (body TEXT)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        writer.execute("INSERT INTO messages VALUES ('committed in WAL')")
        writer.commit()
        writer.execute("INSERT INTO messages VALUES ('uncommitted')")
        assert source.with_name(source.name + "-wal").stat().st_size > 0

        result = run_snapshot(source, destination)

        assert result.returncode == 0, result.stderr
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert_private(destination)
        with closing(
            sqlite3.connect(destination.as_uri() + "?mode=ro", uri=True)
        ) as copy:
            assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
            assert copy.execute("SELECT body FROM messages").fetchall() == [
                ("committed in WAL",),
            ]
        assert not destination.with_name(destination.name + "-wal").exists()


def write_between_steps(monkeypatch, source: Path, commits: int) -> list[int]:
    """Commit from another connection each time the copy looks at the clock, `commits` times.

    The copy looks once after every step, so the order is fixed. The time is up after the last.
    """
    done: list[int] = []

    def clock() -> float:
        if len(done) >= commits:
            return float("inf")
        with closing(sqlite3.connect(source, timeout=0)) as writer, writer:
            writer.execute("INSERT INTO messages VALUES (x'00')")
        done.append(1)
        return 0

    monkeypatch.setattr(snapshot_sqlite, "monotonic", clock)
    return done


def large_source(tmp_path: Path, journal_mode: str) -> Path:
    source = tmp_path / "live.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("PRAGMA page_size = 4096")  # The number of steps depends on it.
        writer.execute(f"PRAGMA journal_mode = {journal_mode}")
        writer.execute("CREATE TABLE messages (body BLOB)")
        writer.executemany("INSERT INTO messages VALUES (zeroblob(?))", [(1024 * 1024,)] * 8)
    return source


def test_commits_during_the_copy_do_not_start_it_over(tmp_path, monkeypatch):
    # SQLite starts an online copy over at each commit of another connection, so the copy of
    # a busy Server never ended. Eight steps are enough here; forty commits would allow more.
    source = large_source(tmp_path, "WAL")
    copy = tmp_path / "copy.db"
    commits = write_between_steps(monkeypatch, source, commits=40)

    snapshot_sqlite.copy_database(source, copy, timeout_seconds=1)

    assert 8 <= len(commits) < 40
    with closing(sqlite3.connect(copy)) as result:
        copied = result.execute("SELECT count(*) FROM messages").fetchone()[0]
    # One moment of the database: the first look at the clock comes before the copy begins.
    assert copied == 8 + 1


def test_the_copy_does_not_block_writers_of_a_database_without_wal(tmp_path, monkeypatch):
    # There a held read lock would make every commit wait for the end of the copy.
    source = large_source(tmp_path, "DELETE")
    commits = write_between_steps(monkeypatch, source, commits=5)

    with pytest.raises(TimeoutError):
        snapshot_sqlite.copy_database(source, tmp_path / "copy.db", timeout_seconds=1)

    assert len(commits) == 5


def test_existing_snapshot_stays_intact(tmp_path):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE messages (body TEXT)")
    assert run_snapshot(source, destination).returncode == 0
    original = destination.read_bytes()
    with closing(sqlite3.connect(source)) as db:
        db.execute("INSERT INTO messages VALUES ('new commit')")
        db.commit()

    result = run_snapshot(source, destination)

    assert result.returncode != 0
    assert "destination already exists" in result.stderr.lower()
    assert destination.read_bytes() == original


@pytest.mark.parametrize("source_bytes", [None, b"", b"not a SQLite database"])
def test_invalid_source_leaves_no_snapshot_or_temporary_files(tmp_path, source_bytes):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    if source_bytes is not None:
        source.write_bytes(source_bytes)

    result = run_snapshot(source, destination)

    assert result.returncode != 0
    assert "snapshot failed" in result.stderr.lower()
    assert set(tmp_path.iterdir()) == ({source} if source_bytes is not None else set())


def test_foreign_key_damage_is_not_published(tmp_path):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.executescript("""
            PRAGMA foreign_keys = OFF;
            CREATE TABLE parent (id INTEGER PRIMARY KEY);
            CREATE TABLE child (parent_id INTEGER REFERENCES parent (id));
            INSERT INTO child VALUES (123);
        """)

    result = run_snapshot(source, destination)

    assert result.returncode != 0
    assert "foreign key check failed" in result.stderr.lower()
    assert list(tmp_path.iterdir()) == [source]


def test_rejects_shared_staging_directory(tmp_path):
    source = tmp_path / "live.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE messages (body TEXT)")
    public = tmp_path / "shared"
    public.mkdir(mode=0o755)

    result = run_snapshot(source, public / "snapshot.sqlite3")

    assert result.returncode != 0
    assert any(reason in result.stderr.lower() for reason in NOT_PRIVATE)
    assert list(public.iterdir()) == []


def test_directory_sync_failure_does_not_leave_published_snapshot(
    tmp_path, monkeypatch
):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE messages (body TEXT)")

    real_fsync = os.fsync

    def fail_directory_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("simulated directory sync failure")
        real_fsync(fd)

    monkeypatch.setattr(snapshot_sqlite.os, "fsync", fail_directory_sync)
    with pytest.raises(OSError, match="simulated directory sync failure"):
        snapshot_sqlite.snapshot_database(source, destination)
    assert set(tmp_path.iterdir()) == {source}


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_destination_sidecar_blocks_publication(tmp_path, suffix):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE messages (body TEXT)")
    sidecar = destination.with_name(destination.name + suffix)
    sidecar.symlink_to(tmp_path / "unavailable")

    result = run_snapshot(source, destination)

    assert result.returncode != 0
    assert "destination has an existing sqlite sidecar" in result.stderr.lower()
    assert not destination.exists()
    assert sidecar.is_symlink()


def test_validation_obeys_snapshot_deadline(tmp_path, monkeypatch):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("CREATE TABLE messages (body TEXT)")
        db.executemany("INSERT INTO messages VALUES (?)", [("message",)] * 3000)
    times = iter((0, 0))
    monkeypatch.setattr(snapshot_sqlite, "monotonic", lambda: next(times, 2))

    with pytest.raises(TimeoutError, match="SQLite snapshot deadline exceeded"):
        snapshot_sqlite.snapshot_database(source, destination, timeout_seconds=1)

    assert set(tmp_path.iterdir()) == {source}


def test_published_unconfirmed_maps_to_exit_4(monkeypatch):
    def fail(*_args, **_kwargs):
        raise snapshot_sqlite.PublishedUnconfirmed("destination published")

    monkeypatch.setattr(snapshot_sqlite, "snapshot_database", fail)
    monkeypatch.setattr(sys, "argv", ["snapshot_sqlite.py", "source", "destination"])
    assert snapshot_sqlite.main() == 4


def test_timeout_with_retained_staging_warns_without_paths(monkeypatch, capsys):
    def fail(*_args, **_kwargs):
        error = TimeoutError("SQLite snapshot deadline exceeded")
        error.add_note("private_path_staging_retained")
        raise error

    monkeypatch.setattr(snapshot_sqlite, "snapshot_database", fail)
    monkeypatch.setattr(sys, "argv", ["snapshot_sqlite.py", "source", "destination"])
    assert snapshot_sqlite.main() == 1
    captured = capsys.readouterr()
    assert "Snapshot failed" in captured.err
    assert "Private staging was retained" in captured.err
    assert "source" not in captured.err
    assert "destination" not in captured.err


# From here on: only a definite "not found" means that a file is absent (#844).

SUFFIXES = ["-journal", "-wal", "-shm"]
# Access denied, no system resources, and two that Path.exists() reads as "no" on
# every Python version: network path not found and device not ready.
WINDOWS_ERRORS = [5, 1450, 53, 21]


def make_source(folder: Path) -> Path:
    source = folder / "live.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE messages (body TEXT)")
    source.chmod(0o600)
    return source


def make_unsafe(path: Path) -> None:
    """Let another account read the file, for real."""
    if WINDOWS:
        subprocess.run(
            ["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
            check=True, capture_output=True, env=minimal_env(),
        )
    else:
        path.chmod(0o644)


def contents(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


@pytest.fixture
def windows_branch(monkeypatch):
    """The Windows branch: the real one on Windows, elsewhere with stand-ins.

    The stand-in for the owner-only check is the POSIX one, and publication is a
    link that never replaces a name. What decides about absence is not replaced.
    """
    if WINDOWS:
        return

    class Held:
        def acquire(self, path, *, create):
            return self

        def verify(self):
            pass

        def close(self):
            pass

    class Publish(Held):
        def __init__(self, path, identity):
            self.path = path

        def rename_into(self, parent, name):
            os.link(self.path, self.path.with_name(name))
            os.unlink(self.path)

    monkeypatch.setattr(
        snapshot_sqlite, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr)
    )
    monkeypatch.setattr(
        private_paths, "require_windows_private", private_paths.require_private
    )
    monkeypatch.setattr(private_paths, "WindowsStorageGuard", Held)
    monkeypatch.setattr(
        private_paths, "open_windows_parent", lambda path: Held(), raising=False
    )
    monkeypatch.setattr(private_paths, "open_windows_publish_file", Publish, raising=False)


@pytest.mark.parametrize("error", ["EACCES", "EIO"])
@pytest.mark.parametrize("suffix", ["", *SUFFIXES])
def test_a_target_that_cannot_be_looked_at_stops_the_command(
    tmp_path, monkeypatch, capsys, failed_look, suffix, error
):
    source = make_source(tmp_path)
    destination = tmp_path / "snapshot.sqlite3"
    blocked = Path(f"{destination}{suffix}")
    blocked.write_bytes(b"old")
    before = contents(tmp_path)
    monkeypatch.setattr(sys, "argv", ["snapshot_sqlite.py", str(source), str(destination)])
    # Only the POSIX branch resolves the folder.
    failed_look(blocked if WINDOWS else blocked.resolve(), error)
    assert snapshot_sqlite.main() == 1
    message = capsys.readouterr().err
    assert "Snapshot failed" in message
    assert ("private_path_type" if WINDOWS else "injected") in message
    assert contents(tmp_path) == before


@pytest.mark.parametrize("error", WINDOWS_ERRORS)
def test_windows_checks_a_source_after_one_failed_look(
    tmp_path, windows_branch, failed_look, error
):
    source = make_source(tmp_path)
    make_unsafe(source)
    before = contents(tmp_path)
    failed_look(source, error, times=1)
    with pytest.raises(ValueError, match="^private_path_type$"):
        snapshot_sqlite.snapshot_database(source, tmp_path / "snapshot.sqlite3")
    assert contents(tmp_path) == before


@pytest.mark.parametrize("error", WINDOWS_ERRORS)
@pytest.mark.parametrize("suffix", ["", *SUFFIXES])
def test_windows_does_not_publish_next_to_a_file_it_cannot_look_at(
    tmp_path, windows_branch, failed_look, suffix, error
):
    source = make_source(tmp_path)
    destination = tmp_path / "snapshot.sqlite3"
    blocked = Path(f"{destination}{suffix}")
    blocked.write_bytes(b"old")
    before = contents(tmp_path)
    failed_look(blocked, error)
    with pytest.raises(ValueError, match="^private_path_type$"):
        snapshot_sqlite.snapshot_database(source, destination)
    assert contents(tmp_path) == before


def test_windows_normal_use_is_unchanged(tmp_path, windows_branch):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.sqlite3"
    with pytest.raises(ValueError, match="source database must be an existing regular file"):
        snapshot_sqlite.snapshot_database(source, destination)
    assert contents(tmp_path) == {}

    make_source(tmp_path)
    snapshot_sqlite.snapshot_database(source, destination)
    assert set(contents(tmp_path)) == {source.name, destination.name}
    published = destination.read_bytes()
    with pytest.raises(FileExistsError, match="destination already exists"):
        snapshot_sqlite.snapshot_database(source, destination)
    assert destination.read_bytes() == published

    for suffix in SUFFIXES:
        destination = tmp_path / f"next{suffix}.sqlite3"
        sidecar = Path(f"{destination}{suffix}")
        sidecar.write_bytes(b"old")
        with pytest.raises(FileExistsError, match="existing SQLite sidecar"):
            snapshot_sqlite.snapshot_database(source, destination)
        assert not destination.exists() and sidecar.read_bytes() == b"old"

    make_unsafe(source)
    with pytest.raises(ValueError, match="^private_path_acl_unsafe$"):
        snapshot_sqlite.snapshot_database(source, tmp_path / "unsafe.sqlite3")


@pytest.mark.parametrize("error", WINDOWS_ERRORS)
@pytest.mark.parametrize("after_removal", [False, True])
def test_windows_reports_a_copy_it_cannot_confirm_as_removed(
    tmp_path, monkeypatch, windows_branch, failed_look, after_removal, error
):
    source = make_source(tmp_path)

    def stop():
        (staging,) = tmp_path.glob(".teamup-snapshot-*.sqlite3")
        if after_removal:
            monkeypatch.setattr(Path, "unlink", lambda self: failed_look(self, error))
        else:
            failed_look(staging, error)
        raise ValueError("stopped before publication")

    with pytest.raises(ValueError, match="stopped") as failure:
        snapshot_sqlite.snapshot_database(
            source, tmp_path / "snapshot.sqlite3", before_publish=stop
        )
    assert getattr(failure.value, "__notes__", []) == ["private_path_staging_retained"]
    assert not (tmp_path / "snapshot.sqlite3").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows error numbers")
def test_a_look_that_windows_really_fails_does_not_mean_absent(tmp_path):
    """A name that Windows does not allow (123), which lexists reads as "no" too.

    Denying access to an existing file is not one: an elevated account with the
    backup privilege enabled, as on the CI runner, can look at it anyway.
    """
    source = tmp_path / "live|.db"
    with pytest.raises(OSError) as look:
        os.lstat(source)
    assert look.value.winerror not in (None, 2, 3)
    assert not os.path.lexists(source)
    before = list(tmp_path.iterdir())
    with pytest.raises(ValueError, match="^private_path_type$"):
        snapshot_sqlite.snapshot_database(source, tmp_path / "snapshot.sqlite3")
    assert list(tmp_path.iterdir()) == before


def answers(path, *looks) -> list:
    """What each look says about a name: absent, present or no answer."""
    found = []
    for absent in looks:
        try:
            found.append("absent" if absent(path) else "present")
        except (OSError, private_paths.PrivatePathError):
            found.append("no answer")
    return found


RULE = private_paths.name_is_absent


def posix_rule(path):
    return snapshot_sqlite.entry_mode(path) is None


def migration_rule(path):
    return check_windows_migration._size(path) is None


@pytest.mark.parametrize("name,answer", [
    ("missing", "absent"), ("missing/file", "absent"), ("file", "present"),
    ("empty", "present"), ("folder", "present"), ("link", "present"),
])
def test_the_three_looks_agree_on_real_files(tmp_path, name, answer):
    (tmp_path / "file").write_bytes(b"content")
    (tmp_path / "empty").touch()
    (tmp_path / "folder").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "file")
    assert answers(tmp_path / name, RULE, posix_rule, migration_rule) == [answer] * 3


def test_the_three_looks_never_call_a_broken_link_absent(tmp_path):
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    for name in ("dangling", "loop"):
        # The migration check needs the size, and a broken link has none.
        assert answers(tmp_path / name, RULE, posix_rule, migration_rule) == [
            "present", "present", "no answer",
        ]


@pytest.mark.parametrize("error,answer", [
    (2, "absent"), (3, "absent"), *((error, "no answer") for error in (
        "EACCES", "EIO", "ELOOP", "ENAMETOOLONG", *WINDOWS_ERRORS, 67, 123, 161, 1921,
    )),
])
def test_the_three_looks_agree_on_a_failed_look(tmp_path, failed_look, error, answer):
    path = tmp_path / "file"
    path.write_bytes(b"content")
    failed_look(path, error)
    assert answers(path, RULE, migration_rule) == [answer] * 2
    # entry_mode only runs on POSIX, which has no Windows numbers.
    if isinstance(error, str):
        assert answers(path, posix_rule) == [answer]
