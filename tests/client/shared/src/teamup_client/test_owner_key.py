"""The owner credential exists only when the profile has an owner secret (#773)."""

import asyncio
import base64
import hashlib
import hmac
from types import SimpleNamespace

import pytest
from teamup_client import main
from teamup_client._config import Install, owner_key
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError

# What anyone could compute if an empty secret produced an owner credential.
PUBLIC_OWNER = (
    base64.urlsafe_b64encode(hmac.new(b"", b"teamup-owner-v1", hashlib.sha256).digest())
    .decode()
    .rstrip("=")
)


@pytest.mark.parametrize("account_token", [None, ""])
@pytest.mark.parametrize("enrollment_key", [None, ""])
def test_no_owner_credential_without_an_owner_secret(tmp_path, account_token, enrollment_key):
    config = SimpleNamespace(
        server_url="http://localhost", socket_path="socket", account_token=account_token,
        enrollment_key=enrollment_key, bindings=(), installs=(Install("key-a", "ag-a"),),
    )
    assert owner_key(config) is None
    with open_store(tmp_path / "client.sock") as notices:
        coordinator = main.build_coordinator(config, None, notices, None, None, {})
        for method, params in (("sessions", {}), ("console_open", {"profile": "profile"})):
            with pytest.raises(ClientError) as failure:
                asyncio.run(coordinator.execute(PUBLIC_OWNER, method, params))
            assert failure.value.code == "unauthorized"
