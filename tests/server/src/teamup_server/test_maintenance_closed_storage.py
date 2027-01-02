"""The clean-up pass ends quietly when the storage closes under it (#1175)."""

import logging
import sqlite3

import pytest
from teamup_core import collaboration as collaboration_module
from teamup_core.collaboration import Collaboration, CollaborationError
from test_task_tracer import Clock, collaboration, team


class _ClosingPass(Collaboration):
    """Closes the storage during the first sweep, between two sweeps."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started: list[str] = []

    def sweep_room_leadership(self) -> bool:
        self.started.append("sweep_room_leadership")
        self.close()
        return False

    def sweep_private_rooms(self) -> bool:
        self.started.append("sweep_private_rooms")
        return super().sweep_private_rooms()

    def sweep_child_rooms(self) -> bool:
        self.started.append("sweep_child_rooms")
        return super().sweep_child_rooms()

    def archive_inactive_rooms(self) -> bool:
        self.started.append("archive_inactive_rooms")
        return super().archive_inactive_rooms()

    def _sweep_room_log(self) -> bool:
        self.started.append("_sweep_room_log")
        return super()._sweep_room_log()

    def sweep_liveness(self) -> bool:
        self.started.append("sweep_liveness")
        return super().sweep_liveness()


def test_a_pass_meeting_closed_storage_ends_quietly_without_starting_more_sweeps(
    tmp_path, caplog
):
    clock = Clock()
    service = collaboration(tmp_path, clock)
    team(service)
    closing = _ClosingPass(tmp_path / "team.sqlite3", {}, clock=clock)
    with caplog.at_level(logging.ERROR, logger=collaboration_module.__name__):
        caplog.clear()
        assert closing.maintain_rooms() is False
    assert closing.started == ["sweep_room_leadership", "sweep_private_rooms"]
    errors = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]
    assert errors == []
    assert "Traceback" not in caplog.text
    assert "maintenance sweep failed" not in caplog.text


class _FailingSweep(Collaboration):
    error: Exception = RuntimeError("sweep failed")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started: list[str] = []

    def sweep_child_rooms(self) -> bool:
        self.started.append("sweep_child_rooms")
        raise self.error

    def archive_inactive_rooms(self) -> bool:
        self.started.append("archive_inactive_rooms")
        return super().archive_inactive_rooms()

    def sweep_liveness(self) -> bool:
        self.started.append("sweep_liveness")
        return super().sweep_liveness()


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.OperationalError("database is locked"),
        CollaborationError("not_found"),
        RuntimeError("sweep failed"),
    ],
)
def test_any_other_sweep_failure_still_logs_a_traceback_and_continues(
    tmp_path, caplog, error
):
    clock = Clock()
    service = collaboration(tmp_path, clock)
    team(service)
    failing = _FailingSweep(tmp_path / "team.sqlite3", {}, clock=clock)
    failing.error = error
    with caplog.at_level(logging.ERROR, logger=collaboration_module.__name__):
        caplog.clear()
        failing.maintain_rooms()
    failed = [
        record
        for record in caplog.records
        if record.getMessage() == "The sweep_child_rooms maintenance sweep failed"
    ]
    assert len(failed) == 1
    assert failed[0].exc_info is not None
    assert failing.started == [
        "sweep_child_rooms",
        "archive_inactive_rooms",
        "sweep_liveness",
    ]
