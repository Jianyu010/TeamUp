from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from teamup_server.maintenance_notices import MaintenanceNotices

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
