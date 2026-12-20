import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from teamup_server.private_paths import (
    PrivatePathError,
    create_private_directory,
    require_private,
)

from tests._env import minimal_env


def test_created_directory_is_private(tmp_path):
    target = create_private_directory(tmp_path / "private")
    assert require_private(target) == target


def test_private_directory_is_accepted_and_unsafe_bits_are_refused(tmp_path):
    target = tmp_path / "ordinary"
    os.mkdir(target, 0o700)
    if sys.platform == "win32":
        with pytest.raises(PrivatePathError) as failure:
            require_private(target)
        assert failure.value.category in {
            "private_path_acl_unsafe",
            "private_path_owner_mismatch",
        }
        return
    assert require_private(target) == target
    os.chmod(target, 0o755)
    with pytest.raises(PrivatePathError) as failure:
        require_private(target)
    assert failure.value.category == "private_path_acl_unsafe"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_administrators_grant_is_refused(tmp_path):
    target = create_private_directory(tmp_path / "private")
    subprocess.run(
        ["icacls", str(target), "/grant", "Administrators:(OI)(CI)F"],
        check=True,
        capture_output=True,
        env=minimal_env(),
    )
    with pytest.raises(PrivatePathError) as failure:
        require_private(target)
    assert failure.value.category == "private_path_acl_unsafe"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_accounts_refuses_an_unsafe_directory_without_creating_the_database(tmp_path):
    import subprocess

    unsafe = tmp_path / "unsafe"
    os.mkdir(unsafe, 0o700)
    database = unsafe / "teamup.sqlite3"
    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "accounts", "--db", str(database), "list"],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert result.returncode != 0
    assert "private_path_acl_unsafe" in result.stderr
    assert not database.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_maintenance_notice_store_uses_the_private_directory(tmp_path):
    from teamup_server.maintenance_notices import MaintenanceNotices

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    store = MaintenanceNotices(database)
    assert store.current() is None
    assert store._storage_path(create=True).exists()

    unsafe = tmp_path / "unsafe"
    os.mkdir(unsafe, 0o700)
    with pytest.raises(Exception) as failure:
        MaintenanceNotices(unsafe / "teamup.sqlite3").current()
    assert "private_path_acl_unsafe" in str(failure.value)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_snapshot_and_restore_round_trip_in_a_private_directory(tmp_path):
    import hashlib
    import sqlite3
    import subprocess

    root = Path(__file__).resolve().parents[4]
    private = create_private_directory(tmp_path / "private")
    live = private / "live.sqlite3"
    with sqlite3.connect(live) as connection:
        connection.execute("CREATE TABLE t(x)")
    snapshot = private / "snapshot.sqlite3"
    created = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "ops" / "snapshot_sqlite.py"),
            str(live),
            str(snapshot),
        ],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert created.returncode == 0, created.stderr
    digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    restored = private / "restored.sqlite3"
    restored_run = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "ops" / "restore_backup.py"),
            "--snapshot",
            str(snapshot),
            "--sha256",
            digest,
            "--destination",
            str(restored),
        ],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert restored_run.returncode == 0, restored_run.stderr
    assert restored.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_server_starts_from_a_private_directory_and_refuses_an_unsafe_one(tmp_path):
    import socket
    import subprocess
    import time

    private = create_private_directory(tmp_path / "private")
    (private / ".teamup-first-setup").touch()
    database = private / "teamup.sqlite3"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "teamup_server.main",
            "--db",
            str(database),
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=minimal_env(),
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with socket.socket() as connection:
                if connection.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            raise AssertionError(server.stdout.read() if server.stdout else "no server")
    finally:
        server.terminate()
        server.wait(timeout=10)

    unsafe = tmp_path / "unsafe"
    os.mkdir(unsafe, 0o700)
    refused = subprocess.run(
        [
            sys.executable,
            "-m",
            "teamup_server.main",
            "--db",
            str(unsafe / "teamup.sqlite3"),
            "--port",
            str(port),
        ],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
        timeout=15,
    )
    assert refused.returncode != 0
    assert "private_path_acl_unsafe" in refused.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_archive_directory_is_created_privately(tmp_path):
    from teamup_server.main import _require_windows_database

    private = create_private_directory(tmp_path / "private")
    (private / ".teamup-first-setup").touch()
    archive = private / "archive"
    _require_windows_database(private / "teamup.sqlite3", archive, allow_create=True)
    assert require_private(archive) == archive


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_provision_and_verify_commands(tmp_path):
    import subprocess

    target = tmp_path / "private"
    provision = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "provision", "--path", str(target)],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert provision.returncode == 0, provision.stderr
    verify = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "verify", "--path", str(target)],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert verify.returncode == 0, verify.stderr
    (target / "file").write_text("x")
    occupied = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "provision", "--path", str(target)],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert occupied.returncode != 0
    assert "private_path_exists" in occupied.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_verify_refuses_an_unsafe_descendant(tmp_path):
    import subprocess

    target = create_private_directory(tmp_path / "private")
    child = target / "child.sqlite3"
    child.touch()
    subprocess.run(
        ["icacls", str(child), "/grant", "Administrators:F"],
        check=True,
        capture_output=True,
        env=minimal_env(),
    )
    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "verify", "--path", str(target)],
        check=False,
        capture_output=True,
        env=minimal_env(),
        text=True,
    )
    assert result.returncode != 0
    assert "private_path_acl_unsafe" in result.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_identity_read_errors_become_a_stable_cli_value(monkeypatch):
    from teamup_server import main as server_main
    from teamup_server.private_paths import PrivatePathError

    def fail(_path):
        raise PrivatePathError("private_path_acl_unavailable")

    monkeypatch.setattr(server_main, "private_identity", fail)
    with pytest.raises(ValueError) as failure:
        server_main._recheck_windows_identity({"db": (1, 2)}, Path("db"))
    assert str(failure.value) == "private_path_acl_unavailable"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_guard_blocks_replacement_until_close(tmp_path):
    from teamup_core import Collaboration
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    core = Collaboration(database, {}, storage_guard=WindowsStorageGuard(), allow_create=True)
    try:
        with pytest.raises(OSError):
            os.rename(database, private / "moved.sqlite3")
    finally:
        core.close()
    os.rename(database, private / "moved.sqlite3")
    assert (private / "moved.sqlite3").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_closed_collaboration_refuses_new_operations(tmp_path):
    from teamup_core import Collaboration, CollaborationError
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    core = Collaboration(
        private / "teamup.sqlite3", {},
        storage_guard=WindowsStorageGuard(), allow_create=True,
    )
    core.close()
    core.close()
    with pytest.raises(CollaborationError) as failure, core._transaction():
        pass
    assert failure.value.code == "storage_closed"


