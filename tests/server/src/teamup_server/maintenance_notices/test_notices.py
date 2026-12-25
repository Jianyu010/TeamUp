import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from teamup_server import maintenance_notices
from teamup_server.maintenance_notices import (
    MaintenanceNotices,
    MaintenanceNoticesUnavailable,
)
from teamup_server.private_paths import (
    PrivatePathError,
    WindowsStorageGuard,
    create_private_directory,
)

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
START = "2026-11-30T12:01:00Z"
END = "2026-11-30T12:04:00Z"
MESSAGE = "Sending messages and updating tasks may be interrupted."


def announce(store, notice_id="job-1", starts_at=START, ends_at=END, message=MESSAGE):
    return store.announce(notice_id, starts_at, ends_at, message)


def test_announcement_and_finish_survive_restart_and_exact_retries(tmp_path):
    clock = [NOW]
    database = tmp_path / "server.db"

    def owner():
        return MaintenanceNotices(database, clock=lambda: clock[0])

    assert owner().current() is None
    pending = announce(owner(), starts_at="2026-11-30T20:01:00+08:00")
    assert pending["id"] == "job-1"
    assert pending["message"] == MESSAGE
    assert datetime.fromisoformat(pending["starts_at"]) == NOW + timedelta(minutes=1)
    assert pending["expires_at"] == pending["ends_at"]
    assert pending["outcome"] is pending["finished_at"] is None
    assert owner().current() == pending
    assert announce(owner()) == pending
    assert not database.exists()

    clock[0] += timedelta(minutes=2)
    finished = owner().finish("job-1", "rolled_back")
    assert finished["outcome"] == "rolled_back"
    assert datetime.fromisoformat(finished["finished_at"]) == clock[0]
    expiration = datetime.fromisoformat(finished["expires_at"])
    assert expiration == clock[0] + timedelta(days=1)
    clock[0] = expiration - timedelta(microseconds=1)
    assert owner().current() == finished
    assert owner().finish("job-1", "rolled_back") == finished
    assert announce(owner()) == finished
    clock[0] = expiration
    assert owner().current() is None
    with pytest.raises(ValueError, match="outcome"):
        owner().finish("job-1", "completed")


def test_expired_notice_does_not_block_new_notice_or_hide_it_on_late_finish(tmp_path):
    clock = [NOW]
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: clock[0])
    announce(store)
    clock[0] = datetime.fromisoformat(END)
    assert store.current() is None
    current = announce(store, "job-2", END, "2026-11-30T12:05:00Z")
    assert store.finish("job-1", "failed")["outcome"] == "failed"
    assert store.current() == current
    assert store.finish("job-2", "completed")["outcome"] == "completed"


def test_conflicting_announcements_are_serialized_across_owners(tmp_path):
    database = tmp_path / "server.db"
    ready = Barrier(2)

    def publish(notice_id):
        ready.wait(timeout=5)
        try:
            return announce(MaintenanceNotices(database, clock=lambda: NOW), notice_id)
        except ValueError as error:
            assert "active" in str(error)
            return None

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(publish, ("job-1", "job-2")))
    (accepted,) = [notice for notice in results if notice]
    assert MaintenanceNotices(database, clock=lambda: NOW).current() == accepted


@pytest.mark.skipif(sys.platform != "win32", reason="Windows storage guard create race")
def test_create_race_fallback_refuses_a_swapped_file(tmp_path, monkeypatch):
    """Losing the create race retries once; a swapped file is still refused."""
    database = tmp_path / "server.db"
    store = MaintenanceNotices(database, clock=lambda: NOW)
    original = WindowsStorageGuard.acquire
    calls = []

    def acquire(self, path, *, create):
        calls.append(create)
        if create:
            # The concurrent winner left a directory at the path; the fallback
            # must run the full check on it and refuse.
            path.mkdir()
            raise PrivatePathError("private_path_identity_changed")
        return original(self, path, create=create)

    def unexpected_sqlite_open(*args, **kwargs):
        pytest.fail("SQLite opened unsafe maintenance storage")

    monkeypatch.setattr(WindowsStorageGuard, "acquire", acquire)
    monkeypatch.setattr(
        "teamup_server.maintenance_notices.sqlite3.connect", unexpected_sqlite_open
    )
    with pytest.raises(MaintenanceNoticesUnavailable):
        announce(store)
    assert calls == [True, False]


