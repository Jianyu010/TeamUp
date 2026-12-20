import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app
from teamup_server.maintenance_notices import MaintenanceNotices

NOTICE = "/v1/maintenance-notice"
PASSWORD = "notice-test-password"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_notice_is_read_only_and_available_to_a_signed_in_account_without_agents(tmp_path):
    database = tmp_path / "server.db"
    legacy_key = secrets.token_urlsafe(32)
    keys = {"legacy": legacy_key}
    collaboration = Collaboration(database, keys)
    collaboration.create_account("viewer", PASSWORD)
    collaboration.create_account("operator", PASSWORD)
    collaboration.grant_console_read("operator")
    with TestClient(create_app(database, keys)) as client:
        viewer = collaboration.login("viewer", PASSWORD, "enrollment")["access_token"]
        initial = client.get(NOTICE, headers=bearer(viewer))
        assert initial.status_code == 200
        assert initial.headers["cache-control"] == "no-store"
        assert initial.json() == {"notice": None}

        now = datetime.now(UTC)
        notice = MaintenanceNotices(database).announce(
            "release-01", (now + timedelta(minutes=1)).isoformat(),
            (now + timedelta(minutes=3)).isoformat(), "TeamUp sends may be interrupted.",
        )
        assert client.get(NOTICE, headers=bearer(viewer)).json() == {"notice": notice}
        assert client.post(NOTICE, headers=bearer(viewer)).status_code == 405
        assert client.request("GET", NOTICE, headers=bearer(viewer), json={}).status_code == 422

        console = collaboration.login("operator", PASSWORD, "console")["access_token"]
        member_token = secrets.token_urlsafe(32)
        registered = client.post(
            "/v1/members", headers=bearer(legacy_key), json={
                "harness_instance_id": "harness", "session_key": "session",
                "name": "member", "description": "Member", "member_token": member_token,
            },
        )
        assert registered.status_code == 200
        for headers in ({}, *map(bearer, (legacy_key, console, member_token, "invalid"))):
            response = client.get(NOTICE, headers=headers)
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthorized"
        collaboration.disable_account("viewer")
        assert client.get(NOTICE, headers=bearer(viewer)).status_code == 401


@pytest.mark.parametrize("reset", [False, True], ids=["expired", "revoked"])
def test_notice_read_rechecks_existing_enrollment_sessions(tmp_path, reset, monkeypatch):
    database = tmp_path / "server.db"
    clock = datetime.now(UTC).timestamp()
    monkeypatch.setattr("teamup_core.collaboration.time", lambda: clock)
    collaboration = Collaboration(database, {})
    collaboration.create_account("viewer", PASSWORD)
    session = collaboration.login("viewer", PASSWORD, "enrollment")
    with TestClient(create_app(database)) as client:
        headers = bearer(session["access_token"])
        assert client.get(NOTICE, headers=headers).status_code == 200
        if reset:
            collaboration.reset_account_password("viewer", "renewed-test-password")
        else:
            clock = session["expires_at"]
        denied = client.get(NOTICE, headers=headers)
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "unauthorized"


def test_gateway_fails_closed_on_unsafe_sidecar(tmp_path):
    database = tmp_path / "server.db"
    collaboration = Collaboration(database, {})
    collaboration.create_account("viewer", PASSWORD)
    token = collaboration.login("viewer", PASSWORD, "enrollment")["access_token"]
    sidecar = tmp_path / "server.db.maintenance-notices.sqlite3"
    sidecar.touch(mode=0o640)
    if sys.platform == "win32":
        subprocess.run(
            ["icacls", str(sidecar), "/grant", "Administrators:F"],
            check=True,
            capture_output=True,
        )
    else:
        sidecar.chmod(0o640)
    with TestClient(create_app(database)) as client:
        assert client.get(NOTICE).status_code == 401
        response = client.get(NOTICE, headers=bearer(token))
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["error"]["code"] == "unavailable"
