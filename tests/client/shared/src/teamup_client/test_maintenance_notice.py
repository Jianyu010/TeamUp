import asyncio
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._notices import open_store
from teamup_client._upstream import Upstream
from teamup_client.main import build_coordinator

SERVER = "https://teamup.example.test"
TOKEN = "test-account-token"


@pytest.mark.parametrize(
    "status, expected",
    [
        (200, {"state": "unsupported", "reason": "server_route_missing"}),
        (401, {"state": "unauthorized"}),
        (503, {"state": "unavailable"}),
    ],
)
def test_older_server_notice_fallback_revalidates_current_account(tmp_path, status, expected):
    requested = []

    def respond(request):
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.method == "GET"
        requested.append(request.url.path)
        if request.url.path == "/v1/maintenance-notice":
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        assert request.url.path == "/v1/auth/capabilities"
        if status == 200:
            return httpx.Response(status, json={"admin": False})
        return httpx.Response(status, json={"error": {"code": "unauthorized"}})

    async def exercise():
        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(base_url=SERVER, transport=transport) as client:
            with open_store(tmp_path / "client.sock") as notices:
                config = SimpleNamespace(
                    server_url=SERVER, enrollment_key=None, account_token=TOKEN,
                    bindings=(), installs=(),
                )
                coordinator = build_coordinator(
                    config, Upstream([client], client), notices, None, None, {},
                    signed_in_console=True,
                )
                assert await coordinator.console_maintenance_notice() == expected

    asyncio.run(exercise())
    assert requested == ["/v1/maintenance-notice", "/v1/auth/capabilities"]