def test_invalid_writes_leave_existing_notice_intact(tmp_path):
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: NOW)
    for values in (
        {"notice_id": "invalid id"},
        {"starts_at": "2026-11-30T12:01:00"},
        {"starts_at": "2026-11-30T12:02:00+00:60"},
        {"ends_at": START},
        {"starts_at": "2026-11-30T11:00:00Z", "ends_at": NOW.isoformat()},
        {"message": " "},
        {"message": "x" * 501},
    ):
        with pytest.raises(ValueError):
            announce(store, **values)
    assert store.current() is None
    pending = announce(store)
    with pytest.raises(ValueError, match="different"):
        announce(store, message="Conflicting change")
    with pytest.raises(ValueError, match="Unknown"):
        store.finish("unknown", "completed")
    with pytest.raises(ValueError, match="outcome"):
        store.finish("job-1", "healthy")
    assert store.current() == pending


def test_notice_survives_retargeting_configured_database_symlink(tmp_path):
    previous = tmp_path / "previous.db"
    restored = tmp_path / "restored.db"
    previous.touch()
    restored.touch()
    configured = tmp_path / "server.db"
    configured.symlink_to(previous)
    pending = announce(MaintenanceNotices(configured, clock=lambda: NOW))

    configured.unlink()
    configured.symlink_to(restored)
    assert MaintenanceNotices(configured, clock=lambda: NOW).current() == pending


@pytest.mark.parametrize(
    "kind",
    [
        "symlink", "dangling", "hardlink", "mode", "owner", "directory",
        "journal", "dangling-journal",
    ],
)
def test_sidecar_and_journal_are_checked_before_open(tmp_path, monkeypatch, kind):
    sidecar = tmp_path / "server.db.maintenance-notices.sqlite3"
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: NOW)
    announce(store)
    unrelated = tmp_path / "unrelated"
    if kind in {"symlink", "dangling", "hardlink"}:
        sidecar.rename(unrelated)
        if kind == "hardlink":
            os.link(unrelated, sidecar)
        else:
            sidecar.symlink_to(unrelated if kind == "symlink" else tmp_path / "absent")
    elif kind == "mode":
        if sys.platform == "win32":
            # chmod only toggles the read-only attribute on Windows; widen the
            # file ACL with an untrusted principal so the guard must refuse it.
            subprocess.run(
                ["icacls", str(sidecar), "/grant", "*S-1-1-0:(R)"],
                check=True,
                capture_output=True,
            )
        else:
            sidecar.chmod(0o640)
    elif kind == "owner":
        from pathlib import Path

        lstat = Path.lstat

        def owner_for_path(path):
            original = lstat(path)
            if path != sidecar:
                return original
            entry = list(original)
            entry[4] = original.st_uid + 1
            return os.stat_result(entry)

        monkeypatch.setattr(Path, "lstat", owner_for_path)
    elif kind == "directory":
        sidecar.unlink()
        sidecar.mkdir()
    elif kind == "dangling-journal":
        # The suffix loop must refuse a journal link whose target is missing,
        # not skip it because exists() follows the link.
        (tmp_path / (sidecar.name + "-journal")).symlink_to(tmp_path / "absent")
    else:
        (tmp_path / (sidecar.name + "-journal")).symlink_to(unrelated)

    def unexpected_sqlite_open(*args, **kwargs):
        pytest.fail("SQLite opened unsafe maintenance storage")

    monkeypatch.setattr("teamup_server.maintenance_notices.sqlite3.connect", unexpected_sqlite_open)
    try:
        for operation in (
            store.current,
            lambda: announce(store, "other"),
            lambda: store.finish("job-1", "completed", if_present=True),
        ):
            with pytest.raises(MaintenanceNoticesUnavailable):
                operation()
    finally:
        if sys.platform == "win32" and kind == "mode":
            # Restore the inherited owner-only ACL so the private root stays valid.
            subprocess.run(
                ["icacls", str(sidecar), "/reset"], check=True, capture_output=True
            )


@pytest.mark.parametrize("alias", [False, True], ids=["direct", "through-alias"])
def test_writable_parent_or_alias_ancestor_is_rejected(tmp_path, alias):
    common = tmp_path / "shared"
    common.mkdir()
    common.chmod(0o770)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (common / "alias").symlink_to(private, target_is_directory=True)
    folder = common / "alias" if alias else common
    store = MaintenanceNotices(folder / "server.db", clock=lambda: NOW)
    with pytest.raises(MaintenanceNoticesUnavailable):
        store.current()
    with pytest.raises(MaintenanceNoticesUnavailable):
        announce(store)
    assert list(private.iterdir()) == []


