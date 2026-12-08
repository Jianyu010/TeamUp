import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app
from test_console_server import console_token
from test_contract import auth, credential
from test_server_accounts import NEW_PASSWORD, PASSWORD, login, login_token


def test_admin_capabilities_follow_current_grants_and_session_purpose(tmp_path):
    db = tmp_path / "teamup.db"
    owner = Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    with TestClient(create_app(db)) as client:
        enrollment = auth(login_token(client, "alice", PASSWORD))
        console = auth(console_token(client, "alice", PASSWORD))
        path = "/v1/auth/capabilities"
        assert client.get(path, headers=enrollment).json() == {"admin": False}
        assert client.get(path, headers=console).status_code == 401
        assert client.get(path, headers=auth(credential("agent"))).status_code == 401
        owner.grant_console_read("alice")
        assert client.get(path, headers=enrollment).json() == {"admin": True}
        assert client.get("/v1/console/capabilities", headers=console).json() == {
            "maintenance": False,
            "accounts": False,
            "server_updates": False,
        }
        owner.set_maintenance_grant("alice", "logs_read", True)
        assert client.get("/v1/console/capabilities", headers=console).json() == {
            "maintenance": True,
            "accounts": False,
            "server_updates": False,
        }
        owner.revoke_console_read("alice")
        assert client.get(path, headers=enrollment).json() == {"admin": False}
        assert (
            client.get("/v1/console/capabilities", headers=console).status_code == 403
        )


def test_account_session_status_distinguishes_expiry_from_revocation(tmp_path, monkeypatch):
    db = tmp_path / "teamup.db"
    clock = 1_800_000_000
    monkeypatch.setattr("teamup_server.collaboration.time", lambda: clock)
    owner = Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    with TestClient(create_app(db)) as client:
        enrollment = auth(login(client, "alice", PASSWORD).json()["access_token"])
        console = auth(owner.login("alice", PASSWORD, "console")["access_token"])
        path = "/v1/auth/capabilities"
        query = {"include_owner": "true", "include_session_status": "true"}
        live = client.get(path, params=query, headers=enrollment)
        assert live.status_code == 200 and live.json()["owner_id"]
        clock += 8 * 60 * 60
        expired = client.get(path, params=query, headers=enrollment)
        assert expired.status_code == 401
        assert expired.json()["error"]["code"] == "session_expired"
        assert expired.headers["cache-control"] == "no-store"
        assert client.get(path, headers=enrollment).json()["error"]["code"] == "unauthorized"

        owner.reset_account_password("alice", NEW_PASSWORD)
        revoked = client.get(path, params=query, headers=enrollment)
        assert revoked.status_code == 401
        assert revoked.json()["error"]["code"] == "session_revoked"
        assert revoked.headers["cache-control"] == "no-store"
        renewed = auth(login(client, "alice", NEW_PASSWORD).json()["access_token"])
        owner.disable_account("alice")
        assert client.get(path, params=query, headers=renewed).json()["error"]["code"] == "session_revoked"
        for headers in ({}, console, auth(credential("agent"))):
            rejected = client.get(path, params=query, headers=headers)
            assert rejected.status_code == 401
            assert rejected.json()["error"]["code"] == "unauthorized"


