"""``create_app`` runs maintenance at startup and then at the chosen cadence."""

import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app


@pytest.mark.parametrize(
    "cadence, repeats", [(timedelta(days=1), False), (timedelta(milliseconds=20), True)]
)
def test_maintenance_follows_the_cadence(tmp_path, monkeypatch, cadence, repeats):
    passes = []
    maintain = Collaboration.maintain_rooms

    def counted(self):
        passes.append(None)
        return maintain(self)

    monkeypatch.setattr(Collaboration, "maintain_rooms", counted)
    with TestClient(create_app(tmp_path / "team.db", maintenance_cadence=cadence)):
        deadline = time.monotonic() + (10 if repeats else 0.5)
        while time.monotonic() < deadline and not (repeats and len(passes) > 1):
            time.sleep(0.01)
    assert passes
    assert (len(passes) > 1) is repeats
