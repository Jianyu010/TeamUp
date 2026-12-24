"""Exercise the password change with installed Client and Server processes.

POSIX drives it through the desktop Console's private route. Native Windows has no
desktop Console and no offline grant (``docs/modules/client-console.md:176``), so it
drives the account endpoint the Console forwards to
(``docs/modules/account-login-v1.md``#self-service-password-change-355) and checks
the same outcome on the plain loopback Console.
"""

import sys

import pytest

from tests.scenarios._desktop_offline import WORKSPACE, grant_header, live, sign_in
from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import console_listener, console_login
from tests.scenarios._stack import new_secret


def supported_password_change(ws, workspace_venv):
    """The account endpoint, with the outcome checked on the loopback Console."""
    with (
        room_sync_stack(ws, workspace_venv) as stack,
        console_listener(stack.first_reader) as (console, _),
    ):
        console_login(console, stack.account, stack.password)
        other = stack.api.call(
            "POST",
            "/v1/auth/login",
            json={"username": stack.account, "password": stack.password},
        )["access_token"]
        changer = stack.api.call(
            "POST",
            "/v1/auth/login",
            json={"username": stack.account, "password": stack.password},
        )["access_token"]
        new_password = new_secret()

        def change(current):
            return stack.api.call(
                "POST",
                "/v1/auth/password",
                changer,
                json={"current_password": current, "new_password": new_password},
            )

        assert (
            stack.api.call(
                "POST",
                "/v1/auth/password",
                changer,
                json={
                    "current_password": new_secret(),
                    "new_password": new_password,
                },
                error="unauthorized",
            )
            == 401
        )
        assert console.get("/api/login").json()["state"] == "ready"
        assert change(stack.password) == {"state": "ready"}
        # Every human session ends, including the one that changed the password.
        for ended in (other, changer):
            assert (
                stack.api.call(
                    "GET",
                    "/v1/auth/capabilities?include_session_status=true",
                    ended,
                    error="session_revoked",
                )
                == 401
            )
        # The old password stops working and the new one signs in.
        assert (
            stack.api.call(
                "POST",
                "/v1/auth/login",
                json={"username": stack.account, "password": stack.password},
                error="unauthorized",
            )
            == 401
        )
        console_login(console, stack.account, new_password)
        # The agent's credentials and grants are unchanged.
        agent = stack.api.call("GET", "/v1/members/me", stack.reader.token)
        assert agent["member_id"] == stack.reader.member_id


@pytest.mark.scenario("NS-38", "Changing a password ends human sessions and preserves the agent")
def test_desktop_password_change(ws, workspace_venv):
    if sys.platform == "win32":
        supported_password_change(ws, workspace_venv)
        return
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


@pytest.mark.scenario(
    "NS-38.01",
    "A revoked human sign-in ends the Console session",
)
def test_a_revoked_sign_in_ends_the_console_session(ws, workspace_venv):
    """The Console must ask to sign in again once every human session is revoked.

    This is NS-38's sixth assertion, on the Console that every platform has.
    """
    with (
        room_sync_stack(ws, workspace_venv) as stack,
        console_listener(stack.first_reader) as (console, _),
    ):
        console_login(console, stack.account, stack.password)
        changer = stack.api.call(
            "POST",
            "/v1/auth/login",
            json={"username": stack.account, "password": stack.password},
        )["access_token"]
        stack.api.call(
            "POST",
            "/v1/auth/password",
            changer,
            json={"current_password": stack.password, "new_password": new_secret()},
        )
        # Loading the workspace is what asks the Server about the account.
        assert console.get("/api/workspace").status_code == 409
        assert console.get("/api/login").json()["state"] == "sign_in_required"
