import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_server import private_paths
from teamup_server.private_paths import (
    PrivatePathError,
    create_private_directory,
    require_private,
)

from tests._env import PROCESS_START_TIMEOUT, minimal_env, real_home_values


def test_created_directory_is_private(tmp_path):
    target = create_private_directory(tmp_path / "private")
    assert require_private(target) == target


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner SID check")
def test_require_private_reports_owner_mismatch_for_directory_and_file(
    tmp_path, monkeypatch
):
    directory = create_private_directory(tmp_path / "private")
    file = directory / "sidecar"
    file.write_text("notice", encoding="utf-8")
    assert require_private(directory) == directory
    assert require_private(file, directory=False) == file
    with monkeypatch.context() as patch:
        # The check is told the process runs as somebody else.
        administrators = private_paths._sid_bytes("S-1-5-32-544")
        patch.setattr(private_paths, "_current_sid", lambda: administrators)
        # The folder and the file themselves belong to another account.
        with pytest.raises(PrivatePathError) as failure:
            private_paths._windows_private(directory, directory=True)
        assert failure.value.category == "private_path_owner_mismatch"
        with pytest.raises(PrivatePathError) as failure:
            private_paths._windows_private(file, directory=False)
        assert failure.value.category == "private_path_owner_mismatch"
        # The folders above them are the real user's too, and they are checked
        # first: to this other account they are not trusted (#752).
        with pytest.raises(PrivatePathError) as failure:
            require_private(directory)
        assert failure.value.category == "private_path_acl_unsafe"
        assert failure.value.folder == str(tmp_path)
        with pytest.raises(PrivatePathError) as failure:
            require_private(file, directory=False)
        assert failure.value.category == "private_path_acl_unsafe"
        assert failure.value.folder == str(directory)
    assert require_private(directory) == directory
    assert require_private(file, directory=False) == file


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner SID check")
def test_a_private_root_owned_by_administrators_is_an_owner_mismatch(tmp_path):
    # The real state, with nothing faked: trusted parents, and a root and a
    # file that an elevated prompt left to Administrators.
    directory = create_private_directory(tmp_path / "private")
    file = directory / "sidecar"
    file.write_text("notice", encoding="utf-8")
    assert require_private(file, directory=False) == file

    def give(path, sid):
        return subprocess.run(
            ["icacls", str(path), "/setowner", f"*{sid}"],
            check=False, capture_output=True, env=minimal_env(), text=True,
        )

    def owner(path):
        return private_paths._parent_security(path)[0]

    administrators = private_paths._sid_bytes("S-1-5-32-544")
    try:
        if give(directory, "S-1-5-32-544").returncode != 0 or owner(directory) != administrators:
            pytest.skip("cannot give a folder to Administrators without elevation")
        with pytest.raises(PrivatePathError) as failure:
            require_private(directory)
        assert failure.value.category == "private_path_owner_mismatch"
        assert failure.value.folder == ""
        # The file is the user's, in a folder with a trusted owner: accepted.
        assert require_private(file, directory=False) == file
        assert give(file, "S-1-5-32-544").returncode == 0
        with pytest.raises(PrivatePathError) as failure:
            require_private(file, directory=False)
        assert failure.value.category == "private_path_owner_mismatch"
    finally:
        mine = private_paths._current_sid_string()
        restored = [give(path, mine).returncode for path in (file, directory)]
    assert restored == [0, 0]
    assert require_private(directory) == directory
    assert require_private(file, directory=False) == file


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
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while time.monotonic() < deadline and server.poll() is None:
            with socket.socket() as connection:
                if connection.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            server.kill()  # Reading a live process's pipe would wait forever.
            raise AssertionError(server.stdout.read() if server.stdout else "no server")
    finally:
        server.terminate()
        server.wait(timeout=10)
    # The database the Server created is itself private to its owner: on Windows this is
    # the ACL check, on POSIX mode 0o600 (test_contract.py's POSIX-only test).
    assert require_private(database, directory=False) == database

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
        timeout=PROCESS_START_TIMEOUT,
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


def test_constructor_closes_the_guard_on_connect_failure(tmp_path, monkeypatch):
    import teamup_core.collaboration as collaboration_module
    from teamup_core import Collaboration

    closed = []
    database = tmp_path / "teamup.sqlite3"
    injected = sqlite3.OperationalError("injected connect failure")

    class Storage:
        path = database

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    def fail_connect(*_args, **_kwargs):
        raise injected

    monkeypatch.setattr(collaboration_module.sqlite3, "connect", fail_connect)
    with pytest.raises(sqlite3.OperationalError) as failure:
        Collaboration(database, {}, storage_guard=Guard(), allow_create=True)
    assert failure.value is injected
    assert type(failure.value) is sqlite3.OperationalError
    assert str(failure.value) == "injected connect failure"
    assert closed == [True]


def _seed_database(root_path, private):
    from teamup_core import Collaboration
    from teamup_server.private_paths import WindowsStorageGuard

    (private / ".teamup-first-setup").touch()
    root_path.parent.mkdir(parents=True, exist_ok=True)
    core = Collaboration(
        root_path, {}, storage_guard=WindowsStorageGuard(), allow_create=True
    )
    core.close()
    return root_path


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_acquisition_refuses_a_different_nonempty_database(tmp_path):
    from teamup_core import Collaboration
    from teamup_server.main import _require_windows_database, _storage_guard
    from teamup_server.private_paths import PrivatePathError

    first = create_private_directory(tmp_path / "first")
    database = _seed_database(first / "teamup.sqlite3", first)
    setup = _require_windows_database(database)
    assert setup["db"] is not None
    second = create_private_directory(tmp_path / "second")
    replacement = _seed_database(second / "teamup.sqlite3", second)
    assert replacement.stat().st_size > 0
    os.replace(database, first / "original.sqlite3")
    os.replace(replacement, database)
    with pytest.raises(PrivatePathError) as failure:
        Collaboration(
            database,
            {},
            storage_guard=_storage_guard(setup),
            allow_create=bool(setup["allow_create"]),
        )
    assert failure.value.category == "private_path_identity_changed"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_first_setup_refuses_an_unexpected_file_at_acquisition(tmp_path):
    from teamup_core import Collaboration
    from teamup_server.main import _require_windows_database, _storage_guard
    from teamup_server.private_paths import PrivatePathError

    private = create_private_directory(tmp_path / "private")
    (private / ".teamup-first-setup").touch()
    database = private / "teamup.sqlite3"
    setup = _require_windows_database(database, allow_create=True)
    assert setup["allow_create"] is True
    database.write_bytes(b"unexpected")
    with pytest.raises(PrivatePathError) as failure:
        Collaboration(
            database,
            {},
            storage_guard=_storage_guard(setup),
            allow_create=bool(setup["allow_create"]),
        )
    assert failure.value.category == "private_path_identity_changed"
    assert database.read_bytes() == b"unexpected"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_create_app_requires_the_first_setup_marker(tmp_path):
    from teamup_server.main import create_app

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    with pytest.raises(ValueError) as failure:
        create_app(database)
    assert str(failure.value) == "private_path_marker_missing"
    assert not database.exists()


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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_verify_treats_a_vanished_sidecar_as_absent(tmp_path, monkeypatch):
    from teamup_server import private_paths
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    database.write_bytes(b"database")
    storage = WindowsStorageGuard().acquire(database, create=False)
    try:
        sidecar = private / "teamup.sqlite3-wal"
        sidecar.write_bytes(b"wal")
        real = private_paths._windows_sidecar_private
        vanished = []

        def disappear(path):
            if not vanished and str(path) == str(sidecar):
                vanished.append(True)
                sidecar.unlink()
            return real(path)

        monkeypatch.setattr(private_paths, "_windows_sidecar_private", disappear)
        storage.verify()
        assert vanished == [True]
        assert not sidecar.exists()
    finally:
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_verify_refuses_an_unsafe_sidecar(tmp_path):
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    database.write_bytes(b"database")
    sidecar = private / "teamup.sqlite3-wal"
    sidecar.write_bytes(b"wal")
    storage = WindowsStorageGuard().acquire(database, create=False)
    try:
        subprocess.run(
            ["icacls", str(sidecar), "/grant", "Administrators:F"],
            check=True,
            capture_output=True,
            env=minimal_env(),
        )
        with pytest.raises(PrivatePathError) as failure:
            storage.verify()
        assert failure.value.category == "private_path_acl_unsafe"
    finally:
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_held_parent_blocks_replacement_and_detects_acl_change(tmp_path):
    from teamup_server.private_paths import (
        open_windows_parent,
        private_identity,
    )

    root = create_private_directory(tmp_path / "root")
    parent = open_windows_parent(root)
    try:
        assert parent.identity == private_identity(root)
        parent.verify()
        moved = tmp_path / "moved"
        with pytest.raises(OSError):
            os.rename(root, moved)
        parent.verify()
        subprocess.run(
            ["icacls", str(root), "/grant", "Administrators:(OI)(CI)F"],
            check=True,
            capture_output=True,
            env=minimal_env(),
        )
        with pytest.raises(PrivatePathError) as failure:
            parent.verify()
        assert failure.value.category == "private_path_acl_unsafe"
    finally:
        parent.close()
    os.rename(root, tmp_path / "moved-after-close")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_publish_handle_refuses_staging_replacement_and_collision(tmp_path):
    from teamup_server.private_paths import (
        open_windows_parent,
        open_windows_publish_file,
        private_identity,
    )

    root = create_private_directory(tmp_path / "root")
    staging = root / "staging.tmp"
    staging.write_bytes(b"snapshot")
    staged_identity = private_identity(staging)
    parent = open_windows_parent(root)
    publish = open_windows_publish_file(staging, staged_identity)
    replacement = root / "replacement.tmp"
    try:
        replacement.write_bytes(b"other")
        with pytest.raises(OSError):
            os.replace(replacement, staging)
        destination = root / "snapshot.sqlite3"
        destination.write_bytes(b"existing")
        with pytest.raises(FileExistsError):
            publish.rename_into(parent, destination.name)
        assert destination.read_bytes() == b"existing"
    finally:
        publish.close()
        parent.close()
    assert staging.read_bytes() == b"snapshot"
    os.replace(replacement, staging)
    with pytest.raises(PrivatePathError) as failure:
        open_windows_publish_file(staging, staged_identity)
    assert failure.value.category == "private_path_identity_changed"


def test_guarded_existing_database_busy_category(tmp_path, monkeypatch):
    import teamup_core.collaboration as collaboration_module
    from teamup_core import Collaboration, CollaborationError

    closed = []
    database = tmp_path / "teamup.sqlite3"
    database.write_bytes(b"not empty")

    class Storage:
        path = database

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY

    def fail_connect(*_args, **_kwargs):
        raise busy

    monkeypatch.setattr(collaboration_module.sqlite3, "connect", fail_connect)
    with pytest.raises(CollaborationError) as failure:
        Collaboration(database, {}, storage_guard=Guard(), allow_create=False)
    assert failure.value.code == "private_path_database_busy"
    assert closed == [True]


def test_guarded_existing_zero_length_database_is_refused(tmp_path):
    from teamup_core import Collaboration, CollaborationError

    closed = []
    database = tmp_path / "teamup.sqlite3"
    database.touch()

    class Storage:
        path = database

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    with pytest.raises(CollaborationError) as failure:
        Collaboration(database, {}, storage_guard=Guard(), allow_create=False)
    assert failure.value.code == "private_path_database_uninitialized"
    assert closed == [True]
    assert database.stat().st_size == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_staging_cleanup_tries_every_entry_and_reports_retained(tmp_path):
    from teamup_server.private_paths import private_tempdir

    root = create_private_directory(tmp_path / "root")
    with (
        pytest.raises(PrivatePathError) as failure,
        private_tempdir(root) as staging,
    ):
        (staging / "first.tmp").write_bytes(b"one")
        (staging / "second.tmp").write_bytes(b"two")
        held = open(staging / "second.tmp", "rb")  # noqa: SIM115
    assert failure.value.category == "private_path_staging_retained"
    retained = [child for child in root.iterdir() if child.is_dir()]
    assert len(retained) == 1
    assert not (retained[0] / "first.tmp").exists()
    assert (retained[0] / "second.tmp").exists()
    held.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_staging_cleanup_failure_preserves_active_error_without_paths(tmp_path):
    from teamup_server.private_paths import private_tempdir

    root = create_private_directory(tmp_path / "root")
    with pytest.raises(ValueError) as failure, private_tempdir(root) as staging:
        (staging / "locked.tmp").write_bytes(b"one")
        held = open(staging / "locked.tmp", "rb")  # noqa: SIM115
        raise ValueError("original failure")
    try:
        assert str(failure.value) == "original failure"
        notes = getattr(failure.value, "__notes__", [])
        assert notes == ["private_path_staging_retained"]
        assert str(root) not in " ".join(notes)
    finally:
        held.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_snapshot_refuses_parent_acl_change_before_publication(tmp_path):
    from scripts.ops import snapshot_sqlite

    root = create_private_directory(tmp_path / "root")
    source = root / "live.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t(x)")
    destination = root / "snapshot.sqlite3"

    def tamper():
        subprocess.run(
            ["icacls", str(root), "/grant", "Administrators:(OI)(CI)F"],
            check=True,
            capture_output=True,
            env=minimal_env(),
        )

    with pytest.raises(ValueError) as failure:
        snapshot_sqlite.snapshot_database(
            source, destination, before_publish=tamper
        )
    assert str(failure.value) == "private_path_acl_unsafe"
    assert not destination.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_snapshot_post_publish_verify_failure_is_unconfirmed(tmp_path, monkeypatch):
    from teamup_server import private_paths

    from scripts.ops import snapshot_sqlite

    root = create_private_directory(tmp_path / "root")
    source = root / "live.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t(x)")
    destination = root / "snapshot.sqlite3"
    real_verify = private_paths.WindowsPrivateParent.verify
    calls = []

    def flaky_verify(self):
        calls.append(True)
        if len(calls) == 2:
            raise private_paths.PrivatePathError("private_path_acl_unsafe")
        real_verify(self)

    monkeypatch.setattr(private_paths.WindowsPrivateParent, "verify", flaky_verify)
    with pytest.raises(snapshot_sqlite.PublishedUnconfirmed):
        snapshot_sqlite.snapshot_database(source, destination)
    assert calls == [True, True]
    assert destination.exists()
    assert not any(
        child.name.startswith(".teamup-snapshot-") for child in root.iterdir()
    )


