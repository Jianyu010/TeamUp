import os
import sqlite3
import struct
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from teamup_server import private_paths
from teamup_server.private_paths import (
    PrivatePathError,
    create_private_directory,
    require_private,
)

from tests._env import PROCESS_START_TIMEOUT, minimal_env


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
        administrators = private_paths._sid_bytes("S-1-5-32-544")
        patch.setattr(private_paths, "_current_sid", lambda: administrators)
        with pytest.raises(PrivatePathError) as failure:
            require_private(directory)
        assert failure.value.category == "private_path_owner_mismatch"
        with pytest.raises(PrivatePathError) as failure:
            require_private(file, directory=False)
        assert failure.value.category == "private_path_owner_mismatch"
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
def test_sidecar_denied_while_being_deleted_keeps_storage_open(tmp_path, monkeypatch):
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
def test_sidecar_denied_past_the_bound_still_refuses(tmp_path, monkeypatch):
    from teamup_server import private_paths

    monkeypatch.setattr(private_paths, "SIDECAR_RETRY_SECONDS", 0.1)
    storage, sidecar = _sidecar_storage(tmp_path)
    try:
        calls = _denied_then_real(monkeypatch, sidecar, 10_000)
        with pytest.raises(PrivatePathError) as failure:
            storage.verify()
        assert failure.value.category == "private_path_type"
        assert "winerror=5" in failure.value.__notes__
        assert 1 < len(calls) < 10_000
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


def _dacl_kinds(path):
    """The kind of each permission entry now on ``path``."""
    import ctypes

    descriptor, dacl = ctypes.c_void_p(), ctypes.c_void_p()
    status = private_paths._advapi32.GetNamedSecurityInfoW(
        str(path), 1, 0x00000004, None, None, ctypes.byref(dacl), None,
        ctypes.byref(descriptor),
    )
    assert status == 0 and dacl and descriptor, f"winerror={status}"
    try:
        return [entry[0] for entry in private_paths._acl_at(dacl)]
    finally:
        private_paths._kernel32.LocalFree(descriptor)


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
