"""``create_app`` runs maintenance at startup and then at the chosen cadence.

Without a cadence it never runs, not even at startup: that pass runs on its own
thread, so on a slow machine it could land after a test created its room (#687).
"""

import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app


@pytest.mark.parametrize(
    "cadence, expected",
    [(None, 0), (timedelta(days=1), 1), (timedelta(milliseconds=20), 2)],
)
def test_maintenance_follows_the_cadence(tmp_path, monkeypatch, cadence, expected):
    passes = []
    maintain = Collaboration.maintain_rooms

    def counted(self):
        passes.append(None)
        return maintain(self)

    monkeypatch.setattr(Collaboration, "maintain_rooms", counted)
    with TestClient(create_app(tmp_path / "team.db", maintenance_cadence=cadence)):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(passes) < expected:
            time.sleep(0.01)
        time.sleep(0.5)
    assert len(passes) >= 2 if expected == 2 else len(passes) == expected