def test_guarded_inspection_io_failure_has_its_own_category(tmp_path, monkeypatch):
    import teamup_core.collaboration as collaboration_module
    from teamup_core import Collaboration, CollaborationError

    closed = []
    database = tmp_path / "teamup.sqlite3"
    database.write_bytes(b"not empty")

    class Storage:
        path = database

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    failure = sqlite3.OperationalError("disk I/O error")
    failure.sqlite_errorcode = sqlite3.SQLITE_IOERR

    def fail_connect(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(collaboration_module.sqlite3, "connect", fail_connect)
    with pytest.raises(CollaborationError) as caught:
        Collaboration(database, {}, storage_guard=Guard(), allow_create=False)
    assert caught.value.code == "private_path_database_unreadable"
    assert closed == [True]


def test_close_drains_an_admitted_top_level_write(tmp_path):
    import threading
    import time

    from teamup_core import Collaboration

    closed = []

    class Storage:
        path = tmp_path / "teamup.sqlite3"

        def verify(self):
            return None

        def close(self):
            closed.append(True)

    class Guard:
        def acquire(self, path, *, create):
            return Storage()

    core = Collaboration(Storage.path, {}, storage_guard=Guard(), allow_create=True)
    entered = threading.Event()
    release = threading.Event()
    outcome = []

    def write():
        import teamup_core.collaboration as collaboration_module

        try:
            with core._transaction(write=True) as connection:
                connection.execute("CREATE TABLE IF NOT EXISTS probe(x)")
                token = core._command_transaction.set(
                    collaboration_module._CommandTransaction(connection, set())
                )
                try:
                    entered.set()
                    release.wait(5)
                    with core._transaction(write=True) as nested:
                        nested.execute("INSERT INTO probe VALUES (1)")
                finally:
                    core._command_transaction.reset(token)
            outcome.append("committed")
        except BaseException as exc:  # noqa: BLE001  # pragma: no cover - diagnostic
            outcome.append(exc)

    thread = threading.Thread(target=write)
    thread.start()
    assert entered.wait(5)
    closer = threading.Thread(target=lambda: outcome.append(("closed", core.close(5))))
    closer.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and core._storage_state != "closing":
        time.sleep(0.01)
    assert core._storage_state == "closing"
    release.set()
    thread.join(5)
    closer.join(5)
    assert outcome[0] == "committed"
    assert ("closed", True) in outcome
    assert closed == [True]
    with closing(sqlite3.connect(Storage.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM probe").fetchone() == (1,)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_snapshot_refuses_parent_or_staging_swap_at_publication(tmp_path):
    from scripts.ops import snapshot_sqlite

    def prepare(name):
        root = create_private_directory(tmp_path / name)
        source = root / "live.db"
        with sqlite3.connect(source) as connection:
            connection.execute("CREATE TABLE t(x)")
        return root, source

    root, source = prepare("parent-swap")
    moved = tmp_path / "moved-parent"
    destination = root / "snapshot.sqlite3"

    def swap_parent():
        os.rename(root, moved)

    with pytest.raises(PermissionError):
        snapshot_sqlite.snapshot_database(
            source, destination, before_publish=swap_parent
        )
    assert root.is_dir() and not moved.exists()
    assert not destination.exists()
    assert not any(
        child.name.startswith(".teamup-snapshot-") for child in root.iterdir()
    )

    root, source = prepare("staging-swap")
    destination = root / "snapshot.sqlite3"
    replacement = root / "replacement.tmp"
    replacement.write_bytes(b"replacement")

    def swap_staging():
        for child in root.iterdir():
            if child.name.startswith(".teamup-snapshot-"):
                os.replace(replacement, child)

    with pytest.raises(PermissionError):
        snapshot_sqlite.snapshot_database(
            source, destination, before_publish=swap_staging
        )
    assert not destination.exists()
    assert replacement.read_bytes() == b"replacement"
    assert not any(
        child.name.startswith(".teamup-snapshot-") for child in root.iterdir()
    )


@pytest.mark.parametrize(
    "failure", [None, PrivatePathError("private_path_acl_unavailable")]
)
@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_verify_treats_sidecar_deleted_after_open_as_absent(
    tmp_path, monkeypatch, failure
):
    from teamup_server import private_paths
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    database.write_bytes(b"database")
    storage = WindowsStorageGuard().acquire(database, create=False)
    try:
        sidecar = private / "teamup.sqlite3-wal"
        sidecar.write_bytes(b"wal")
        real = private_paths._windows_private_handle
        real_sidecar = private_paths._windows_sidecar_private
        deleted = []
        checking_sidecar = []

        def wrapped_sidecar(path):
            checking_sidecar.append(True)
            try:
                return real_sidecar(path)
            finally:
                checking_sidecar.pop()

        def delete_after_open(handle, *, directory):
            if checking_sidecar and not deleted:
                # The sidecar check opens with delete sharing, so deletion can
                # begin while this handle is open.
                deleted.append(True)
                sidecar.unlink()
                if failure is not None:
                    raise PrivatePathError(failure.category)
                return real(handle, directory=directory)
            return real(handle, directory=directory)

        monkeypatch.setattr(
            private_paths, "_windows_sidecar_private", wrapped_sidecar
        )
        monkeypatch.setattr(
            private_paths, "_windows_private_handle", delete_after_open
        )
        storage.verify()
        assert deleted == [True]
        assert not sidecar.exists()
    finally:
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_restore_preserves_a_private_path_category(tmp_path, monkeypatch):
    import hashlib

    from teamup_server.private_paths import create_private_directory

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[4] / "scripts" / "ops")
    )
    import restore_backup

    root = create_private_directory(tmp_path / "private")
    source = root / "snapshot.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t(x)")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    def refuse(*_args, **_kwargs):
        raise ValueError("private_path_identity_changed")

    monkeypatch.setattr(restore_backup, "snapshot_database", refuse)
    with pytest.raises(restore_backup.RestoreError) as failure:
        restore_backup.restore_database(
            source, root / "restored.sqlite3", digest, 5
        )
    assert str(failure.value) == "private_path_identity_changed"
    assert "sqlite validation" not in str(failure.value)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_maintenance_notice_verify_failure_before_commit_rolls_back(
    tmp_path, monkeypatch
):
    import datetime

    from teamup_server.maintenance_notices import (
        MaintenanceNotices,
        MaintenanceNoticesUnavailable,
    )
    from teamup_server.private_paths import WindowsGuardedStorage

    private = create_private_directory(tmp_path / "private")
    store = MaintenanceNotices(private / "teamup.sqlite3")
    real = WindowsGuardedStorage.verify
    calls = []

    def flaky(self):
        calls.append(True)
        if len(calls) == 2:
            raise PrivatePathError("private_path_acl_unsafe")
        real(self)

    monkeypatch.setattr(WindowsGuardedStorage, "verify", flaky)
    now = datetime.datetime.now(datetime.UTC)
    with pytest.raises(MaintenanceNoticesUnavailable):
        store.announce(
            "m1",
            (now - datetime.timedelta(hours=1)).isoformat(),
            (now + datetime.timedelta(hours=1)).isoformat(),
            "planned window",
        )
    assert len(calls) == 2
    assert store.current() is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_snapshot_reports_retained_staging_on_original_error(tmp_path, monkeypatch):
    from teamup_server import private_paths

    from scripts.ops import snapshot_sqlite

    root = create_private_directory(tmp_path / "root")
    source = root / "live.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t(x)")
    destination = root / "snapshot.sqlite3"
    locked = []

    def fail_publication(self, parent, name):
        self.close()
        locked.append(open(self.path, "rb"))  # noqa: SIM115
        raise ValueError("publication refused")

    monkeypatch.setattr(private_paths.WindowsPublishFile, "rename_into", fail_publication)
    try:
        with pytest.raises(ValueError) as failure:
            snapshot_sqlite.snapshot_database(source, destination)
        assert str(failure.value) == "publication refused"
        assert getattr(failure.value, "__notes__", []) == [
            "private_path_staging_retained"
        ]
        assert not destination.exists()
    finally:
        for handle in locked:
            handle.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_restore_published_with_cleanup_failure_is_reported(tmp_path, monkeypatch):
    import hashlib
    from contextlib import contextmanager

    from teamup_server import private_paths

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[4] / "scripts" / "ops")
    )
    import restore_backup

    root = create_private_directory(tmp_path / "private")
    source = root / "snapshot.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t(x)")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    destination = root / "restored.sqlite3"

    @contextmanager
    def retained(parent):
        staging = private_paths.create_private_directory(Path(parent) / "staging")
        try:
            yield staging
        finally:
            raise private_paths.PrivatePathError(
                "private_path_staging_retained"
            )

    monkeypatch.setattr(private_paths, "private_tempdir", retained)
    with pytest.raises(restore_backup.PublishedStagingRetained):
        restore_backup.restore_database(source, destination, digest, 5)
    assert destination.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_serve_refuses_missing_marker_without_a_traceback(tmp_path):
    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "teamup_server.main",
            "--db",
            str(database),
            "--port",
            "0",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=minimal_env(),
        timeout=PROCESS_START_TIMEOUT,
    )
    assert result.returncode == 2
    assert "private_path_marker_missing" in result.stderr
    assert "Traceback" not in result.stderr
    assert not database.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_restore_conversion_keeps_retained_staging_note(tmp_path, monkeypatch):
    import hashlib
    from contextlib import contextmanager

    from teamup_server import private_paths

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[4] / "scripts" / "ops")
    )
    import restore_backup

    root = create_private_directory(tmp_path / "private")
    source = root / "snapshot.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t(x)")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()

    @contextmanager
    def retained(parent):
        staging = private_paths.create_private_directory(Path(parent) / "staging")
        try:
            yield staging
        except BaseException as exc:
            exc.add_note("private_path_staging_retained")
            raise

    def refuse(*_args, **_kwargs):
        raise ValueError("private_path_identity_changed")

    monkeypatch.setattr(private_paths, "private_tempdir", retained)
    monkeypatch.setattr(restore_backup, "snapshot_database", refuse)
    with pytest.raises(restore_backup.RestoreError) as failure:
        restore_backup.restore_database(
            source, root / "restored.sqlite3", digest, 5
        )
    assert str(failure.value) == "private_path_identity_changed"
    assert getattr(failure.value, "__notes__", []) == [
        "private_path_staging_retained"
    ]


FULL_RETRY = 16
# The values the Server runs with, read before ``retry_clock`` replaces them.
SHIPPED_BOUND = private_paths.SIDECAR_RETRY_SECONDS
SHIPPED_PAUSE = private_paths._SIDECAR_RETRY_PAUSE


@pytest.fixture
def retry_clock(monkeypatch):
    """The time as ``private_paths`` sees it: only its own pauses pass it.

    So a pause of the machine cannot end a retry early (#853). A retry that lasts
    for the whole bound pauses ``FULL_RETRY`` times. One that never ends fails.
    """
    clock = SimpleNamespace(now=0.0, pauses=0, calls=0)

    def monotonic():
        clock.calls += 1
        if clock.calls > 1000:
            pytest.fail("the retry does not end")
        return clock.now

    def sleep(seconds):
        clock.pauses += 1
        clock.now += seconds
        monotonic()

    monkeypatch.setattr(
        private_paths, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep)
    )
    # Powers of two, so that the pauses add up to the bound exactly.
    monkeypatch.setattr(private_paths, "_SIDECAR_RETRY_PAUSE", 1 / 1024)
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", FULL_RETRY / 1024)
    return clock


def _sidecar_storage(tmp_path):
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    database.write_bytes(b"database")
    sidecar = private / "teamup.sqlite3-journal"
    sidecar.write_bytes(b"journal")
    return WindowsStorageGuard().acquire(database, create=False), sidecar


def _denied_then_real(monkeypatch, sidecar, denials, *, on_denied=None):
    from teamup_server import private_paths

    real = private_paths._windows_open_sidecar
    calls = []

    def open_sidecar(path):
        if str(path) != str(sidecar):
            return real(path)
        calls.append(path)
        if len(calls) <= denials:
            if on_denied is not None:
                on_denied()
            return private_paths._INVALID_HANDLE_VALUE, private_paths._ERROR_ACCESS_DENIED
        return real(path)

    monkeypatch.setattr(private_paths, "_windows_open_sidecar", open_sidecar)
    return calls


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_sidecar_denied_while_being_deleted_keeps_storage_open(
    tmp_path, monkeypatch, retry_clock
):
    """A sidecar that briefly refuses access does not close the storage (#630)."""
    storage, sidecar = _sidecar_storage(tmp_path)
    try:
        calls = _denied_then_real(monkeypatch, sidecar, 2)
        storage.verify()
        assert len(calls) == 3
    finally:
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_sidecar_that_vanishes_after_access_denied_is_skipped(tmp_path, monkeypatch):
    """The vanished-name check runs before any retry, so there is one open."""
    storage, sidecar = _sidecar_storage(tmp_path)
    try:
        calls = _denied_then_real(monkeypatch, sidecar, 1, on_denied=sidecar.unlink)
        storage.verify()
        assert len(calls) == 1
        assert not sidecar.exists()
    finally:
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_sidecar_denied_past_the_bound_still_refuses(tmp_path, monkeypatch, retry_clock):
    # The storage and its files are real; the refusals and the time are not.
    storage, sidecar = _sidecar_storage(tmp_path)
    try:
        calls = _denied_then_real(monkeypatch, sidecar, 10_000)
        with pytest.raises(PrivatePathError) as failure:
            storage.verify()
        assert failure.value.category == "private_path_type"
        assert "winerror=5" in failure.value.__notes__
        assert (len(calls), retry_clock.pauses) == (FULL_RETRY + 1, FULL_RETRY)
    finally:
        storage.close()


USERS = bytes.fromhex("01020000000000052000000021020000")


def _ace(kind, flags, mask, sid):
    return struct.pack("<BBHI", kind, flags, 8 + len(sid), mask) + sid