def test_account_admin_manages_standard_credentials_and_keeps_own_grant(tmp_path):
    db = tmp_path / "teamup.db"
    owner = Collaboration(db, {})
    for name in ("alice", "operator"):
        owner.create_account(name, PASSWORD)
        owner.grant_console_read(name)
    with TestClient(create_app(db)) as client:
        alice = auth(console_token(client, "alice", PASSWORD))
        enrollment = auth(login_token(client, "alice", PASSWORD))
        path = "/v1/console/accounts"
        credentials = {"username": "new-user", "password": PASSWORD}
        assert client.post(path, headers=alice, json=credentials).status_code == 403
        owner.set_account_admin("alice", granted=True)
        assert (
            client.post(path, headers=enrollment, json=credentials).status_code == 401
        )
        assert client.post(path, headers=alice, json=credentials).status_code == 201
        assert client.post(path, headers=alice, json=credentials).status_code == 409
        old = auth(login_token(client, "new-user", PASSWORD))
        updated = {"password": NEW_PASSWORD}
        assert (
            client.post(
                f"{path}/operator/password", headers=alice, json=updated
            ).status_code
            == 403
        )
        assert client.post(f"{path}/alice/disable", headers=alice).status_code == 403
        assert (
            client.post(
                f"{path}/new-user/password", headers=alice, json=updated
            ).status_code
            == 200
        )
        assert client.get("/v1/auth/capabilities", headers=old).status_code == 401
        assert login(client, "new-user", NEW_PASSWORD).status_code == 200
        assert client.post(f"{path}/new-user/disable", headers=alice).status_code == 200
        assert client.post(f"{path}/new-user/disable", headers=alice).status_code == 200
        assert login(client, "new-user", NEW_PASSWORD).status_code == 401
        response = client.get(path, headers=alice)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "accounts": [
                {
                    "username": "alice",
                    "disabled": False,
                    "can_reset_password": False,
                    "can_disable": False,
                },
                {
                    "username": "new-user",
                    "disabled": True,
                    "can_reset_password": False,
                    "can_disable": False,
                },
                {
                    "username": "operator",
                    "disabled": False,
                    "can_reset_password": False,
                    "can_disable": False,
                },
            ]
        }
        assert (
            client.post(
                f"{path}/alice/password", headers=alice, json=updated
            ).status_code
            == 403
        )
        Collaboration(db, {}).reset_account_password("alice", NEW_PASSWORD)
        assert client.get(path, headers=alice).status_code == 401
        refreshed = auth(console_token(client, "alice", NEW_PASSWORD))
        assert client.get(path, headers=refreshed).status_code == 200
        Collaboration(db, {}).set_account_admin("alice", granted=False)
        assert client.get(path, headers=refreshed).status_code == 403


def test_password_reset_rechecks_target_grants_after_hashing(tmp_path, monkeypatch):
    db = tmp_path / "teamup.db"
    owner, local_cli = Collaboration(db, {}), Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    owner.create_account("bob", PASSWORD)
    owner.grant_console_read("alice")
    owner.set_account_admin("alice", granted=True)
    token = owner.login("alice", PASSWORD, "console")["access_token"]
    hash_password = owner._new_password_digest

    def promote_after_hashing(password, operator_token):
        digest = hash_password(password, operator_token)
        local_cli.grant_console_read("bob")
        return digest

    monkeypatch.setattr(owner, "_new_password_digest", promote_after_hashing)
    with pytest.raises(CollaborationError) as result:
        owner.reset_account_password("bob", NEW_PASSWORD, operator_token=token)
    assert result.value.code == "forbidden"
    assert owner.login("bob", PASSWORD, "console")["access_token"]


def test_admin_session_uses_current_enrollment_account_and_expires_with_it(
    tmp_path, monkeypatch
):
    db = tmp_path / "teamup.db"
    clock = 1_800_000_000
    monkeypatch.setattr("teamup_server.collaboration.time", lambda: clock)
    owner = Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    with TestClient(create_app(db)) as client:
        source = login(client, "alice", PASSWORD).json()
        enrollment = auth(source["access_token"])
        path = "/v1/auth/console-session"
        assert client.post(path, headers=enrollment).status_code == 403
        assert client.post(path, headers=auth(credential("agent"))).status_code == 401

        owner.grant_console_read("alice")
        early = client.post(path, headers=enrollment)
        assert early.status_code == 200
        assert early.json()["expires_at"] == clock + 3600
        owner.reset_account_password("alice", NEW_PASSWORD)
        assert (
            client.get(
                "/v1/console/rooms", headers=auth(early.json()["access_token"])
            ).status_code
            == 401
        )
        assert client.post(path, headers=enrollment).status_code == 401
        source = login(client, "alice", NEW_PASSWORD).json()
        enrollment = auth(source["access_token"])
        clock = source["expires_at"] - 5
        response = client.post(path, headers=enrollment)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        issued = response.json()
        assert set(issued) == {"username", "access_token", "expires_at"}
        assert issued["username"] == "alice"
        assert issued["expires_at"] == source["expires_at"]
        assert issued["access_token"] != source["access_token"]
        console = auth(issued["access_token"])
        assert client.get("/v1/console/rooms", headers=console).status_code == 200
        assert client.get("/v1/auth/capabilities", headers=console).status_code == 401
        assert client.post(path, headers=console).status_code == 401
        assert client.post(path, headers=enrollment, json={}).status_code == 422

        owner.revoke_console_read("alice")
        assert client.get("/v1/console/rooms", headers=console).status_code == 403
        assert client.post(path, headers=enrollment).status_code == 403
        clock = source["expires_at"]
        assert client.post(path, headers=enrollment).status_code == 401
        assert client.get("/v1/console/rooms", headers=console).status_code == 401


