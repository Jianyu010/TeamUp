"""Closed Server storage is the documented 503 `unavailable` over HTTP (#630)."""

import secrets

import pytest
from fastapi.testclient import TestClient
from teamup_core import collaboration as core
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app

PASSWORD = "storage-closed-password"


# The maintenance notice is one of the gateway's special routes; the account
# member list takes the ordinary error path.
@pytest.mark.parametrize("route", ["/v1/maintenance-notice", "/v1/account/members"])
def test_closed_storage_answers_503_unavailable(tmp_path, monkeypatch, route):
    database = tmp_path / "server.db"
    keys = {"legacy": secrets.token_urlsafe(32)}
    collaboration = Collaboration(database, keys)
    collaboration.create_account("viewer", PASSWORD)
    with TestClient(create_app(database, keys), raise_server_exceptions=False) as client:
        token = collaboration.login("viewer", PASSWORD, "enrollment")["access_token"]

        def closed(self):
            raise CollaborationError("storage_closed")

        monkeypatch.setattr(core.Collaboration, "_connect", closed)
        response = client.get(route, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 503
    assert response.json() == {
        "error": {"code": "unavailable", "message": "The requested service is unavailable."}
    }