def _acl(*aces, count=None):
    body = b"".join(aces)
    entries = len(aces) if count is None else count
    return struct.pack("<BBHHH", 2, 0, 8 + len(body), entries, 0) + body


def test_a_sid_becomes_its_binary_form():
    assert private_paths._sid_bytes("S-1-1-0") == bytes.fromhex("010100000000000100000000")
    assert private_paths._sid_bytes("S-1-5-32-545") == USERS
    # Parts above 2**31 are unsigned.
    assert private_paths._sid_bytes("S-1-5-21-4294967295").endswith(b"\xff" * 4)


def test_every_acl_entry_is_read_in_order():
    deny = _ace(1, 0, 0x1F01FF, USERS)
    allow = _ace(0, 0x13, 0x1F01FF, USERS)
    # Windows may leave room after the SID, and unused space after the last entry.
    padded = struct.pack("<BBHI", 0, 0, 8 + len(USERS) + 4, 0x2) + USERS + bytes(4)
    assert private_paths._acl_entries(_acl(deny, allow, padded) + bytes(16)) == [
        (1, 0, 0, b""), (0, 0x13, 0x1F01FF, USERS), (0, 0, 0x2, USERS),
    ]
    assert private_paths._acl_entries(_acl()) == []


@pytest.mark.parametrize("raw", [
    b"",
    _acl()[:7],
    _acl(count=1),
    _acl(_ace(0, 0, 1, USERS), count=2),
    _acl(_ace(0, 0, 1, USERS))[:-1],
    _acl(struct.pack("<BBH", 0, 0, 0)),
    _acl(struct.pack("<BBH", 0, 0, 4)),
    _acl(_ace(0, 0, 1, USERS[:-4])),
    _acl(_ace(0, 0, 1, b"\x02" + USERS[1:])),
    _acl(_ace(0, 0, 1, b"\x01\x10" + bytes(70))),
    _acl(struct.pack("<BBH", 1, 0, 4)),
    _acl(_ace(1, 0, 1, USERS[:-4])),
], ids=[
    "empty", "short-header", "missing-entry", "missing-second-entry", "cut-entry",
    "zero-size", "entry-without-sid", "cut-sid", "unknown-sid-revision", "too-many-parts",
    "denial-without-sid", "denial-with-cut-sid",
])
def test_an_acl_that_cannot_be_read_in_full_is_refused(raw):
    with pytest.raises(PrivatePathError) as failure:
        private_paths._acl_entries(raw)
    assert failure.value.category == "private_path_acl_unavailable"


ADMINISTRATORS = bytes.fromhex("01020000000000052000000020020000")
FULL, WRITE, READ = 0x1F01FF, 0x2, 0x1200A9
CONDITION = b"artx" + bytes(8)


def _object_ace(kind, flags, mask, sid, *, object_type=None, inherited_type=None, data=b""):
    """An object entry: the SID follows a flags field and up to two GUIDs."""
    present = (1 if object_type else 0) | (2 if inherited_type else 0)
    body = (
        struct.pack("<II", mask, present)
        + (object_type or b"") + (inherited_type or b"") + sid + data
    )
    return struct.pack("<BBH", kind, flags, 4 + len(body)) + body


def _granting_aces(mask, sid):
    """Every kind of allow entry (#707), by name."""
    guid, other = bytes(range(16)), bytes(range(16, 32))
    return {
        "plain": _ace(0, 0, mask, sid),
        "object": _object_ace(5, 0, mask, sid),
        "object-type": _object_ace(5, 0, mask, sid, object_type=guid),
        "object-inherited-type": _object_ace(5, 0, mask, sid, inherited_type=guid),
        "object-both-types": _object_ace(
            5, 0, mask, sid, object_type=guid, inherited_type=other
        ),
        "conditional": _ace(9, 0, mask, sid + CONDITION),
        "conditional-object": _object_ace(11, 0, mask, sid, data=CONDITION),
        "conditional-object-both-types": _object_ace(
            11, 0, mask, sid, object_type=guid, inherited_type=other, data=CONDITION
        ),
    }


GRANTING_NAMES = list(_granting_aces(0, USERS))


@pytest.mark.parametrize("name", GRANTING_NAMES)
def test_every_kind_of_allow_entry_is_read_with_its_mask_and_sid(name):
    ace = _granting_aces(WRITE, USERS)[name]
    assert private_paths._acl_entries(_acl(ace)) == [(ace[0], 0, WRITE, USERS)]


@pytest.mark.parametrize("name", GRANTING_NAMES)
def test_a_parent_is_refused_for_any_kind_of_grant_to_a_broad_group(name):
    owner = _ace(0, 0x13, FULL, ADMINISTRATORS)
    with pytest.raises(PrivatePathError) as failure:
        private_paths._require_parent_acl(
            private_paths._acl_entries(_acl(owner, _granting_aces(WRITE, USERS)[name]))
        )
    assert failure.value.category == "private_path_acl_unsafe"
    # The same entry is harmless when it only lets the group read, or names
    # an account that is not a broad group.
    for harmless in (_granting_aces(READ, USERS), _granting_aces(FULL, ADMINISTRATORS)):
        private_paths._require_parent_acl(
            private_paths._acl_entries(_acl(owner, harmless[name]))
        )


def test_a_guid_is_never_read_as_the_account_of_an_object_entry():
    # These sixteen bytes are a GUID here, and would be Administrators as a SID.
    ace = _object_ace(5, 0, WRITE, USERS, object_type=ADMINISTRATORS)
    entries = private_paths._acl_entries(_acl(ace))
    assert entries == [(5, 0, WRITE, USERS)]
    with pytest.raises(PrivatePathError) as failure:
        private_paths._require_parent_acl(entries)
    assert failure.value.category == "private_path_acl_unsafe"


@pytest.mark.parametrize("raw", [
    _acl(_object_ace(5, 0, WRITE, b"")),
    _acl(struct.pack("<BBHIH", 5, 0, 10, WRITE, 0)),
    _acl(struct.pack("<BBHII", 5, 0, 12 + len(USERS), WRITE, 1) + USERS),
    _acl(_object_ace(11, 0, WRITE, USERS[:-4], inherited_type=bytes(16))),
    _acl(_ace(9, 0, WRITE, USERS[:-4])),
], ids=[
    "object-without-sid", "object-with-cut-flags", "object-with-missing-guid",
    "conditional-object-with-cut-sid", "conditional-with-cut-sid",
])
def test_an_allow_entry_that_cannot_be_read_in_full_is_refused(raw):
    with pytest.raises(PrivatePathError) as failure:
        private_paths._acl_entries(raw)
    assert failure.value.category == "private_path_acl_unavailable"


@pytest.mark.parametrize("kind", [4, 17, 18, 19, 20, 21, 22, 255])
def test_a_parent_with_an_entry_of_an_unknown_kind_is_refused(kind):
    # It is refused even though it names nobody and grants nothing readable.
    unknown = struct.pack("<BBHI", kind, 0, 8, 0)
    with pytest.raises(PrivatePathError) as failure:
        private_paths._require_parent_acl(private_paths._acl_entries(_acl(unknown)))
    assert failure.value.category == "private_path_acl_unsafe"


# Deny entries are 1, 6, 10 and 12; the rest only audit or raise an alarm.
NOT_GRANTING = [1, 6, 10, 12, 2, 3, 7, 8, 13, 14, 15, 16]


@pytest.mark.parametrize("kind", NOT_GRANTING)
def test_a_deny_or_audit_entry_on_a_parent_is_not_a_grant(kind):
    entry = _ace(kind, 0, FULL, USERS)
    assert private_paths._acl_entries(_acl(entry)) == [(kind, 0, 0, b"")]
    private_paths._require_parent_acl(private_paths._acl_entries(_acl(entry)))


@pytest.mark.parametrize("kind", NOT_GRANTING)
def test_a_deny_or_audit_entry_never_excuses_a_grant(kind):
    # No entry is weighed against another, whichever comes first.
    entry, grant = _ace(kind, 0, FULL, USERS), _ace(0, 0, WRITE, USERS)
    for acl in (_acl(entry, grant), _acl(grant, entry)):
        with pytest.raises(PrivatePathError) as failure:
            private_paths._require_parent_acl(private_paths._acl_entries(acl))
        assert failure.value.category == "private_path_acl_unsafe"


def test_a_parent_with_no_entry_for_a_broad_group_is_accepted():
    private_paths._require_parent_acl(private_paths._acl_entries(_acl()))
    private_paths._require_parent_acl(private_paths._acl_entries(_acl(
        _ace(0, 0x13, FULL, ADMINISTRATORS), _ace(0, 0x13, READ, USERS),
    )))


# The rule for a parent folder (#752). ACCOUNT stands for the user the process
# runs as; no real account has this SID.
ACCOUNT = private_paths._sid_bytes("S-1-5-21-11-22-33-1001")
GENERIC_READ, GENERIC_WRITE, GENERIC_EXECUTE, GENERIC_ALL = (
    0x80000000, 0x40000000, 0x20000000, 0x10000000,
)
# Add a file, add a subfolder, delete a child, delete, change the entries, take
# ownership, and the two generic rights that include some of them.
CHANGE_RIGHTS = {
    "add-file": 0x2, "add-subfolder": 0x4, "delete-child": 0x40, "delete": 0x10000,
    "write-dac": 0x40000, "write-owner": 0x80000,
    "generic-all": GENERIC_ALL, "generic-write": GENERIC_WRITE,
}
# Every other right a folder entry can carry.
OTHER_RIGHTS = {
    "list": 0x1, "read-ea": 0x8, "write-ea": 0x10, "traverse": 0x20,
    "read-attributes": 0x80, "write-attributes": 0x100, "read-control": 0x20000,
    "synchronize": 0x100000, "generic-read": GENERIC_READ,
    "generic-execute": GENERIC_EXECUTE,
}
TRUSTED = {
    "system": "S-1-5-18",
    "administrators": "S-1-5-32-544",
    "trusted-installer": "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",
    "creator-owner": "S-1-3-0",
    "owner-rights": "S-1-3-4",
}
# Each is a group or account other than the trusted ones. The names and
# meanings are those of Microsoft's list of well-known SIDs.
UNTRUSTED = {
    "everyone": "S-1-1-0",  # all users
    "authenticated-users": "S-1-5-11",  # every account that signed in
    "users": "S-1-5-32-545",  # holds Authenticated Users by default
    "guests": "S-1-5-32-546",  # occasional users without their own account
    "power-users": "S-1-5-32-547",
    "remote-desktop-users": "S-1-5-32-555",
    "dialup": "S-1-5-1",  # everyone signed in over a dial-up connection
    "network": "S-1-5-2",  # everyone signed in over the network
    "batch": "S-1-5-3",  # every scheduled job
    "interactive": "S-1-5-4",  # everyone signed in at the machine or by remote desktop
    "service": "S-1-5-6",  # everything signed in as a service
    "anonymous": "S-1-5-7",  # connections without a name and password
    "self": "S-1-5-10",
    "restricted": "S-1-5-12",
    "terminal-server-user": "S-1-5-13",
    "remote-interactive": "S-1-5-14",
    "this-organization": "S-1-5-15",  # every domain account
    "local-account": "S-1-5-113",  # every local account
    "local-service": "S-1-5-19",  # shared by many services
    "network-service": "S-1-5-20",  # shared by many services
    "all-services": "S-1-5-80-0",
    "local": "S-1-2-0",  # everyone at a local terminal
    "console-logon": "S-1-2-1",
    "nobody": "S-1-0-0",
    "creator-group": "S-1-3-1",
    "all-application-packages": "S-1-15-2-1",  # every packaged app
    "all-restricted-application-packages": "S-1-15-2-2",
    "domain-guest": "S-1-5-21-11-22-33-501",
    "domain-admins-named-directly": "S-1-5-21-11-22-33-512",
    "domain-users": "S-1-5-21-11-22-33-513",  # every user of a domain
    "domain-guests": "S-1-5-21-11-22-33-514",
    "domain-computers": "S-1-5-21-11-22-33-515",
    "another-user": "S-1-5-21-11-22-33-1002",
    "longer-than-administrators": "S-1-5-32-544-1",
    "longer-than-system": "S-1-5-18-0",
    "backup-operators": "S-1-5-32-551",
    # As long as TrustedInstaller's SID, and a different service.
    "another-service": "S-1-5-80-1-2-3-4-5",
    # The account's own number in a different domain.
    "same-number-elsewhere": "S-1-5-21-99-22-33-1001",
}
INHERIT_ONLY = 0x8
# How an entry can be passed on: not at all, to files, to folders, to both.
INHERITANCE = [0x0, 0x1, 0x2, 0x3]


def _parent_refused(*aces, account=ACCOUNT):
    """Whether a parent folder with these entries is refused, and only as unsafe."""
    try:
        private_paths._require_parent_acl(private_paths._acl_entries(_acl(*aces)), account)
    except PrivatePathError as failure:
        assert failure.category == "private_path_acl_unsafe"
        return True
    return False


@pytest.mark.parametrize(("mask", "rights"), [
    (GENERIC_READ, 0x120089),
    (GENERIC_WRITE, 0x120116),
    (GENERIC_EXECUTE, 0x1200A0),
    (GENERIC_ALL, 0x1F01FF),
], ids=["read", "write", "execute", "all"])
def test_a_generic_right_stands_for_its_file_rights(mask, rights):
    assert private_paths._file_rights(mask) == mask | rights
    # Rights that are already there stay, and nothing is added without a generic right.
    assert private_paths._file_rights(mask | 0x40000) == mask | rights | 0x40000
    assert private_paths._file_rights(rights) == rights
    assert private_paths._file_rights(0) == 0


def test_generic_rights_add_up():
    assert private_paths._file_rights(GENERIC_READ | GENERIC_EXECUTE) == (
        GENERIC_READ | GENERIC_EXECUTE | READ
    )
    assert private_paths._file_rights(GENERIC_READ | GENERIC_WRITE) & 0xFFFFFF == 0x12019F


