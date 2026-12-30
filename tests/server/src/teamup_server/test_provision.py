"""A folder from ``provision`` passes ``verify``, and ``verify`` stays strict (#995).

``provision`` leaves a marker for the first start in the folder it makes. The marker has to be as
private as the folder, whatever the system's default permissions are. ``verify`` must not learn
to look away: it still refuses everything that others could use, the marker included.
"""

import os
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, contextmanager

import pytest
from teamup_server.main import main

from tests._env import PROCESS_START_TIMEOUT, minimal_env

MARKER = ".teamup-first-setup"
WINDOWS = sys.platform == "win32"
posix_only = pytest.mark.skipif(WINDOWS, reason="POSIX mode bits and owners")
# The default permissions belong to a process, so each command sets them before it starts.
COMMAND = """
import os, sys
os.umask(int(sys.argv.pop(1), 8))
from teamup_server.main import main
sys.argv[0] = "teamup-server"
main()
"""


def argv(umask, *arguments):
    return [sys.executable, "-c", COMMAND, umask, *map(str, arguments)]


def run(*arguments, umask="0022"):
    return subprocess.run(
        argv(umask, *arguments), env=minimal_env(), capture_output=True, text=True,
        check=False, timeout=PROCESS_START_TIMEOUT,
    )


def provision(path, *options, umask="0022"):
    result = run("provision", "--path", path, *options, umask=umask)
    assert (result.returncode, result.stdout.strip()) == (0, "ok"), result.stderr
    return path


def assert_verified(path):
    result = run("verify", "--path", path)
    assert (result.returncode, result.stdout.strip()) == (0, "ok"), result.stderr