def test_trusted_parent_alias_and_configured_filename_share_the_private_store(tmp_path):
    storage = tmp_path / "private"
    storage.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(storage, target_is_directory=True)
    pending = announce(MaintenanceNotices(alias / "server.db", clock=lambda: NOW))
    assert MaintenanceNotices(storage / "server.db", clock=lambda: NOW).current() == pending


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junction alias check")
def test_private_storage_direct_access_works_but_a_junction_alias_is_refused(
    tmp_path, monkeypatch
):
    private = create_private_directory(tmp_path / "private")
    pending = announce(MaintenanceNotices(private / "server.db", clock=lambda: NOW))
    assert MaintenanceNotices(private / "server.db", clock=lambda: NOW).current() == pending
    alias = tmp_path / "alias"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(alias), str(private)],
        check=True,
        capture_output=True,
    )
    try:
        def unexpected_sqlite_open(*args, **kwargs):
            pytest.fail("SQLite opened unsafe maintenance storage")

        monkeypatch.setattr(
            "teamup_server.maintenance_notices.sqlite3.connect", unexpected_sqlite_open
        )
        with pytest.raises(MaintenanceNoticesUnavailable):
            MaintenanceNotices(alias / "server.db", clock=lambda: NOW).current()
    finally:
        alias.rmdir()


def test_opt_in_missing_finish_changes_only_existing_exact_notice(tmp_path):
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: NOW)
    assert store.finish("missing", "completed", if_present=True) is None
    # Windows provisioning leaves its one-use first-setup marker in the private
    # root; only the notice storage itself must be absent.
    assert [
        path for path in tmp_path.iterdir() if path.name != ".teamup-first-setup"
    ] == []
    pending = announce(store)
    assert store.finish("joB-1", "failed", if_present=True) is None
    assert store.current() == pending
    finished = store.finish("job-1", "completed", if_present=True)
    assert finished["outcome"] == "completed"
    assert finished == store.finish("job-1", "completed", if_present=True)
    with pytest.raises(ValueError, match="different outcome"):
        store.finish("job-1", "rolled_back", if_present=True)
    with pytest.raises(ValueError, match="outcome"):
        store.finish("missing", "bad", if_present=True)


def _storage(store, monkeypatch):
    """Every way the owner finds its files, the Windows ones on every platform."""

    def guarded():
        with store._guarded_path(create=False) as (path, _):
            return path

    def windows_path():
        with monkeypatch.context() as patch:
            patch.setattr(maintenance_notices, "sys", SimpleNamespace(platform="win32"))
            return store._storage_path(create=False)

    return guarded, windows_path


def _fail_looks(patch, blocked, failure):
    """Make every look at one path fail; Path.lstat() goes through os.stat."""

    def failing(real):
        def look(path, *arguments, **options):
            if str(path) == str(blocked):
                raise failure
            return real(path, *arguments, **options)

        return look

    for name in ("stat", "lstat"):
        patch.setattr(os, name, failing(getattr(os, name)))


@pytest.mark.parametrize("error", [5, 1450, 53])
def test_windows_does_not_take_a_failed_look_for_no_notice(tmp_path, monkeypatch, error):
    """A failed look is unavailable (#844); only "not found" means no notice."""
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: NOW)
    storage = _storage(store, monkeypatch)
    assert [find() for find in storage] == [None, None]
    announce(store)
    if sys.platform == "win32":
        failure = OSError(0, "injected", None, error)
    else:
        # Python raises FileNotFoundError for 53 as well as for 2 and 3.
        failure = OSError(2 if error == 53 else 22, "injected")
        failure.winerror = error
    with monkeypatch.context() as patch:
        _fail_looks(patch, tmp_path / "server.db.maintenance-notices.sqlite3", failure)
        for find in storage:
            with pytest.raises(MaintenanceNoticesUnavailable, match="private_path_type"):
                find()


def test_a_notice_that_cannot_be_looked_at_is_unavailable(tmp_path, monkeypatch):
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: NOW)
    assert store.current() is None
    pending = announce(store)
    with monkeypatch.context() as patch:
        _fail_looks(
            patch, tmp_path / "server.db.maintenance-notices.sqlite3",
            PermissionError(13, "injected"),
        )
        for operation in (
            store.current,
            lambda: announce(store, "other"),
            lambda: store.finish("job-1", "completed", if_present=True),
        ):
            with pytest.raises(MaintenanceNoticesUnavailable):
                operation()
    assert store.current() == pending


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_a_journal_that_cannot_be_looked_at_is_still_checked(tmp_path, monkeypatch, suffix):
    store = MaintenanceNotices(tmp_path / "server.db", clock=lambda: NOW)
    journal = tmp_path / f"server.db.maintenance-notices.sqlite3{suffix}"
    journal.write_bytes(b"unsafe")
    storage = _storage(store, monkeypatch)

    def check(path):
        if path == journal:
            raise PrivatePathError("private_path_owner_mismatch")

    monkeypatch.setattr(maintenance_notices, "require_windows_sidecar", check)
    with monkeypatch.context() as patch:
        _fail_looks(patch, journal, PermissionError(13, "injected"))
        for find in storage:
            with pytest.raises(MaintenanceNoticesUnavailable, match="owner_mismatch"):
                find()