@pytest.mark.parametrize("right", CHANGE_RIGHTS)
@pytest.mark.parametrize("flags", INHERITANCE)
def test_each_right_to_change_a_parent_is_refused_alone(right, flags):
    mask = CHANGE_RIGHTS[right]
    assert _parent_refused(_ace(0, flags, mask, USERS))
    # An entry that only reaches folders created later is refused as well,
    # even one that says it is passed on to nothing.
    assert _parent_refused(_ace(0, flags | INHERIT_ONLY, mask, USERS))
    # Reading beside it changes nothing, and the same right is fine for the account.
    assert _parent_refused(_ace(0, flags, mask | READ, USERS))
    assert not _parent_refused(_ace(0, flags, mask, ACCOUNT))


@pytest.mark.parametrize("right", OTHER_RIGHTS)
def test_a_right_that_changes_nothing_is_accepted_alone(right):
    for flags in (0x0, 0x3, 0x3 | INHERIT_ONLY):
        assert not _parent_refused(_ace(0, flags, OTHER_RIGHTS[right], USERS))


def test_every_right_that_changes_nothing_is_accepted_together():
    harmless = 0
    for mask in OTHER_RIGHTS.values():
        harmless |= mask
    assert harmless & 0x1F01FF == 0x1F01FF & ~private_paths._DANGEROUS_ACCESS
    assert not _parent_refused(_ace(0, 0x3, harmless, USERS))
    assert private_paths._DANGEROUS_ACCESS == 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000


@pytest.mark.parametrize("name", UNTRUSTED)
@pytest.mark.parametrize("mask", [FULL, 0x40000, GENERIC_ALL], ids=["full", "write-dac", "generic-all"])
def test_each_account_that_is_not_trusted_is_refused_alone(name, mask):
    sid = private_paths._sid_bytes(UNTRUSTED[name])
    trusted = [_ace(0, 0x3, FULL, private_paths._sid_bytes(text)) for text in TRUSTED.values()]
    assert _parent_refused(_ace(0, 0, mask, sid))
    assert _parent_refused(*trusted, _ace(0, 0x3 | INHERIT_ONLY, mask, sid))
    assert _parent_refused(_ace(0, 0, mask, sid), *trusted)
    # The same account may read the folder.
    assert not _parent_refused(*trusted, _ace(0, 0x3, READ, sid))


@pytest.mark.parametrize("name", TRUSTED)
def test_each_trusted_account_may_change_a_parent(name):
    sid = private_paths._sid_bytes(TRUSTED[name])
    for mask in (FULL, GENERIC_ALL, GENERIC_WRITE):
        for flags in (0x0, 0x3, 0x3 | INHERIT_ONLY):
            assert not _parent_refused(_ace(0, flags, mask, sid))


def test_only_the_account_the_process_runs_as_is_trusted_by_name():
    other = private_paths._sid_bytes("S-1-5-21-11-22-33-1002")
    assert not _parent_refused(_ace(0, 0x3, FULL, ACCOUNT))
    assert _parent_refused(_ace(0, 0x3, FULL, ACCOUNT), account=other)
    assert not _parent_refused(_ace(0, 0x3, FULL, other), account=other)
    # Without an account, no user is trusted.
    with pytest.raises(PrivatePathError) as failure:
        private_paths._require_parent_acl(
            private_paths._acl_entries(_acl(_ace(0, 0x3, FULL, ACCOUNT)))
        )
    assert failure.value.category == "private_path_acl_unsafe"


def _sid(text):
    return private_paths._sid_bytes(text)


OWNERS = ["system", "administrators", "trusted-installer"]


def _owner_refused(owner, account=ACCOUNT):
    try:
        private_paths._require_parent_owner(owner, account)
    except PrivatePathError as failure:
        assert failure.category == "private_path_acl_unsafe"
        assert (failure.account, failure.owner) == (owner, True)
        return True
    return False


@pytest.mark.parametrize("name", OWNERS)
def test_each_trusted_owner_of_a_parent_is_accepted(name):
    assert not _owner_refused(_sid(TRUSTED[name]))
    assert not _owner_refused(_sid(TRUSTED[name]), account=b"")


@pytest.mark.parametrize("name", [*UNTRUSTED, "creator-owner", "owner-rights"])
def test_each_owner_of_a_parent_that_is_not_trusted_is_refused(name):
    # The two placeholders are trusted in an entry and are never a real owner.
    assert _owner_refused(_sid({**TRUSTED, **UNTRUSTED}[name]))


def test_only_the_account_the_process_runs_as_may_own_a_parent_by_name():
    other = _sid("S-1-5-21-11-22-33-1002")
    assert not _owner_refused(ACCOUNT)
    assert _owner_refused(ACCOUNT, account=other)
    assert not _owner_refused(other, account=other)
    with pytest.raises(PrivatePathError) as failure:
        private_paths._require_parent_owner(ACCOUNT)
    assert failure.value.category == "private_path_acl_unsafe"


@pytest.mark.parametrize("name", [*UNTRUSTED, "creator-owner", "owner-rights"])
def test_a_parent_without_entries_still_needs_a_trusted_owner(name):
    # An empty DACL grants nothing; the owner can still rewrite it.
    assert private_paths._acl_entries(_acl()) == []
    assert not _parent_refused()
    assert not _parent_refused(account=b"")
    assert _owner_refused(_sid({**TRUSTED, **UNTRUSTED}[name]))
    assert not _owner_refused(ACCOUNT)


@pytest.mark.parametrize("mask", [0x01000000, 0x02000000, 0x03000000, 0x0C000000],
                         ids=["system-security", "maximum-allowed", "both", "reserved"])
def test_the_bits_that_are_neither_file_nor_generic_rights_change_nothing(mask):
    assert private_paths._file_rights(mask) == mask
    for flags in (0x0, 0x3, 0x3 | INHERIT_ONLY):
        assert not _parent_refused(_ace(0, flags, mask, USERS))
        # They hide nothing either.
        assert _parent_refused(_ace(0, flags, mask | 0x40000, USERS))


SERVER_FOLDER = "TeamUp-Server"
REPOSITORY = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("guide", ["server-backup.md", "server-backup.zh-CN.md"])
def test_the_guide_gives_the_server_a_folder_of_its_own(guide):
    text = (REPOSITORY / "docs" / "modules" / guide).read_text(encoding="utf-8")
    documented = f'--path "%LOCALAPPDATA%\\{SERVER_FOLDER}"'
    assert text.count(f"provision {documented}") == 2  # first setup and migration
    assert text.count(f"verify {documented}") == 1
    # No other folder is given to either command.
    assert text.count("provision --path") == 2 and text.count("verify --path") == 2
    assert "verify --path <root>" in text
    # The PowerShell spelling names the same folder, and is given once.
    assert text.count("$env:LOCALAPPDATA") == 1
    assert f'`"$env:LOCALAPPDATA\\{SERVER_FOLDER}"`' in text
    # The native Windows Client keeps its profiles in a different folder.
    client = (REPOSITORY / "client/windows/native-desktop/main.cjs").read_text(encoding="utf-8")
    assert 'join(localData, "TeamUp")' in client
    # So does the WSL launcher.
    launcher = (REPOSITORY / "client/windows/desktop/Open-TeamUp.ps1").read_text(encoding="utf-8")
    folders = re.findall(r"Join-Path \$env:LOCALAPPDATA '([^']+)'", launcher)
    assert folders == ["TeamUpWindows"]
    assert SERVER_FOLDER not in {"TeamUp", *folders}
    proposal = (
        REPOSITORY / "docs/architecture/windows-server-storage-proposal.md"
    ).read_text(encoding="utf-8")
    assert f"`%LOCALAPPDATA%\\{SERVER_FOLDER}`" in proposal


@pytest.mark.parametrize("text", [*TRUSTED.values(), *UNTRUSTED.values()])
def test_a_binary_sid_becomes_its_text_form_again(text):
    assert private_paths._sid_text(_sid(text)) == text


def test_a_refusal_names_its_cause_only_when_asked():
    interactive = _sid("S-1-5-4")
    with pytest.raises(PrivatePathError) as caught:
        private_paths._require_parent_acl(
            private_paths._acl_entries(_acl(
                _ace(0, 0x3, FULL, ADMINISTRATORS), _ace(0, 0, 0x40000, interactive),
            )),
            ACCOUNT,
        )
    failure = caught.value
    assert (failure.account, failure.owner, failure.folder) == (interactive, False, "")
    # The message stays the category, and nothing is added without a folder.
    assert str(failure) == failure.describe() == "private_path_acl_unsafe"
    failure.folder = "C:\\Data"
    assert str(failure) == "private_path_acl_unsafe"
    described = failure.describe()
    assert described.startswith(
        "private_path_acl_unsafe: folder C:\\Data can be changed by S-1-5-4"
    )
    if sys.platform != "win32":
        assert described == (
            "private_path_acl_unsafe: folder C:\\Data can be changed by S-1-5-4. "
            "Move the storage to a folder whose parents all pass. Removing that "
            "account's right instead can lock others out of the folder; read "
            "docs/modules/server-backup.md first."
        )

    with pytest.raises(PrivatePathError) as caught:
        private_paths._require_parent_owner(USERS, ACCOUNT)
    caught.value.folder = "C:\\Data"
    assert caught.value.describe().startswith(
        "private_path_acl_unsafe: folder C:\\Data is owned by S-1-5-32-545"
    )
    # Each cause ends with what the operator can do about it.
    assert caught.value.describe().endswith(
        ". Move the storage to a folder whose parents all pass, or give this folder "
        "a trusted owner from an elevated prompt: icacls <folder> /setowner *S-1-5-32-544"
    )

    # A refusal with a folder and no account names the folder alone.
    plain = PrivatePathError("private_path_reparse")
    assert (plain.account, plain.owner, plain.describe()) == (b"", False, "private_path_reparse")
    plain.folder = "C:\\Link"
    assert plain.describe() == "private_path_reparse: folder C:\\Link"
    # An entry of an unknown kind has no account to name.
    with pytest.raises(PrivatePathError) as caught:
        private_paths._require_parent_acl(
            private_paths._acl_entries(_acl(struct.pack("<BBHI", 4, 0, 8, 0))), ACCOUNT
        )
    assert caught.value.account == b""
    # So the message has nobody whose right could be removed.
    caught.value.folder = "C:\\Data"
    assert caught.value.describe() == "private_path_acl_unsafe: folder C:\\Data"


def test_the_entries_windows_gives_its_own_folders():
    system, everyone = _sid("S-1-5-18"), _sid("S-1-1-0")
    creator = _sid("S-1-3-0")
    read_below = GENERIC_READ | GENERIC_EXECUTE
    # C:\Users: anyone may read it and what is created in it.
    assert not _parent_refused(
        _ace(0, 0x3, FULL, system), _ace(0, 0x3, FULL, ADMINISTRATORS),
        _ace(0, 0, READ, USERS), _ace(0, 0x3 | INHERIT_ONLY, read_below, USERS),
        _ace(0, 0, READ, everyone), _ace(0, 0x3 | INHERIT_ONLY, read_below, everyone),
    )
    # A user's own profile folder.
    profile = (
        _ace(0, 0x3, FULL, system), _ace(0, 0x3, FULL, ADMINISTRATORS),
        _ace(0, 0x3, FULL, ACCOUNT),
    )
    assert not _parent_refused(*profile)
    # The same folder is refused to a process that runs as somebody else.
    assert _parent_refused(*profile, account=_sid("S-1-5-21-11-22-33-1002"))
    # A folder made by Python with mode 0o700, as pytest makes its own.
    assert not _parent_refused(
        _ace(0, 0x3, FULL, system), _ace(0, 0x3, FULL, ADMINISTRATORS),
        _ace(0, 0x3, FULL, _sid("S-1-3-4")),
    )
    # C:\ProgramData lets Users add files and folders, so it stays refused (#662).
    program_data = (
        _ace(0, 0x3, FULL, system), _ace(0, 0x3, FULL, ADMINISTRATORS),
        _ace(0, 0x3 | INHERIT_ONLY, GENERIC_ALL, creator),
        _ace(0, 0x3, READ, USERS), _ace(0, 0x2, 0x2 | 0x4 | 0x10 | 0x100, USERS),
    )
    assert _parent_refused(*program_data)
    assert not _parent_refused(*program_data[:4])
    # A new folder in the root of a drive inherits change rights for
    # Authenticated Users.
    assert _parent_refused(
        _ace(0, 0x13, FULL, ADMINISTRATORS), _ace(0, 0x13, FULL, system),
        _ace(0, 0x10, 0x1301BF, _sid("S-1-5-11")),
        _ace(0, 0x1B, 0xE0010000, _sid("S-1-5-11")),
    )