def assert_refused(path, category):
    result = run("verify", "--path", path)
    assert result.returncode != 0 and "ok" not in result.stdout.split()
    assert category in result.stderr and "Traceback" not in result.stderr, result.stderr


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@contextmanager
def server(folder, log, umask="0022"):
    """The Server on the folder's database, once it accepts connections."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with log.open("wb") as output:
        child = subprocess.Popen(
            argv(umask, "--db", folder / "teamup.sqlite3", "--port", port),
            env=minimal_env(), stdin=subprocess.DEVNULL, stdout=output, stderr=output,
        )
        try:
            deadline = time.monotonic() + PROCESS_START_TIMEOUT
            while True:
                assert child.poll() is None and time.monotonic() < deadline, log.read_text("utf-8", "replace")
                with socket.socket() as connection:
                    connection.settimeout(1)
                    if connection.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.1)
            yield
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=10)


# --- A new folder ----------------------------------------------------------------------------------


@pytest.mark.parametrize("umask", ["0000", "0002", "0022", "0077"])
def test_a_new_folder_passes_verify_without_another_step(tmp_path, umask):
    folder = provision(tmp_path / "private", umask=umask)
    assert [entry.name for entry in folder.iterdir()] == [MARKER]
    assert_verified(folder)
    if not WINDOWS:
        assert (mode(folder), mode(folder / MARKER)) == (0o700, 0o600)


@pytest.mark.parametrize("umask", ["0002", "0022", "0077"])
def test_a_new_folder_still_passes_after_the_first_start(tmp_path, umask):
    folder = provision(tmp_path / "private", umask=umask)
    with server(folder, tmp_path / "first.log", umask):
        pass
    assert (folder / "teamup.sqlite3").is_file()
    assert_verified(folder)
    if WINDOWS:  # Elsewhere the first start has never used the marker up.
        assert not (folder / MARKER).exists()


def test_a_folder_for_a_migration_is_empty_and_passes(tmp_path):
    folder = provision(tmp_path / "private", "--for-migration", umask="0002")
    assert list(folder.iterdir()) == []
    assert_verified(folder)


def test_provision_leaves_a_folder_that_exists_alone(tmp_path):
    folder = provision(tmp_path / "private")
    (folder / MARKER).unlink()
    result = run("provision", "--path", folder)
    assert result.returncode != 0 and "private_path_exists" in result.stderr
    assert list(folder.iterdir()) == []


# --- What verify refuses ---------------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize("name", [MARKER, "teamup.sqlite3", "archive/old.sqlite3"])
def test_a_file_that_others_can_use_is_refused(tmp_path, name):
    folder = provision(tmp_path / "private", umask="0077")
    file = folder / name
    file.parent.mkdir(mode=0o700, exist_ok=True)
    file.touch(mode=0o600)
    assert_verified(folder)
    for bits in (0o640, 0o620, 0o610, 0o604, 0o602, 0o601):
        file.chmod(bits)
        assert_refused(folder, "private_path_acl_unsafe")
        assert mode(file) == bits, "verify changed what it was asked to check"


@posix_only
@pytest.mark.parametrize("inner", [False, True], ids=["root", "inside"])
def test_a_folder_that_others_can_use_is_refused(tmp_path, inner):
    root = provision(tmp_path / "private", umask="0077")
    folder = root / "archive" if inner else root
    folder.mkdir(mode=0o700, exist_ok=True)
    assert_verified(root)
    for bits in (0o750, 0o710, 0o705, 0o701, 0o777):
        folder.chmod(bits)
        assert_refused(root, "private_path_acl_unsafe")
        assert mode(folder) == bits, "verify changed what it was asked to check"


@posix_only
@pytest.mark.parametrize("name", [".", MARKER, "teamup.sqlite3"])
def test_a_foreign_owner_is_refused(tmp_path, monkeypatch, capsys, name):
    """Giving a file away needs root, so the system only says that it belongs to somebody else."""
    folder = provision(tmp_path / "private", umask="0077")
    (folder / "teamup.sqlite3").touch(mode=0o600)
    monkeypatch.setattr(sys, "argv", ["teamup-server", "verify", "--path", str(folder)])
    main()
    assert capsys.readouterr().out.strip() == "ok"

    foreign = os.lstat(folder / name)

    def told(real):
        def ask(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if (info.st_dev, info.st_ino) != (foreign.st_dev, foreign.st_ino):
                return info
            return os.stat_result([*info[:4], info.st_uid + 1, *info[5:]])
        return ask

    for call in ("stat", "lstat", "fstat"):
        monkeypatch.setattr(os, call, told(getattr(os, call)))
    with pytest.raises(SystemExit) as stopped:
        main()
    monkeypatch.undo()
    assert stopped.value.code != 0
    answer = capsys.readouterr()
    assert "private_path_owner_mismatch" in answer.err and answer.out == ""


@posix_only
def test_a_link_in_place_of_the_marker_is_refused(tmp_path):
    folder = provision(tmp_path / "private", umask="0077")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.touch(mode=0o600)
    (folder / MARKER).unlink()
    (folder / MARKER).symlink_to(elsewhere)
    assert_refused(folder, "private_path_reparse")


# --- A folder from an earlier version --------------------------------------------------------------


@posix_only
def test_a_folder_from_an_earlier_version_works_as_before(tmp_path):
    """It has a marker that others can read. The Server doesn't mind, and ``verify`` still does."""
    folder = provision(tmp_path / "private", umask="0077")
    (folder / MARKER).chmod(0o644)
    assert_refused(folder, "private_path_acl_unsafe")
    database = folder / "teamup.sqlite3"
    with server(folder, tmp_path / "first.log"):
        pass
    with closing(sqlite3.connect(database)) as db:
        tables = db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        db.execute("CREATE TABLE kept_by_this_test (value)")
        db.commit()
    assert tables[0] > 0
    before = os.stat(database).st_ino
    with server(folder, tmp_path / "second.log"):
        pass
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(*) FROM kept_by_this_test").fetchone() == (0,)
    assert (os.stat(database).st_ino, mode(database)) == (before, 0o600)
    # What the owner can do about the marker is enough.
    if (folder / MARKER).exists():
        (folder / MARKER).chmod(0o600)
    assert_verified(folder)