def test_server_deploy_grant_is_explicit_persistent_and_protects_operator(tmp_path):
    from teamup_server import account_cli

    db = tmp_path / "teamup.db"
    owner = Collaboration(db, {})
    for username in ("deploy-user", "account-admin"):
        owner.create_account(username, PASSWORD)
    owner.grant_console_read("account-admin")
    owner.set_account_admin("account-admin", granted=True)

    def grant(command):
        args = account_cli.parser().parse_args(["--db", str(db), command, "deploy-user"])
        account_cli.run(args, Collaboration(db, {}))

    grant("grant-server-deploy")
    grant("grant-server-deploy")
    with TestClient(create_app(db)) as client:
        admin = auth(console_token(client, "account-admin", PASSWORD))
        deploy = auth(console_token(client, "deploy-user", PASSWORD))
        capabilities = "/v1/console/capabilities"
        accounts = "/v1/console/accounts"
        assert client.get(capabilities, headers=deploy).status_code == 403
        assert client.post(accounts + "/deploy-user/disable", headers=admin).status_code == 403
        assert client.post(
            accounts + "/deploy-user/password", headers=admin, json={"password": NEW_PASSWORD}
        ).status_code == 403
        owner.grant_console_read("deploy-user")
        assert client.get(capabilities, headers=deploy).json() == {
            "maintenance": False, "accounts": False, "server_updates": True
        }
        assert client.get(accounts, headers=deploy).status_code == 403
        assert client.get("/v1/console/maintenance/health", headers=deploy).status_code == 403

        grant("revoke-server-deploy")
        grant("revoke-server-deploy")
        assert client.get(capabilities, headers=deploy).json()["server_updates"] is False


def test_workspace_session_renewal_is_scoped_and_survives_original_expiry(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from secrets import token_urlsafe

    db = tmp_path / "teamup.db"
    clock = 1_800_000_000
    monkeypatch.setattr("teamup_server.collaboration.time", lambda: clock)
    owner = Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    secret = token_urlsafe(32)
    path = "/v1/auth/session/renew"
    with TestClient(create_app(db)) as client:
        base = {"username": "alice", "password": PASSWORD}
        response = client.post("/v1/auth/login", json={**base, "renewal_secret": secret})
        assert response.status_code == 200
        session = response.json()
        assert set(session) == {"access_token", "expires_at"}
        token = session["access_token"]

        def renew(bearer=token, proof=secret):
            return client.post(path, headers=auth(bearer), json={"renewal_secret": proof})

        assert renew(proof=token_urlsafe(32)).status_code == 401
        assert renew(client.post("/v1/auth/login", json=base).json()["access_token"]).status_code == 401
        assert client.post("/v1/auth/login", json={
            **base, "purpose": "console", "renewal_secret": secret,
        }).status_code == 422
        assert renew().json() == {"expires_at": session["expires_at"]}

        clock = session["expires_at"] - 3600
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: renew(), range(2)))
        deadline = clock + 8 * 3600
        for result in results:
            assert result.status_code == 200
            assert result.headers["cache-control"] == "no-store"
            assert result.json() == {"expires_at": deadline}

        clock = session["expires_at"]
        assert client.get("/v1/auth/capabilities", headers=auth(token)).status_code == 200
        assert renew().json() == {"expires_at": deadline}
        clock = deadline
        expired = renew()
        assert expired.status_code == 401
        assert expired.json()["error"]["code"] == "session_expired"
        assert expired.headers["cache-control"] == "no-store"

        live = client.post("/v1/auth/login", json={**base, "renewal_secret": secret}).json()
        clock = live["expires_at"] - 1
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(renew, live["access_token"])
            reset = pool.submit(owner.reset_account_password, "alice", NEW_PASSWORD)
            reset.result()
            during_reset = pending.result()
        assert during_reset.status_code in {200, 401}
        if during_reset.status_code == 401:
            assert during_reset.json()["error"]["code"] == "session_revoked"
        revoked = renew(live["access_token"])
        assert revoked.status_code == 401
        assert revoked.json()["error"]["code"] == "session_revoked"