def _set_dacl(path, sddl):
    """Replace a folder's permission entries; icacls cannot write a conditional one."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    descriptor = ctypes.c_void_p()
    assert advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ), f"winerror={ctypes.get_last_error()}"
    try:
        present, defaulted, acl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        assert advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted)
        ) and present.value and acl
        # The DACL alone, protected so that only these entries remain.
        status = advapi32.SetNamedSecurityInfoW(
            str(path), 1, 0x00000004 | 0x80000000, None, None, acl, None
        )
        assert status == 0, f"winerror={status}"
    finally:
        kernel32.LocalFree(descriptor)


def _dacl_entries(path):
    """Each permission entry now on ``path``, as the storage check reads it."""
    import ctypes

    descriptor, dacl = ctypes.c_void_p(), ctypes.c_void_p()
    status = private_paths._advapi32.GetNamedSecurityInfoW(
        str(path), 1, 0x00000004, None, None, ctypes.byref(dacl), None,
        ctypes.byref(descriptor),
    )
    assert status == 0 and dacl and descriptor, f"winerror={status}"
    try:
        return private_paths._acl_at(dacl)
    finally:
        private_paths._kernel32.LocalFree(descriptor)


def _dacl_kinds(path):
    """The kind of each permission entry now on ``path``."""
    return [entry[0] for entry in _dacl_entries(path)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("group", ["S-1-1-0", "S-1-5-11", "S-1-5-32-545"])
def test_a_parent_with_a_conditional_grant_to_a_broad_group_is_refused(tmp_path, group):
    parent = tmp_path / "parent"
    parent.mkdir()
    private = create_private_directory(parent / "private")
    private_paths._windows_ancestry(private)

    # The current user, SYSTEM and Administrators keep full control throughout.
    safe = f"D:P(A;OICI;FA;;;{private_paths._current_sid_string()})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    condition = "(Member_of {SID(BA)})"
    # A conditional denial of adding files, and a conditional grant of reading,
    # let the group change nothing.
    _set_dacl(
        parent,
        f"{safe}(XD;;0x6;;;{group};{condition})(XA;;FR;;;{group};{condition})",
    )
    assert sorted(_dacl_kinds(parent)) == [0, 0, 0, 9, 10]
    private_paths._windows_ancestry(private)

    _set_dacl(parent, f"{safe}(XA;;FW;;;{group};{condition})")
    assert sorted(_dacl_kinds(parent)) == [0, 0, 0, 9]
    with pytest.raises(PrivatePathError) as failure:
        private_paths._windows_ancestry(private)
    assert failure.value.category == "private_path_acl_unsafe"

    _set_dacl(parent, safe)
    private_paths._windows_ancestry(private)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_the_binary_owner_matches_the_text_form(tmp_path):
    text = private_paths._current_sid_string()
    assert text.startswith("S-1-")
    assert private_paths._current_sid() == private_paths._sid_bytes(text)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("group", ["S-1-1-0", "S-1-5-11", "S-1-5-32-545"])
def test_a_parent_that_a_broad_group_can_change_is_refused(tmp_path, group):
    parent = tmp_path / "parent"
    parent.mkdir()
    private = create_private_directory(parent / "private")

    def grant(access):
        subprocess.run(
            ["icacls", str(parent), "/grant:r", f"*{group}:{access}"],
            check=True, capture_output=True, env=minimal_env(),
        )

    private_paths._windows_ancestry(private)
    grant("(RX)")
    private_paths._windows_ancestry(private)
    grant("(M)")
    with pytest.raises(PrivatePathError) as failure:
        private_paths._windows_ancestry(private)
    assert failure.value.category == "private_path_acl_unsafe"


def _report(request, name, value):
    """Print what Windows really has, in the test log, whether or not the test passes."""
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.ensure_newline()
        reporter.write_line(f"    [{request.node.name}] {name}: {value}")


def _parent_with(tmp_path):
    """A private folder in a parent whose entries the test sets, and the safe entries."""
    parent = tmp_path / "parent"
    parent.mkdir()
    private = create_private_directory(parent / "private")
    private_paths._windows_ancestry(private)
    # The current user, SYSTEM and Administrators keep full control throughout.
    safe = f"D:P(A;OICI;FA;;;{private_paths._current_sid_string()})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    return parent, private, safe


def _ancestry_refused(private):
    try:
        private_paths._windows_ancestry(private)
    except PrivatePathError as failure:
        assert failure.category == "private_path_acl_unsafe"
        return True
    return False


def _stored(path, sid):
    """The flags and mask of each entry that ``path`` now has for ``sid``."""
    wanted = private_paths._sid_bytes(sid)
    return [(flags, mask) for _, flags, mask, account in _dacl_entries(path) if account == wanted]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("name", UNTRUSTED)
def test_a_real_parent_that_an_untrusted_account_can_change_is_refused(tmp_path, name):
    parent, private, safe = _parent_with(tmp_path)
    sid = UNTRUSTED[name]
    _set_dacl(parent, f"{safe}(A;OICI;FR;;;{sid})")
    assert _stored(parent, sid), "the entry was not stored"
    assert not _ancestry_refused(private)
    _set_dacl(parent, f"{safe}(A;OICI;FA;;;{sid})")
    granted = [mask for _, mask in _stored(parent, sid)]
    assert granted and all(
        private_paths._file_rights(mask) & 0xFFFFFF == FULL for mask in granted
    )
    assert _ancestry_refused(private)
    _set_dacl(parent, safe)
    assert not _ancestry_refused(private)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("name", TRUSTED)
def test_a_real_parent_that_a_trusted_account_can_change_is_accepted(tmp_path, name):
    parent, private, safe = _parent_with(tmp_path)
    _set_dacl(parent, f"{safe}(A;OICI;FA;;;{TRUSTED[name]})")
    assert _stored(parent, TRUSTED[name]), "the entry was not stored"
    assert not _ancestry_refused(private)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("right", [
    name for name in CHANGE_RIGHTS if not name.startswith("generic")
])
def test_a_real_parent_is_refused_for_each_right_to_change_it(tmp_path, right):
    parent, private, safe = _parent_with(tmp_path)
    mask = CHANGE_RIGHTS[right]
    _set_dacl(parent, f"{safe}(A;;{mask:#x};;;BU)")
    assert _stored(parent, "S-1-5-32-545") == [(0, mask)]
    assert _ancestry_refused(private)
    # Every other right together changes nothing.
    harmless = FULL & ~private_paths._DANGEROUS_ACCESS
    _set_dacl(parent, f"{safe}(A;;{harmless:#x};;;BU)")
    assert _stored(parent, "S-1-5-32-545") == [(0, harmless)]
    assert not _ancestry_refused(private)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize(("rights", "mask", "refused"), [
    ("GA", GENERIC_ALL, True),
    ("GW", GENERIC_WRITE, True),
    ("GRGX", GENERIC_READ | GENERIC_EXECUTE, False),
], ids=["all", "write", "read-execute"])
@pytest.mark.parametrize("inheritance", ["", "OICI", "OICIIO", "CIIO", "OIIO"])
def test_a_real_parent_with_a_generic_grant_is_judged_by_its_file_rights(
    tmp_path, request, rights, mask, refused, inheritance
):
    # Windows may store a generic right as given or as the file rights it
    # stands for (#752). Either way the check must reach the same answer.
    parent, private, safe = _parent_with(tmp_path)
    _set_dacl(parent, f"{safe}(A;{inheritance};{rights};;;BU)")
    stored = _stored(parent, "S-1-5-32-545")
    _report(request, "stored", " ".join(f"{flags:#x}:{entry:#x}" for flags, entry in stored))
    assert stored, "the entry was not stored"
    specific = 0xFFFFFF
    for _, entry in stored:
        # Whatever was stored means what this module takes the generic right to mean.
        assert private_paths._file_rights(entry) & specific == (
            private_paths._file_rights(mask) & specific
        ), f"stored {entry:#x}"
    assert _ancestry_refused(private) is refused


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_an_inherit_only_generic_grant_reaches_a_folder_created_later(
    tmp_path, request
):
    parent, private, safe = _parent_with(tmp_path)
    _set_dacl(parent, f"{safe}(A;OICIIO;GA;;;BU)")
    kept = _stored(parent, "S-1-5-32-545")
    _report(request, "parent", " ".join(f"{flags:#x}:{mask:#x}" for flags, mask in kept))
    assert _ancestry_refused(private)
    child = parent / "later"
    child.mkdir()
    inherited = _stored(child, "S-1-5-32-545")
    _report(request, "child", " ".join(f"{flags:#x}:{mask:#x}" for flags, mask in inherited))
    # On the new folder the grant is in force, with every file right, so
    # anything kept inside that folder is refused as well.
    in_force = [mask for flags, mask in inherited if not flags & INHERIT_ONLY]
    assert in_force and all(mask & 0xFFFFFF == FULL for mask in in_force)
    assert _ancestry_refused(child / "private")


def _real_profile():
    """The profile and local data folders of whoever runs the tests.

    The test process's own variables point at a temporary home, so these are
    the values it had before that.
    """
    real = real_home_values()
    return Path(real["USERPROFILE"]), Path(real["LOCALAPPDATA"])


def _describe_security(folder):
    """The owner of a real folder, and each entry that grants a change right."""
    owner, entries = private_paths._parent_security(folder)
    changers = sorted({
        private_paths._sid_text(sid)
        for kind, _, mask, sid in entries
        if sid and private_paths._file_rights(mask) & private_paths._DANGEROUS_ACCESS
    })
    return f"owner {private_paths._sid_text(owner)}; change rights {' '.join(changers)}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_a_folder_under_the_users_real_profile_has_safe_parents(request):
    # Nothing is created or changed in the real profile; the folders are only read.
    profile, local = _real_profile()
    assert local.is_dir() and profile.is_dir()
    assert profile in local.parents
    assert profile.parent.name.lower() == "users" and profile.parent.parent == Path(profile.anchor)
    # Not the temporary home that the test process itself was given.
    assert Path(os.environ["LOCALAPPDATA"]) != local
    target = local / SERVER_FOLDER
    chain = [parent for parent in target.parents if parent != parent.parent]
    assert chain[0] == local and chain[-1] == profile.parent and profile in chain
    for folder in chain:
        _report(request, str(folder), _describe_security(folder))
    for folder in chain:
        owner, entries = private_paths._parent_security(folder)
        private_paths._require_parent_acl(entries, private_paths._current_sid())
        private_paths._require_parent_owner(owner, private_paths._current_sid())
    # The documented location itself: %LOCALAPPDATA%\TeamUp-Server.
    private_paths._windows_ancestry(target)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_the_real_program_data_folder_is_refused(request):
    # The location the guide used to give (#662). Nothing is created there.
    program_data = Path(os.environ.get("ProgramData", "C:\\ProgramData"))
    assert program_data.is_dir()
    _report(request, str(program_data), _describe_security(program_data))
    with pytest.raises(PrivatePathError) as failure:
        private_paths._windows_ancestry(program_data / "TeamUp")
    assert failure.value.category == "private_path_acl_unsafe"
    # Which account lets it down is Windows' business, and is in the record above.
    assert failure.value.folder == str(program_data)
    assert failure.value.describe().startswith(
        f"private_path_acl_unsafe: folder {program_data}"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_the_folders_the_tests_use_have_trusted_owners(tmp_path, request):
    made = tmp_path / "made-by-the-test"
    made.mkdir()
    trusted = {
        private_paths._current_sid(),
        *(private_paths._sid_bytes(TRUSTED[name]) for name in OWNERS),
    }
    folders = [made, *(parent for parent in made.parents if parent != parent.parent)]
    for folder in folders:
        _report(request, str(folder), _describe_security(folder))
    for folder in folders:
        assert private_paths._parent_security(folder)[0] in trusted, str(folder)
    private_paths._windows_ancestry(made / "private")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_a_real_parent_owned_by_an_untrusted_account_is_refused(tmp_path):
    parent, private, _ = _parent_with(tmp_path)

    def set_owner(sid):
        return subprocess.run(
            ["icacls", str(parent), "/setowner", f"*{sid}"],
            check=False, capture_output=True, env=minimal_env(), text=True,
        )

    changed = set_owner("S-1-5-32-545")
    users = private_paths._sid_bytes("S-1-5-32-545")
    if changed.returncode != 0 or private_paths._parent_security(parent)[0] != users:
        # Giving a folder to another account needs a privilege this run lacks.
        # The rule itself is covered on every platform by the owner tests above.
        pytest.skip("cannot give a folder to another account without elevation")
    try:
        with pytest.raises(PrivatePathError) as failure:
            private_paths._windows_ancestry(private)
        assert failure.value.category == "private_path_acl_unsafe"
        assert (failure.value.folder, failure.value.account, failure.value.owner) == (
            str(parent), users, True,
        )
    finally:
        restored = set_owner(private_paths._current_sid_string())
    assert restored.returncode == 0, restored.stderr
    private_paths._windows_ancestry(private)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_a_real_parent_owned_by_someone_other_than_the_process_is_refused(
    tmp_path, monkeypatch
):
    # No privilege is needed: the folder stays with the user who runs the
    # tests, and the check is told the process runs as somebody else.
    parent, private, safe = _parent_with(tmp_path)
    user = private_paths._current_sid()
    taken = subprocess.run(
        ["icacls", str(parent), "/setowner", f"*{private_paths._current_sid_string()}"],
        check=False, capture_output=True, env=minimal_env(), text=True,
    )
    assert taken.returncode == 0, taken.stderr
    assert private_paths._parent_security(parent)[0] == user
    try:
        # With entries for SYSTEM and Administrators only, and then with no
        # entry at all, the entries pass for anyone and the owner decides.
        for entries in ("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", "D:P"):
            _set_dacl(parent, entries)
            assert len(_dacl_entries(parent)) == (2 if "(" in entries else 0)
            private_paths._windows_ancestry(private)
            with monkeypatch.context() as patch:
                patch.setattr(private_paths, "_current_sid", lambda: ACCOUNT)
                with pytest.raises(PrivatePathError) as failure:
                    private_paths._windows_ancestry(private)
            assert failure.value.category == "private_path_acl_unsafe"
            assert (failure.value.folder, failure.value.account, failure.value.owner) == (
                str(parent), user, True,
            )
            assert f"folder {parent} is owned by " in failure.value.describe()
    finally:
        _set_dacl(parent, safe)
    private_paths._windows_ancestry(private)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("command", ["provision", "verify"])
def test_provision_and_verify_name_the_folder_and_account_that_refuse(tmp_path, command):
    parent, private, safe = _parent_with(tmp_path)
    target = private if command == "verify" else parent / "fresh"
    _set_dacl(parent, f"{safe}(A;;0x40000;;;S-1-5-4)")
    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", command, "--path", str(target)],
        check=False, capture_output=True, env=minimal_env(), text=True,
    )
    assert result.returncode != 0
    assert (
        f"private_path_acl_unsafe: folder {parent} can be changed by S-1-5-4" in result.stderr
    ), result.stderr
    assert not (parent / "fresh").exists()
    # A database-opening command gives the category alone.
    with pytest.raises(PrivatePathError) as failure:
        require_private(private)
    assert str(failure.value) == "private_path_acl_unsafe"
    assert failure.value.folder == str(parent)
    name = private_paths._account_name(private_paths._sid_bytes("S-1-5-4"))
    assert name and f"S-1-5-4 ({name}). Move the storage to a folder" in (
        failure.value.describe()
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_a_database_opening_command_gives_the_category_alone(tmp_path):
    parent, private, safe = _parent_with(tmp_path)
    database = private / "teamup.sqlite3"
    _set_dacl(parent, f"{safe}(A;;0x40000;;;S-1-5-4)")
    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "accounts", "--db", str(database), "list"],
        check=False, capture_output=True, env=minimal_env(), text=True,
    )
    assert result.returncode != 0
    assert "private_path_acl_unsafe" in result.stderr
    # Neither the folder nor the account is named outside provision and verify.
    assert str(parent) not in result.stderr
    assert "S-1-5-4" not in result.stderr and "can be changed by" not in result.stderr
    assert not database.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.skipif(not os.environ.get("CI"), reason="creates a folder in the real profile")
def test_the_documented_commands_work_at_the_documented_location():
    # The guide's own commands, in the real %LOCALAPPDATA% (#662). The folder
    # has a name nothing else uses, is new, and is removed again.
    _, local = _real_profile()
    target = local / f"{SERVER_FOLDER}-ci-{uuid4().hex}"
    assert local.is_dir() and not target.exists()

    def run(command):
        return subprocess.run(
            [sys.executable, "-m", "teamup_server.main", command, "--path", str(target)],
            check=False, capture_output=True, env=minimal_env(), text=True,
        )

    try:
        provision = run("provision")
        assert provision.returncode == 0, provision.stderr
        assert target.is_dir()
        verify = run("verify")
        assert verify.returncode == 0, verify.stderr
        assert require_private(target) == target
    finally:
        shutil.rmtree(target, ignore_errors=True)
        # A folder left in the real profile must not pass unnoticed.
        assert not target.exists(), f"left behind in the real profile: {target}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file attributes")
def test_a_missing_parent_is_unreadable_not_a_link(tmp_path):
    # A parent that is not there has no attributes to read (#739).
    with pytest.raises(PrivatePathError) as failure:
        require_private(tmp_path / "missing" / "private")
    assert failure.value.category == "private_path_acl_unavailable"


def _sidecar_checks(tmp_path):
    """Each check that runs before a process opens a database another may be using."""
    from teamup_server.main import _require_windows_database
    from teamup_server.maintenance_notices import MaintenanceNotices

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    notices = MaintenanceNotices(database)
    for path in (database, notices._path):
        path.write_bytes(b"database")

    def guarded():
        with notices._guarded_path(create=False):
            pass

    return {
        "command": (database, lambda: _require_windows_database(database)),
        "notices": (notices._path, lambda: notices._storage_path(create=False)),
        "guarded-notices": (notices._path, guarded),
    }


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("check", ["command", "notices", "guarded-notices"])
def test_a_check_before_opening_tolerates_a_sidecar_being_deleted(
    tmp_path, monkeypatch, check, suffix
):
    """A running Server deletes sidecars while a command checks the same database."""
    from teamup_server import private_paths

    database, run = _sidecar_checks(tmp_path)[check]
    sidecar = Path(f"{database}{suffix}")
    sidecar.write_bytes(b"sidecar")
    real = private_paths._kernel32.CreateFileW

    def create_file(name, *arguments):
        if name == str(sidecar):
            sidecar.unlink(missing_ok=True)
        return real(name, *arguments)

    monkeypatch.setattr(private_paths._kernel32, "CreateFileW", create_file)
    run()
    assert not sidecar.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize("check", ["command", "notices", "guarded-notices"])
def test_a_check_before_opening_refuses_an_unsafe_sidecar(tmp_path, check):
    from teamup_server.maintenance_notices import MaintenanceNoticesUnavailable

    database, run = _sidecar_checks(tmp_path)[check]
    sidecar = Path(f"{database}-wal")
    sidecar.write_bytes(b"sidecar")
    subprocess.run(
        ["icacls", str(sidecar), "/grant", "*S-1-1-0:F"],
        check=True,
        capture_output=True,
        env=minimal_env(),
    )
    with pytest.raises(
        (ValueError, MaintenanceNoticesUnavailable), match="private_path_acl_unsafe"
    ):
        run()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reparse points")
@pytest.mark.parametrize("check", ["command", "notices", "guarded-notices"])
def test_a_check_before_opening_refuses_a_dangling_sidecar_link(tmp_path, check):
    from teamup_server.maintenance_notices import MaintenanceNoticesUnavailable

    database, run = _sidecar_checks(tmp_path)[check]
    sidecar = Path(f"{database}-wal")
    sidecar.symlink_to(tmp_path / "absent")
    assert not sidecar.exists()
    with pytest.raises(
        (ValueError, MaintenanceNoticesUnavailable), match="private_path_reparse"
    ):
        run()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reparse points")
def test_first_setup_refuses_a_dangling_sidecar_link(tmp_path):
    from teamup_server.main import _require_windows_database

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    Path(f"{database}-wal").symlink_to(tmp_path / "absent")
    with pytest.raises(ValueError, match="private_path_sidecar"):
        _require_windows_database(database, allow_create=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows reparse points")
def test_open_storage_refuses_a_dangling_sidecar_link(tmp_path):
    from teamup_server.private_paths import WindowsStorageGuard

    private = create_private_directory(tmp_path / "private")
    database = private / "teamup.sqlite3"
    database.write_bytes(b"database")
    storage = WindowsStorageGuard().acquire(database, create=False)
    try:
        storage.verify()
        Path(f"{database}-wal").symlink_to(tmp_path / "absent")
        with pytest.raises(PrivatePathError) as failure:
            storage.verify()
        assert failure.value.category == "private_path_reparse"
    finally:
        storage.close()


# The rule for the root of a drive (#767). The walk over the folders above a
# path is the same on every platform, so these run with folders made up here.
# Delete a child, change the entries, take ownership, and what includes them.
ROOT_REFUSED = {
    "delete-child": 0x40, "write-dac": 0x40000, "write-owner": 0x80000,
    "generic-all": GENERIC_ALL, "full": FULL,
}
# What Windows gives ordinary users on a default root, and delete, which means
# nothing on the root of a volume.
ROOT_TOLERATED = {
    "add-file": 0x2, "add-subfolder": 0x4, "delete": 0x10000,
    "generic-write": GENERIC_WRITE, "modify": 0x1301BF,
}
SAFE_FOLDER = (ADMINISTRATORS, (_ace(0, 0x3, FULL, ADMINISTRATORS),))


def _walk(path, folders=None, account=ACCOUNT, volume=True, asked=None):
    """Walk the folders above a Windows path; the folders read, and the refusal.

    ``folders`` gives the owner and entries of the folders that matter; any
    other folder belongs to Administrators and grants nothing to anyone else.
    ``volume`` is what Windows answers when asked whether a root is a volume,
    or an exception it fails with; ``asked`` collects the roots it is asked about.
    """
    read = []

    def is_volume(root):
        if asked is not None:
            asked.append(str(root))
        if isinstance(volume, BaseException):
            raise volume
        return volume

    def security(folder):
        read.append(str(folder))
        owner, aces = (folders or {}).get(str(folder), SAFE_FOLDER)
        return owner, private_paths._acl_entries(_acl(*aces))

    try:
        private_paths._check_ancestry(PureWindowsPath(path), security, account, is_volume)
    except PrivatePathError as failure:
        return read, failure
    return read, None


def _root(*aces, owner=ADMINISTRATORS):
    return {"D:\\": (owner, (_ace(0, 0x3, FULL, ADMINISTRATORS), *aces))}


@pytest.mark.parametrize(("path", "read"), [
    ("D:\\TeamUp", ["D:\\"]),
    ("D:\\TeamUp\\teamup.sqlite3", ["D:\\TeamUp", "D:\\"]),
    (
        "C:\\Users\\me\\AppData\\Local\\TeamUp-Server",
        ["C:\\Users\\me\\AppData\\Local", "C:\\Users\\me\\AppData", "C:\\Users\\me",
         "C:\\Users", "C:\\"],
    ),
    ("\\\\host\\share\\TeamUp", ["\\\\host\\share\\"]),
], ids=["under-the-root", "one-folder", "profile", "share"])
def test_every_folder_above_a_path_is_read_and_the_root_last(path, read):
    assert _walk(path) == (read, None)


@pytest.mark.parametrize(("path", "read"), [
    ("TeamUp\\teamup.sqlite3", ["TeamUp"]),
    ("data\\TeamUp\\teamup.sqlite3", ["data\\TeamUp", "data"]),
    ("D:TeamUp\\teamup.sqlite3", ["D:TeamUp"]),
    ("teamup.sqlite3", []),
], ids=["relative", "relative-deeper", "drive-relative", "bare-name"])
def test_a_path_that_is_not_absolute_has_no_root_to_read(path, read):
    # As before #767. The folder such a path starts from is not looked up, and
    # is never judged by the root's rule, which is the looser one.
    unsafe = (USERS, (_ace(0, 0, FULL, USERS),))
    assert _walk(path, {".": unsafe, "D:": unsafe}) == (read, None)


@pytest.mark.parametrize("right", ROOT_REFUSED)
@pytest.mark.parametrize("flags", [*INHERITANCE, 0x3 | INHERIT_ONLY])
@pytest.mark.parametrize(
    "path", ["D:\\TeamUp", "D:\\Data\\TeamUp\\teamup.sqlite3"],
    ids=["under-the-root", "deeper"],
)
def test_a_root_is_refused_for_each_right_to_move_what_is_in_it(right, flags, path):
    everyone = _sid("S-1-1-0")
    read, failure = _walk(path, _root(_ace(0, flags, ROOT_REFUSED[right], everyone)))
    assert read[-1] == "D:\\"
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert (failure.folder, failure.account, failure.owner) == ("D:\\", everyone, False)
    assert failure.describe().startswith(
        "private_path_acl_unsafe: folder D:\\ can be changed by S-1-1-0"
    )


@pytest.mark.parametrize("right", ROOT_TOLERATED)
@pytest.mark.parametrize("flags", [*INHERITANCE, 0x3 | INHERIT_ONLY])
def test_a_root_may_let_others_add_to_it_and_no_other_folder_may(right, flags):
    grant = _ace(0, flags, ROOT_TOLERATED[right], _sid("S-1-5-11"))
    assert _walk("D:\\Data\\TeamUp", _root(grant)) == (["D:\\Data", "D:\\"], None)
    # The same entry one folder down is refused, as it always was.
    read, failure = _walk(
        "D:\\Data\\TeamUp", {"D:\\Data": (ADMINISTRATORS, (grant,))}
    )
    assert read == ["D:\\Data"]
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert failure.folder == "D:\\Data"


def test_every_right_a_root_tolerates_is_tolerated_together():
    tolerated = 0x1F01FF & ~private_paths._ROOT_DANGEROUS_ACCESS
    tolerated |= GENERIC_READ | GENERIC_WRITE | GENERIC_EXECUTE
    assert _walk("D:\\TeamUp", _root(_ace(0, 0x3, tolerated, _sid("S-1-1-0")))) == (
        ["D:\\"], None,
    )
    assert private_paths._ROOT_DANGEROUS_ACCESS == 0x40 | 0x40000 | 0x80000
    # Nothing is refused at a root that an ordinary folder is allowed.
    assert not private_paths._ROOT_DANGEROUS_ACCESS & ~private_paths._DANGEROUS_ACCESS


@pytest.mark.parametrize("name", UNTRUSTED)
def test_each_account_that_is_not_trusted_is_refused_at_a_root(name):
    sid = _sid(UNTRUSTED[name])
    _, failure = _walk("D:\\TeamUp", _root(_ace(0, 0x3, FULL, sid)))
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert (failure.folder, failure.account) == ("D:\\", sid)
    assert _walk("D:\\TeamUp", _root(_ace(0, 0x3, READ, sid)))[1] is None


@pytest.mark.parametrize("name", TRUSTED)
def test_each_trusted_account_may_change_a_root(name):
    assert _walk("D:\\TeamUp", _root(_ace(0, 0x3, FULL, _sid(TRUSTED[name]))))[1] is None


def test_the_account_the_process_runs_as_may_change_a_root():
    root = _root(_ace(0, 0x3, FULL, ACCOUNT))
    assert _walk("D:\\TeamUp", root)[1] is None
    _, failure = _walk("D:\\TeamUp", root, account=_sid("S-1-5-21-11-22-33-1002"))
    assert failure is not None and failure.account == ACCOUNT


@pytest.mark.parametrize("name", OWNERS)
def test_each_trusted_owner_of_a_root_is_accepted(name):
    assert _walk("D:\\TeamUp", _root(owner=_sid(TRUSTED[name])))[1] is None
    assert _walk("D:\\TeamUp", _root(owner=ACCOUNT))[1] is None


@pytest.mark.parametrize("name", [*UNTRUSTED, "creator-owner", "owner-rights"])
def test_each_owner_of_a_root_that_is_not_trusted_is_refused(name):
    owner = _sid({**TRUSTED, **UNTRUSTED}[name])
    read, failure = _walk("D:\\Data\\TeamUp", _root(owner=owner))
    assert read == ["D:\\Data", "D:\\"]
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert (failure.folder, failure.account, failure.owner) == ("D:\\", owner, True)
    # With no entry at all the owner still decides.
    _, failure = _walk("D:\\TeamUp", {"D:\\": (owner, ())})
    assert failure is not None and failure.owner


@pytest.mark.parametrize("name", GRANTING_NAMES)
def test_a_root_is_refused_for_any_kind_of_grant(name):
    _, failure = _walk("D:\\TeamUp", _root(_granting_aces(0x40, USERS)[name]))
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert (failure.folder, failure.account) == ("D:\\", USERS)
    assert _walk("D:\\TeamUp", _root(_granting_aces(0x4, USERS)[name]))[1] is None


@pytest.mark.parametrize("kind", [4, 17, 255])
def test_a_root_with_an_entry_of_an_unknown_kind_is_refused(kind):
    _, failure = _walk("D:\\TeamUp", _root(struct.pack("<BBHI", kind, 0, 8, 0)))
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert (failure.folder, failure.account) == ("D:\\", b"")


@pytest.mark.parametrize("kind", [1, 6, 10, 12])
def test_a_deny_entry_on_a_root_never_excuses_a_grant(kind):
    deny, grant = _ace(kind, 0, FULL, USERS), _ace(0, 0, 0x40, USERS)
    for aces in ((deny, grant), (grant, deny)):
        _, failure = _walk("D:\\TeamUp", _root(*aces))
        assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert _walk("D:\\TeamUp", _root(deny))[1] is None


def test_the_nearest_unsafe_folder_is_the_one_reported():
    grant = _ace(0, 0, FULL, USERS)
    folders = {"D:\\Data": (ADMINISTRATORS, (grant,)), **_root(grant)}
    read, failure = _walk("D:\\Data\\TeamUp", folders)
    assert read == ["D:\\Data"] and failure.folder == "D:\\Data"
    read, failure = _walk("D:\\Other\\TeamUp", folders)
    assert read == ["D:\\Other", "D:\\"] and failure.folder == "D:\\"


def test_a_root_that_cannot_be_read_is_refused_as_any_folder_is():
    def security(folder):
        if str(folder) == "D:\\":
            raise PrivatePathError("private_path_acl_unavailable")
        return ADMINISTRATORS, []

    for path in ("D:\\TeamUp", "D:\\Data\\TeamUp"):
        with pytest.raises(PrivatePathError) as failure:
            private_paths._check_ancestry(
                PureWindowsPath(path), security, ACCOUNT, lambda root: True
            )
        assert failure.value.category == "private_path_acl_unavailable"
        assert failure.value.folder == "D:\\"


def test_the_entries_windows_gives_the_root_of_a_drive():
    system, installer = _sid("S-1-5-18"), _sid(TRUSTED["trusted-installer"])
    authenticated, everyone = _sid("S-1-5-11"), _sid("S-1-1-0")
    # The root of the system drive: Authenticated Users may add a subfolder,
    # and may modify what is created there.
    system_drive = (
        _ace(0, 0x3, FULL, ADMINISTRATORS), _ace(0, 0x3, FULL, system),
        _ace(0, 0x3, READ, USERS), _ace(0, 0, 0x4, authenticated),
        _ace(0, 0x3 | INHERIT_ONLY, 0xE0010000, authenticated),
    )
    folders = {"C:\\": (installer, system_drive)}
    assert _walk("C:\\TeamUp", folders) == (["C:\\"], None)
    # The ordinary rule refuses those same entries, which is why a root has
    # a rule of its own.
    assert _parent_refused(*system_drive)
    # A data volume whose root lets Authenticated Users modify it.
    data = (*system_drive[:3], _ace(0, 0x3, 0x1301BF, authenticated))
    assert _walk("D:\\TeamUp", {"D:\\": (ADMINISTRATORS, data)}) == (["D:\\"], None)
    # A root opened to everyone: anyone may rename D:\TeamUp.
    opened = {"D:\\": (ADMINISTRATORS, (_ace(0, 0x3, FULL, everyone),))}
    for path in ("D:\\TeamUp", "D:\\Data\\TeamUp\\teamup.sqlite3"):
        _, failure = _walk(path, opened)
        assert failure is not None and failure.category == "private_path_acl_unsafe"
        assert (failure.folder, failure.account) == ("D:\\", everyone)


# The bounded retry of a sidecar that refuses to open (#630, #634), with an
# opener and a clock made up here: it runs on every platform.
INVALID = -1


def _open_with(tmp_path, monkeypatch, errors, *, on_call=None):
    """Open a sidecar that fails with each of ``errors`` in turn, then opens.

    The outcome and the number of opens. The caller uses ``retry_clock``.
    """
    sidecar = tmp_path / "teamup.sqlite3-journal"
    sidecar.write_bytes(b"journal")
    calls = []

    def open_sidecar(path):
        assert path == sidecar
        calls.append(path)
        if on_call is not None:
            on_call(sidecar)
        if len(calls) <= len(errors):
            return INVALID, errors[len(calls) - 1]
        return 1234, 0

    try:
        outcome = private_paths._open_sidecar(sidecar, open_sidecar, INVALID)
    except PrivatePathError as failure:
        outcome = failure
    return outcome, len(calls)


def test_a_sidecar_that_opens_is_opened_once(tmp_path, monkeypatch, retry_clock):
    assert _open_with(tmp_path, monkeypatch, []) == (1234, 1)


@pytest.mark.parametrize("denials", [1, 2, 7])
def test_a_sidecar_that_is_denied_is_opened_again_until_it_opens(
    tmp_path, monkeypatch, retry_clock, denials
):
    assert _open_with(tmp_path, monkeypatch, [5] * denials) == (1234, denials + 1)


@pytest.mark.parametrize("error", [2, 3])
def test_a_sidecar_that_windows_cannot_find_is_absent(
    tmp_path, monkeypatch, retry_clock, error
):
    # The name is still there for lexists, and the error alone decides.
    outcome, calls = _open_with(tmp_path, monkeypatch, [5, 5, error])
    assert outcome is private_paths._SIDECAR_ABSENT and calls == 3


@pytest.mark.parametrize("error", [5, 32])
def test_a_sidecar_whose_name_is_gone_after_a_failed_open_is_absent(
    tmp_path, monkeypatch, retry_clock, error
):
    outcome, calls = _open_with(
        tmp_path, monkeypatch, [error] * 9, on_call=lambda sidecar: sidecar.unlink()
    )
    assert outcome is private_paths._SIDECAR_ABSENT and calls == 1


def test_a_sidecar_denied_for_longer_than_the_bound_is_refused(
    tmp_path, monkeypatch, retry_clock
):
    outcome, calls = _open_with(tmp_path, monkeypatch, [5] * 10_000)
    assert isinstance(outcome, PrivatePathError)
    assert outcome.category == "private_path_type"
    assert outcome.__notes__ == ["winerror=5"]
    assert (calls, retry_clock.pauses) == (FULL_RETRY + 1, FULL_RETRY)


@pytest.mark.parametrize("gone_after", [0.02, 0.5, None], ids=["soon", "later", "never"])
def test_the_shipped_retry_outlasts_a_deletion_and_ends_within_a_second(
    tmp_path, monkeypatch, retry_clock, gone_after
):
    # The other tests choose their own bound and pause; this one keeps the real ones.
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", SHIPPED_BOUND)
    monkeypatch.setattr(private_paths, "_SIDECAR_RETRY_PAUSE", SHIPPED_PAUSE)

    def finish_deletion(sidecar):
        if gone_after is not None and retry_clock.now >= gone_after:
            sidecar.unlink()

    outcome, _ = _open_with(
        tmp_path, monkeypatch, [5] * 10_000, on_call=finish_deletion
    )
    if gone_after is None:
        assert isinstance(outcome, PrivatePathError)
    else:
        assert outcome is private_paths._SIDECAR_ABSENT
    # One second, and room for the pause that crosses it.
    assert retry_clock.now < 1.1


def test_a_sidecar_is_not_opened_again_once_the_bound_has_passed(
    tmp_path, monkeypatch, retry_clock
):
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", 0.0)
    outcome, calls = _open_with(tmp_path, monkeypatch, [5] * 9)
    assert isinstance(outcome, PrivatePathError) and calls == 1
    assert outcome.__notes__ == ["winerror=5"]


@pytest.mark.parametrize("error", [1, 4, 6, 32, 33, 87, 1920])
def test_only_access_denied_is_tried_again(tmp_path, monkeypatch, retry_clock, error):
    # 32 is a sharing violation, which a sidecar opened with full sharing never
    # gets from SQLite; it and every other error refuse at once.
    outcome, calls = _open_with(tmp_path, monkeypatch, [error] * 9)
    assert isinstance(outcome, PrivatePathError) and calls == 1
    assert outcome.category == "private_path_type"
    assert outcome.__notes__ == [f"winerror={error}"]


# A root gets the looser rule only when it is the root directory of a volume.
ADD_TO_ROOT = (_ace(0, 0, 0x4, _sid("S-1-5-11")),)
NOT_VOLUMES = {
    "share": "\\\\host\\share\\",
    "long-form-letter": "\\\\?\\D:\\",
    "long-form-share": "\\\\?\\UNC\\host\\share\\",
    "device": "\\\\.\\D:\\",
    "no-drive": "\\",
}


def test_a_root_that_windows_says_is_no_volume_gets_the_stricter_rule():
    asked = []
    read, failure = _walk(
        "D:\\TeamUp", {"D:\\": (ADMINISTRATORS, ADD_TO_ROOT)}, volume=False, asked=asked
    )
    assert (read, asked) == (["D:\\"], ["D:\\"])
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert (failure.folder, failure.account) == ("D:\\", _sid("S-1-5-11"))
    # The same root passes once Windows says it is a volume.
    assert _walk("D:\\TeamUp", {"D:\\": (ADMINISTRATORS, ADD_TO_ROOT)})[1] is None


@pytest.mark.parametrize("answer", [
    None, 0, 1, "yes", OSError(1, "failed"), ValueError("bad"), TypeError("bad"),
], ids=["nothing", "zero", "one", "text", "os-error", "value-error", "type-error"])
def test_a_volume_question_without_a_plain_answer_refuses_the_path(answer):
    # Refused even when the root would pass the stricter rule, and nobody is blamed.
    for folders in (_root(), {"D:\\": (ADMINISTRATORS, ADD_TO_ROOT)}):
        _, failure = _walk("D:\\TeamUp", folders, volume=answer)
        assert failure is not None and failure.category == "private_path_acl_unavailable"
        assert (failure.folder, failure.account) == ("D:\\", b"")


@pytest.mark.parametrize("right", ROOT_TOLERATED)
def test_a_letter_that_is_not_a_volume_may_not_let_others_add_to_it(right):
    # A subst letter or a mapped drive: a folder under another name, which a
    # holder of delete can rename.
    grant = _ace(0, 0, ROOT_TOLERATED[right], _sid("S-1-5-11"))
    _, failure = _walk("D:\\TeamUp", _root(grant), volume=False)
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert failure.folder == "D:\\"
    assert _walk("D:\\TeamUp", _root(), volume=False) == (["D:\\"], None)


STRICT_ROOT_REMEDY = (
    ". This root was not recognised as a local volume, so a stricter rule applies. "
    "Write the path in full with the drive letter of a local volume, or move the "
    "storage to one. Do not change the permissions of this root."
)


@pytest.mark.parametrize("root", ["C:\\", *NOT_VOLUMES.values()])
@pytest.mark.parametrize("cause", ["entry", "owner", "unknown-entry"])
def test_a_root_that_is_not_known_to_be_a_volume_is_never_to_be_changed(root, cause):
    # The entry may be the one Windows puts on every system drive (S-1-5-11).
    owner, aces = {
        "entry": (ADMINISTRATORS, ADD_TO_ROOT),
        "owner": (USERS, ()),
        "unknown-entry": (ADMINISTRATORS, (struct.pack("<BBHI", 4, 0, 8, 0),)),
    }[cause]
    _, failure = _walk(root + "TeamUp", {root: (owner, aces)}, volume=False)
    assert failure is not None and failure.strict_root
    text = failure.describe()
    assert text.startswith(f"private_path_acl_unsafe: folder {root}")
    assert text.endswith(STRICT_ROOT_REMEDY)
    assert "icacls" not in text and "Removing" not in text and "trusted owner" not in text
    assert str(failure) == "private_path_acl_unsafe"


@pytest.mark.parametrize("path", ["D:\\TeamUp", "D:\\Data\\TeamUp"])
@pytest.mark.parametrize("volume", [True, False])
def test_only_a_root_judged_as_a_folder_gets_the_message_for_one(path, volume):
    unsafe = (USERS, ())
    folder = str(PureWindowsPath(path).parent)
    _, failure = _walk(path, {folder: unsafe}, volume=volume)
    assert failure is not None and failure.folder == folder
    expected = folder == "D:\\" and not volume
    assert failure.strict_root is expected
    assert failure.describe().endswith(STRICT_ROOT_REMEDY) is expected
    assert ("/setowner" in failure.describe()) is not expected


def test_a_strict_root_that_cannot_be_read_gets_no_remedy():
    def security(folder):
        raise PrivatePathError("private_path_acl_unavailable")

    with pytest.raises(PrivatePathError) as failure:
        private_paths._check_ancestry(
            PureWindowsPath("\\TeamUp"), security, ACCOUNT, lambda root: True
        )
    assert failure.value.describe() == "private_path_acl_unavailable: folder \\"


def test_windows_saying_a_root_is_no_mount_point_is_an_answer():
    assert private_paths._volume_answer(False, 87) is False


@pytest.mark.parametrize("error", [0, 1, 2, 3, 5, 8, 21, 31, 50, 123, 1117, 4390])
def test_any_other_error_leaves_the_volume_question_open(error):
    with pytest.raises(PrivatePathError) as failure:
        private_paths._volume_answer(False, error)
    assert failure.value.category == "private_path_acl_unavailable"
    assert failure.value.__notes__ == [f"winerror={error}"]
    # The walk names the root and blames no account, although the root holds an
    # entry that the stricter rule would refuse.
    _, refusal = _walk(
        "D:\\TeamUp", {"D:\\": (ADMINISTRATORS, ADD_TO_ROOT)}, volume=failure.value
    )
    assert refusal is failure.value
    assert refusal.describe() == (
        "private_path_acl_unavailable: folder D:\\. Windows did not say whether this "
        f"root is a local volume (error {error})."
    )
    assert str(refusal) == "private_path_acl_unavailable"


def test_a_volume_that_was_found_is_one():
    assert private_paths._volume_answer(True, 0) is True


@pytest.mark.parametrize("name", NOT_VOLUMES)
@pytest.mark.parametrize("right", [*ROOT_TOLERATED, *ROOT_REFUSED])
def test_a_root_without_a_plain_drive_letter_is_judged_as_any_folder(name, right):
    root = NOT_VOLUMES[name]
    assert PureWindowsPath(root + "TeamUp").parent == PureWindowsPath(root)
    mask = {**ROOT_TOLERATED, **ROOT_REFUSED}[right]
    asked = []
    folders = {root: (ADMINISTRATORS, (_ace(0, 0, mask, _sid("S-1-5-11")),))}
    read, failure = _walk(root + "TeamUp", folders, asked=asked)
    # Windows is not even asked: whatever it answered, such a root is not
    # known to be one that cannot be renamed.
    assert (read, asked) == ([root], [])
    assert failure is not None and failure.category == "private_path_acl_unsafe"
    assert failure.folder == root
    assert _walk(root + "TeamUp\\teamup.sqlite3") == ([root + "TeamUp", root], None)


@pytest.mark.parametrize("letter", ["C", "d", "Z"])
def test_windows_is_asked_about_a_root_with_a_plain_drive_letter_only(letter):
    asked = []
    root = f"{letter}:\\"
    assert _walk(root + "Data\\TeamUp", {root: (ADMINISTRATORS, ADD_TO_ROOT)},
                 asked=asked) == ([root + "Data", root], None)
    assert asked == [root]


def _security_text(folder):
    """The owner and every entry of a real folder, for the test log."""
    owner, entries = private_paths._parent_security(folder)
    listed = " ".join(
        f"({kind};{flags:#x};{mask:#x};{private_paths._sid_text(sid) if sid else '-'})"
        for kind, flags, mask, sid in entries
    )
    return f"owner {private_paths._sid_text(owner)}; entries {listed}"


def _verdict(folder, refused):
    """How one list of refused rights judges the entries of a real folder."""
    try:
        private_paths._require_parent_acl(
            private_paths._parent_security(folder)[1], private_paths._current_sid(),
            refused,
        )
    except PrivatePathError as failure:
        if failure.account:
            return f"refuses {private_paths._sid_text(failure.account)}"
        return "refuses"
    return "accepts the entries"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_the_real_roots_of_the_drives_in_use_are_inspected_and_pass(
    tmp_path, request, monkeypatch
):
    # Nothing is created or changed in a root; they are only read.
    system = Path(Path(os.environ.get("SystemRoot", "C:\\Windows")).anchor)
    temporary = Path(tmp_path.anchor)
    assert system.is_dir() and system == system.parent
    assert temporary.is_dir() and temporary == temporary.parent
    for root in map(Path, os.listdrives()):
        # What each drive of this machine carries, and how both rules judge it.
        try:
            _report(request, str(root), (
                f"volume query {private_paths._volume_query(root)}; {_security_text(root)}; "
                f"root rule {_verdict(root, private_paths._ROOT_DANGEROUS_ACCESS)}; "
                f"ancestor rule {_verdict(root, private_paths._DANGEROUS_ACCESS)}"
            ))
        except PrivatePathError as failure:
            _report(request, str(root), f"not readable: {failure.category}")
    assert private_paths._is_volume_root(system), (
        f"Windows does not report the system drive root {system} as a volume. The "
        "volume detection has a false negative: the stricter rule would then refuse "
        "every default install, because a default system root lets users add folders."
    )
    assert private_paths._is_volume_root(temporary), (
        f"Windows does not report {temporary}, the root these tests keep their files "
        "under, as a volume"
    )
    # The tolerated case on a true volume root, read only: the system root
    # holds an entry that any other folder is refused for, and passes as a root.
    assert _verdict(system, private_paths._DANGEROUS_ACCESS).startswith("refuses"), (
        f"the system root {system} grants ordinary users nothing here, so this "
        "machine does not exercise what the root rule tolerates"
    )
    for root in {system, temporary}:
        assert _verdict(root, private_paths._ROOT_DANGEROUS_ACCESS) == "accepts the entries"
        private_paths._require_parent_owner(
            private_paths._parent_security(root)[0], private_paths._current_sid()
        )
        # A private root directly under the drive root has the root as its
        # only ancestor.
        private_paths._windows_ancestry(root / "TeamUp-Server")
    # The same system root, reached by a path without a drive letter, is not
    # known to be a volume and gets the stricter rule.
    with monkeypatch.context() as patch:
        patch.chdir(system)
        with pytest.raises(PrivatePathError) as failure:
            private_paths._windows_ancestry(Path("\\TeamUp-Server"))
    assert (failure.value.category, failure.value.folder) == (
        "private_path_acl_unsafe", "\\"
    )
    assert failure.value.describe().endswith(STRICT_ROOT_REMEDY)
    # The whole chain above a folder of this test, the root included.
    read = []
    real = private_paths._parent_security

    def security(folder):
        read.append(folder)
        return real(folder)

    private_paths._check_ancestry(
        tmp_path / "private", security, private_paths._current_sid(),
        private_paths._is_volume_root,
    )
    assert read[0] == tmp_path and read[-1] == temporary
    assert read == [tmp_path, *tmp_path.parents]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows volumes")
def test_a_real_letter_for_the_root_of_a_volume_is_that_root():
    # Read only. The letter is another name for the system root, which cannot be
    # renamed, so what ordinary users may add there is tolerated here too.
    system = Path(Path(os.environ.get("SystemRoot", "C:\\Windows")).anchor)
    root = _as_a_drive(system)
    try:
        assert private_paths._volume_query(root) == (True, 0)
        private_paths._windows_ancestry(root / "TeamUp-Server")
    finally:
        _remove_drive(root)


def _as_a_drive(folder):
    """Give ``folder`` a drive letter of its own with ``subst``; the new root.

    ``subst`` needs no privilege and lasts until it is removed. The letter is
    the folder under another name, so it is a volume only for the root of one.
    """
    for letter in "ZYXWVUTSRQPONMLKJIHG":
        if os.path.exists(f"{letter}:\\"):
            continue
        made = subprocess.run(
            ["subst", f"{letter}:", str(folder)],
            check=False, capture_output=True, env=minimal_env(), text=True,
        )
        # Another test process may have taken the letter in the meantime.
        if made.returncode == 0:
            return Path(f"{letter}:\\")
    raise AssertionError("no spare drive letter for subst")


def _remove_drive(root):
    subprocess.run(
        ["subst", root.drive, "/D"],
        check=False, capture_output=True, env=minimal_env(), text=True,
    )


@pytest.fixture
def drive(tmp_path):
    """A folder of this test that also has a drive letter, and the root of that letter.

    This proves that the root of a path is read with the real calls, and that
    a letter which is not a volume gets the stricter rule. It proves nothing
    about what a true volume root tolerates; the system drive does that.
    """
    folder = tmp_path / "volume"
    folder.mkdir()
    safe = f"D:P(A;OICI;FA;;;{private_paths._current_sid_string()})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    _set_dacl(folder, safe)
    root = _as_a_drive(folder)
    try:
        assert root == root.parent and root.is_dir()
        assert (root / "private").parent == root
        assert not private_paths._is_volume_root(root), (
            "Windows reports a subst letter as a volume, so the looser rule would "
            "apply to a folder that can be renamed"
        )
        yield folder, root, safe
    finally:
        _remove_drive(root)
        _set_dacl(folder, safe)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
@pytest.mark.parametrize(
    "mask", [0x40, 0x40000, 0x80000, FULL, 0x2, 0x4, 0x10000],
    ids=["delete-child", "write-dac", "write-owner", "full", "add-file",
         "add-subfolder", "delete"],
)
@pytest.mark.parametrize("group", ["S-1-1-0", "S-1-5-11", "S-1-5-32-545"])
def test_a_real_root_that_is_not_a_volume_is_refused_for_each_right_to_change_it(
    drive, mask, group
):
    folder, root, safe = drive
    private = root / "private"
    # The folder is the root of its letter: it is the only folder read.
    assert not _ancestry_refused(private)
    _set_dacl(folder, f"{safe}(A;;{mask:#x};;;{group})")
    assert _stored(folder, group) == [(0, mask)], "the entry was not stored"
    with pytest.raises(PrivatePathError) as failure:
        private_paths._windows_ancestry(private)
    assert failure.value.category == "private_path_acl_unsafe"
    assert (failure.value.folder, failure.value.account, failure.value.owner) == (
        str(root), private_paths._sid_bytes(group), False,
    )
    # Every entry point that takes a path refuses it for the same reason.
    with pytest.raises(PrivatePathError) as failure:
        create_private_directory(private)
    assert failure.value.category == "private_path_acl_unsafe"
    assert not private.exists()
    _set_dacl(folder, safe)
    assert not _ancestry_refused(private)
    require_private(create_private_directory(private))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL")
def test_a_real_subst_root_works_only_with_the_entries_of_a_private_folder(
    drive, request
):
    folder, root, safe = drive
    _report(request, "volume query of a subst letter", private_paths._volume_query(root))
    # With the entries of a default system drive the letter is refused, because
    # it is not a volume; a true volume root passes with them.
    _set_dacl(folder, f"{safe}(A;;0x4;;;AU)(A;OICIIO;GRGWGXSD;;;AU)(A;OICI;0x1200a9;;;BU)")
    with pytest.raises(PrivatePathError) as failure:
        create_private_directory(root / "private")
    assert failure.value.category == "private_path_acl_unsafe"
    assert failure.value.folder == str(root)
    _set_dacl(folder, safe)
    private = create_private_directory(root / "private")
    require_private(private)
    database = private / "teamup.sqlite3"
    storage = private_paths.WindowsStorageGuard().acquire(database, create=True)
    try:
        storage.verify()
    finally:
        storage.close()
    # The cause, as verify prints it, ends with the remedy.
    _set_dacl(folder, f"{safe}(A;;0x40;;;WD)")
    with pytest.raises(PrivatePathError) as failure:
        require_private(private)
    assert failure.value.describe().startswith(
        f"private_path_acl_unsafe: folder {root} can be changed by S-1-1-0"
    )
    assert failure.value.describe().endswith(STRICT_ROOT_REMEDY)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows volumes")
def test_a_real_check_refuses_while_the_volume_query_fails(tmp_path, monkeypatch):
    # As with a DACL that cannot be read. The guard itself keeps no memory of it.
    private = create_private_directory(tmp_path / "private")
    storage = private_paths.WindowsStorageGuard().acquire(
        private / "teamup.sqlite3", create=True
    )
    try:
        storage.verify()
        with monkeypatch.context() as patch:
            patch.setattr(private_paths, "_volume_query", lambda root: (False, 1117))
            with pytest.raises(PrivatePathError) as failure:
                storage.verify()
        assert failure.value.category == "private_path_acl_unavailable"
        assert failure.value.folder == tmp_path.anchor
        storage.verify()
    finally:
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows volumes")
def test_the_cost_of_the_volume_query_is_printed(tmp_path, request):
    # A record for the log. No limit: a shared machine's speed proves nothing.
    root = Path(tmp_path.anchor)
    calls = 1000
    started = time.perf_counter()
    for _ in range(calls):
        private_paths._volume_query(root)
    elapsed = time.perf_counter() - started
    _report(request, f"{calls} volume queries of {root}", f"{elapsed / calls * 1e6:.1f} us each")


def _hold_delete_pending(path):
    """Mark a file for deletion on a handle that stays open; the handle and its closer.

    This is the deletion Windows did before POSIX deletes: the name stays
    visible, and cannot be opened, until the last handle closes (#634).
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    # DELETE and read-attributes access, shared for reading, writing and deleting.
    handle = kernel32.CreateFileW(str(path), 0x00010000 | 0x80, 0x7, None, 3, 0, None)
    assert handle != private_paths._INVALID_HANDLE_VALUE, (
        f"winerror={ctypes.get_last_error()}"
    )
    # FileDispositionInfo (4) with DeleteFile set; not the POSIX form.
    delete = wintypes.BOOLEAN(True)
    assert kernel32.SetFileInformationByHandle(
        handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)
    ), f"winerror={ctypes.get_last_error()}"
    closed = []

    def close():
        if not closed:
            closed.append(True)
            assert kernel32.CloseHandle(handle)

    return handle, close


