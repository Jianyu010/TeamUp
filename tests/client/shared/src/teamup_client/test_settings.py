import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest
from teamup_client import settings
from teamup_client._config import ConfigError, read_config
from teamup_client._connection import SSHProvider, SSHSettings
from teamup_client.communication import ProviderError


def call(op, provider=None, **kwargs):
    return asyncio.run(
        settings.handle(
            {"op": op, "provider": provider, **kwargs}, Path("/trusted/ssh.py")
        )
    )


def test_all_five_adapters_and_no_secret_defaults():
    forms = call("describe")["providers"]
    assert {form["id"] for form in forms} == {"ssh", "http", "https", "slack", "feishu"}
    for form in forms:
        assert len({f["id"] for f in form["fields"]}) == len(form["fields"])
        assert not any(
            f.get("type") == "password" and "value" in f for f in form["fields"]
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.12:8765",
        "http://localhost@other.example",
        "https://127.0.0.1",
        "http://127.0.0.1:65536",
        "http://localhost/a",
    ],
)
def test_rejects_non_loopback_and_invalid_local_http_before_probe(url):
    with patch("teamup_client._server_settings._probe") as probe:
        with pytest.raises((ConfigError, ProviderError)):
            call("test", "http", values={"url": url})
        probe.assert_not_called()


@pytest.mark.parametrize(
    "kind,url", [("http", "http://127.0.0.1:8765"), ("https", "https://test.example")]
)
def test_direct_test_and_create_are_separate(kind, url):
    with TemporaryDirectory() as directory:
        target = Path(directory) / "client.json"
        with patch("teamup_client._server_settings._probe") as probe:
            assert call("test", kind, values={"url": url}) == {"state": "ready"}
            probe.assert_awaited_once_with(url, None)
            assert not target.exists()
            call("create", kind, values={"url": url}, config=str(target))
            config = read_config(target)
            assert config.server_url == url and config.account_token is None
            assert not config.bindings and config.socket_path.parent == target.parent
            before = target.read_bytes()
            with pytest.raises(FileExistsError):
                call("create", kind, values={"url": url}, config=str(target))
            assert target.read_bytes() == before


def test_ssh_alias_and_explicit_options_reach_probe_and_saved_profile():
    @asynccontextmanager
    async def probe(self):
        commands.append(self._command())
        yield

    commands = []
    with TemporaryDirectory() as directory, patch.object(SSHProvider, "open", probe):
        target = Path(directory) / "client.json"
        key = Path(directory) / "key with spaces"
        key.touch()
        fields = {
            "host": "office",
            "user": "alex",
            "remote_port": "8765",
            "ssh_port": "2222",
            "identity_file": str(key),
        }
        call("create", "ssh", values=fields, config=str(target))
        saved = read_config(target)
        assert saved.managed_ssh == SSHSettings("alex@office", 8765, 2222, str(key))
        args = commands[0]
        assert args[args.index("--identity-file") + 1] == str(key)
        assert args[args.index("--ssh-port") + 1] == "2222"
        assert args[args.index("--host") + 1] == "alex@office"
        with pytest.raises(ValueError):
            call("test", "ssh", values={**fields, "host": "-oProxyCommand=something"})
        assert len(commands) == 1


@pytest.mark.parametrize(
    "provider,fields",
    [
        (
            "slack",
            {
                "workspace": "TTest",
                "room": "CTest",
                "agent": "tester",
                "credential": "xoxb-fixture",
            },
        ),
        (
            "feishu",
            {
                "workspace": "cli_test",
                "room": "oc_test",
                "agent": "tester",
                "credential": "fixture",
            },
        ),
    ],
)
def test_chat_probe_checks_history_without_sending(provider, fields):
    async def request(self, method, url, **kwargs):
        seen.append(url)
        if url.endswith("auth.test"):
            return httpx.Response(
                200,
                json={"ok": True, "team_id": "TTest", "bot_id": "B"},
                request=httpx.Request(method, url),
            )
        if url.endswith("internal"):
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "test", "expire": 300},
                request=httpx.Request(method, url),
            )
        assert method == "GET"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": [],
                "code": 0,
                "data": {"items": [], "has_more": False},
            },
            request=httpx.Request(method, url),
        )

    seen = []
    with patch.object(httpx.AsyncClient, "request", request):
        assert call("test", provider, values=fields) == {"state": "ready"}
        assert len(seen) == 2


@pytest.mark.parametrize("legacy", [False, True])
def test_invalid_probe_response_fails_closed(legacy):
    responses = (
        [httpx.Response(404), httpx.Response(401, json=["unexpected"])]
        if legacy
        else [httpx.Response(200, text="<html>Login</html>")]
    )
    with (
        patch.object(httpx.AsyncClient, "get", side_effect=responses),
        pytest.raises(ProviderError, match="server_unavailable"),
    ):
        call("test", "https", values={"url": "https://test.example"})
