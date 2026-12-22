"""Closed Server storage is the documented 503 `unavailable` over HTTP (#630)."""

import secrets

from fastapi.testclient import TestClient
from teamup_core import collaboration as core
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app

PASSWORD = "storage-closed-password"


def test_closed_storage_answers_503_unavailable(tmp_path, monkeypatch):
    database = tmp_path / "server.db"
    keys = {"legacy": secrets.token_urlsafe(32)}
    collaboration = Collaboration(database, keys)
    collaboration.create_account("viewer", PASSWORD)
    with TestClient(create_app(database, keys), raise_server_exceptions=False) as client:
        token = collaboration.login("viewer", PASSWORD, "enrollment")["access_token"]

        def closed(self):
            raise CollaborationError("storage_closed")

        monkeypatch.setattr(core.Collaboration, "_connect", closed)
        response = client.get(
            "/v1/maintenance-notice", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == 503
    assert response.json() == {
        "error": {"code": "unavailable", "message": "The requested service is unavailable."}
    }
