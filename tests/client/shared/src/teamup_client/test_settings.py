import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from unittest.mock import patch

import httpx
import pytest
from teamup_client import settings
from teamup_client._config import ConfigError, read_config
from teamup_client._connection import SSHProvider, SSHSettings
from teamup_client.communication import ProviderError

from tests._env import short_socket_dir


def call(op, provider=None, **kwargs):
    return asyncio.run(
        settings.handle(
            {"op": op, "provider": provider, **kwargs}, Path("/trusted/ssh.py")
        )
    )


def test_native_forms_and_no_secret_defaults():
    forms = call("describe")["providers"]
    assert {form["id"] for form in forms} == {"ssh", "http", "https"}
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
    with short_socket_dir() as directory:
        target = directory / "client.json"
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
    with short_socket_dir() as directory, patch.object(SSHProvider, "open", probe):
        target = directory / "client.json"
        key = directory / "key with spaces"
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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows probe directory")
def test_windows_probe_stays_in_the_user_temporary_directory():
    probes = []

    @asynccontextmanager
    async def probe(self):
        probes.append(self._socket.parent)
        yield

    real_is_dir = Path.is_dir

    def is_dir(self):
        # Many Windows machines have a drive-root \tmp that other local
        # users can read and write; the probe must ignore it.
        return True if self == Path("/tmp") else real_is_dir(self)

    with (
        TemporaryDirectory() as directory,
        patch.object(SSHProvider, "open", probe),
        patch.object(Path, "is_dir", is_dir),
    ):
        target = Path(directory) / "client.json"
        call(
            "create",
            "ssh",
            values={"host": "office", "remote_port": "8765"},
            config=str(target),
        )
    assert len(probes) == 1
    assert probes[0].parent == Path(gettempdir())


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