def _require_delete_pending(sidecar, handle):
    """The state #634 asks to be confirmed before anything is concluded from it."""
    assert os.path.lexists(sidecar), "the name is gone, so nothing would be retried"
    assert private_paths._windows_delete_pending(handle)
    assert private_paths._windows_open_sidecar(sidecar) == (
        private_paths._INVALID_HANDLE_VALUE, private_paths._ERROR_ACCESS_DENIED,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_a_real_sidecar_being_deleted_is_retried_until_it_is_gone(
    tmp_path, monkeypatch, request
):
    """No open is faked: the sidecar really is delete-pending (#634)."""
    # The time is real too. A bound that no pause of the machine reaches (#853)
    # costs nothing, because the retry ends when the name goes.
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", 60.0)
    # What a plain delete of an open file leaves on this volume, for the record.
    probe = tmp_path / "probe"
    probe.write_bytes(b"probe")
    shared, _ = private_paths._windows_open_sidecar(probe)
    assert shared != private_paths._INVALID_HANDLE_VALUE
    try:
        probe.unlink()
        _report(request, "name visible after a plain delete of an open file",
                os.path.lexists(probe))
    except OSError as error:
        _report(request, "a plain delete of an open file", f"winerror={error.winerror}")
    finally:
        private_paths._kernel32.CloseHandle(shared)

    storage, sidecar = _sidecar_storage(tmp_path)
    handle, close = _hold_delete_pending(sidecar)
    try:
        _require_delete_pending(sidecar, handle)
        real = private_paths._windows_open_sidecar
        opens = []

        def counted(path):
            result = real(path)
            if str(path) == str(sidecar):
                opens.append(result)
                # After two real refusals the other handle closes, as SQLite's does.
                if len(opens) == 2:
                    close()
            return result

        monkeypatch.setattr(private_paths, "_windows_open_sidecar", counted)
        storage.verify()
        denied = (private_paths._INVALID_HANDLE_VALUE, private_paths._ERROR_ACCESS_DENIED)
        assert opens[:2] == [denied, denied]
        # The name is looked up after each refusal, so when the close removes it
        # at once there is no third open. Something else, a virus scanner for
        # one, may hold the file longer; then the last open may not find it.
        gone = (private_paths._INVALID_HANDLE_VALUE, private_paths._ERROR_FILE_NOT_FOUND)
        assert all(result == denied for result in opens[2:-1])
        assert opens[-1] in (denied, gone)
        assert not os.path.lexists(sidecar)
    finally:
        close()
        storage.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
def test_a_real_sidecar_that_stays_delete_pending_past_the_bound_refuses(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", 0.2)
    storage, sidecar = _sidecar_storage(tmp_path)
    handle, close = _hold_delete_pending(sidecar)
    try:
        _require_delete_pending(sidecar, handle)
        with pytest.raises(PrivatePathError) as failure:
            storage.verify()
        assert failure.value.category == "private_path_type"
        assert failure.value.__notes__ == ["winerror=5"]
        # Still pending: the refusal was not a deletion that finished late.
        _require_delete_pending(sidecar, handle)
        close()
        storage.verify()
        assert not os.path.lexists(sidecar)
    finally:
        close()
        storage.close()
