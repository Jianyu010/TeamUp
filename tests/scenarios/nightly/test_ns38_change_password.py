"""Exercise the desktop password flow with installed Client and Server processes."""

import pytest

from tests.scenarios._desktop_offline import WORKSPACE, grant_header, live, sign_in
from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import console_listener
from tests.scenarios._stack import new_secret


@pytest.mark.scenario("NS-38", "Changing a password ends human sessions and preserves the agent")
def test_desktop_password_change(ws, workspace_venv):
    with (
        room_sync_stack(ws, workspace_venv, desktop=True) as stack,
        console_listener(stack.first_reader, desktop=True) as (desktop, _),
    ):
        grant = sign_in(desktop, stack)["offline_grant"]
        live(desktop, grant)
        other = stack.api.call(
            "POST", "/v1/auth/login",
            json={"username": stack.account, "password": stack.password},
        )["access_token"]
        new_password = new_secret()

        def change(current):
            return desktop.post(
                "/api/password",
                headers={"Origin": str(desktop.base_url).rstrip("/")},
                json={"current_password": current, "new_password": new_password},
            )

        assert change(new_secret()).status_code == 401
        assert desktop.get("/api/login").json()["state"] == "ready"
        assert change(stack.password).status_code == 200
        assert desktop.get("/api/login").json()["state"] == "sign_in_required"
        assert desktop.get(WORKSPACE, headers=grant_header(grant)).status_code == 409
        assert stack.api.call(
            "GET", "/v1/auth/capabilities?include_session_status=true", other,
            error="session_revoked",
        ) == 401
        assert sign_in(desktop, stack, automatic=False, expected=401)["state"] == "wrong_credentials"
        stack.password = new_password
        renewed = sign_in(desktop, stack, automatic=False)["offline_grant"]
        assert renewed != grant
        live(desktop, renewed)
        agent = stack.api.call("GET", "/v1/members/me", stack.reader.token)
        assert agent["member_id"] == stack.reader.member_id
