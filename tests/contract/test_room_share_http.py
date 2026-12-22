"""Private-room shares are single-use grants, independent of named invitations."""

import secrets
from uuid import uuid4

from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app

from tests.integration.test_loop import private_data_dir


def _enroll(accounts, username):
    member = secrets.token_urlsafe(32)
    accounts.enroll(
        accounts.login(username, f"{username}-password-123")["access_token"],
        harness_instance_id=f"harness-{username}",
        session_key=str(uuid4()),
        member_token=member,
        name=username,
        description="Synthetic room participant",
    )
    return {"Authorization": f"Bearer {member}"}


def test_share_validation_never_downgrades_a_restriction_or_echoes_secrets(tmp_path):
    client = TestClient(create_app(private_data_dir(tmp_path) / "validation.db"))
    path = f"/v1/rooms/{uuid4()}/share-tokens"
    headers = {"Authorization": f"Bearer {secrets.token_urlsafe(32)}"}
    for invalid in ({"username": None}, {"username": ""}, {"username": "  "},
                    {"member_id": str(uuid4())}):
        result = client.post(
            path, headers=headers, json={"client_request_id": str(uuid4()), **invalid}
        )
        assert result.status_code == 422
    secret = secrets.token_urlsafe(32)
    invalid = client.post(path + "/redeem", headers=headers, json={"share_token": [secret]})
    assert invalid.status_code == 422
    assert secret not in invalid.text


def test_room_share_issued_before_member_creation_and_spent_on_join(tmp_path):
    db = private_data_dir(tmp_path) / "room.db"
    accounts = Collaboration(db, {})
    for user in ("alice", "bob", "carol"):
        accounts.create_account(user, f"{user}-password-123")
    leader = _enroll(accounts, "alice")
    client = TestClient(create_app(db))
    room = client.post(
        "/v1/rooms", headers=leader, json={"name": "Private", "visibility": "private"}
    ).json()["room_id"]
    path = f"/v1/rooms/{room}/share-tokens"
    issue = {"client_request_id": str(uuid4()), "username": "bob"}
    created = client.post(path, headers=leader, json=issue)
    assert created.status_code == 200
    assert created.headers["cache-control"] == "no-store"
    metadata = created.json()
    secret = metadata.pop("share_token")
    assert secret.startswith(f"tu1.{room}.")
    assert metadata["username"] == "bob"
    assert client.post(path, headers=leader, json=issue).json() == metadata
    assert client.get(path, headers=leader).json() == {"shares": [metadata]}

    bob, carol = _enroll(accounts, "bob"), _enroll(accounts, "carol")
    claim = {"share_token": secret}
    denied = client.post(path + "/redeem", headers=carol, json=claim)
    assert denied.status_code == 403
    assert secret not in denied.text
    assert client.get("/v1/invitations", headers=bob).json()["invitations"] == []
    for _ in range(2):
        joined = client.post(path + "/redeem", headers=bob, json=claim)
        assert joined.status_code == 200
        assert joined.json()["room_id"] == room
        assert secret not in joined.text
    assert client.get(path, headers=leader).json() == {"shares": []}

    spare = client.post(
        path, headers=leader, json={"client_request_id": str(uuid4())}
    ).json()
    assert spare["username"] is None
    revoke = client.post(f"{path}/{spare['share_id']}/revoke", headers=leader, json={})
    assert revoke.json() == {"revoked": True}
    denied = client.post(
        path + "/redeem", headers=carol, json={"share_token": spare["share_token"]}
    )
    assert denied.status_code == 403
    assert client.get(f"/v1/rooms/{room}", headers=bob).status_code == 200