def test_constructor_releases_the_guard_when_verification_fails(tmp_path):
    from teamup_core import Collaboration
    from teamup_server.private_paths import PrivatePathError

    closed = []

    class Storage:
        path = tmp_path / "teamup.sqlite3"

        def verify(self):
            raise PrivatePathError("private_path_acl_unavailable")

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    with pytest.raises(PrivatePathError):
        Collaboration(Storage.path, {}, storage_guard=Guard(), allow_create=True)
    assert closed == [True]


def test_constructor_closes_the_guard_on_connect_failure(tmp_path):
    from teamup_core import Collaboration

    closed = []
    database = tmp_path / "not-a-database"
    database.mkdir()

    class Storage:
        path = database

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    with pytest.raises((OSError, sqlite3.OperationalError, ValueError, Exception)):
        Collaboration(database, {}, storage_guard=Guard())
    assert closed == [True]


def test_close_timeout_keeps_the_guard_and_refuses_new_work(tmp_path):
    import threading
    import time

    from teamup_core import Collaboration, CollaborationError

    closed = []
    entered = threading.Event()

    class Storage:
        path = tmp_path / "teamup.sqlite3"

        def verify(self):
            if entered.is_set():
                time.sleep(0.2)

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    core = Collaboration(Storage.path, {}, storage_guard=Guard(), allow_create=True)
    entered.set()
    # Hold one transaction open while close waits.
    started = threading.Event()

    def hold():
        with core._transaction():
            started.set()
            time.sleep(0.2)

    thread = threading.Thread(target=hold)
    thread.start()
    started.wait(1)
    assert core.close(timeout=0.01) is False
    assert closed == []
    with pytest.raises(CollaborationError) as failure, core._transaction():
        pass
    assert failure.value.code == "storage_closed"
    thread.join()
    assert core.close(timeout=1) is False
    assert closed == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_first_setup_marker_is_consumed_once(tmp_path):
    import subprocess

    from teamup_server.main import _require_windows_database

    target = tmp_path / "private"
    subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "provision", "--path", str(target)],
        check=False,
        capture_output=True,
        text=True,
        env=minimal_env(),
    )
    assert (target / ".teamup-first-setup").exists()
    _require_windows_database(target / "teamup.sqlite3", allow_create=True)
    assert not (target / ".teamup-first-setup").exists()
    with pytest.raises(ValueError) as failure:
        _require_windows_database(target / "teamup.sqlite3")
    assert str(failure.value) == "private_path_marker_missing"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_migration_root_has_no_marker(tmp_path):
    import subprocess

    from teamup_server.main import _require_windows_database

    target = tmp_path / "migration"
    subprocess.run(
        [
            sys.executable, "-m", "teamup_server.main", "provision",
            "--path", str(target), "--for-migration",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=minimal_env(),
    )
    assert not (target / ".teamup-first-setup").exists()
    with pytest.raises(ValueError) as failure:
        _require_windows_database(target / "teamup.sqlite3")
    assert str(failure.value) == "private_path_marker_missing"


def test_existing_only_never_creates_a_missing_database(tmp_path):
    from teamup_core import Collaboration, CollaborationError

    acquired = []
    closed = []

    class Storage:
        path = tmp_path / "teamup.sqlite3"

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            acquired.append(create)
            return Storage()

    with pytest.raises(CollaborationError) as failure:
        Collaboration(Storage.path, {}, storage_guard=Guard(), allow_create=False)
    assert failure.value.code == "private_path_database_missing"
    assert acquired == [] and closed == []
    assert not Storage.path.exists()
