"""Loading trusted certificates is slow, so work that needs none must not do it (#640)."""

import asyncio
import importlib.util
import json
import os
import ssl

import pytest
from teamup_client._config import ConfigError, read_config, read_locked_profile
from teamup_client.main import _dsh_connect_hook, _dsh_state_reader
from teamup_harnesses import dsh, zcode

from tests._private import private_data_dir


@pytest.fixture
def loads(monkeypatch):
    """Every time trusted certificates are loaded."""
    calls = []
    original = ssl.create_default_context

    def recording(*args, **options):
        calls.append(options)
        return original(*args, **options)

    monkeypatch.setattr(ssl, "create_default_context", recording)
    return calls


@pytest.fixture
def profile(tmp_path):
    root = private_data_dir(tmp_path)
    path = root / "config.json"
    path.write_text(
        json.dumps(
            {
                "server_url": "http://127.0.0.1:1",
                "socket_path": str(root / "teamup.sock"),
                "bindings": [],
                "dsh_state": str(root / "bridge.json"),
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def bridge(tmp_path):
    path = tmp_path / "wake.state.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "lifecycleStatus": "running",
                "pid": os.getpid(),
                "port": 1,  # nothing listens here
                "url": "http://127.0.0.1:1/wake",
                "token": "s" * 43,
                "capabilities": [dsh.TRACKED_QUEUE],
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def test_reading_the_dsh_path_loads_no_certificates(profile, loads):
    expected = str(profile.parent / "bridge.json")
    assert _dsh_state_reader(profile)() == expected
    assert _dsh_connect_hook(profile, profile.parent / "teamup.sock")() == (True, expected)
    assert loads == []


def test_a_profile_read_without_trust_can_verify_no_server(profile, loads):
    locked, _, _ = read_locked_profile(
        profile, profile.parent / "teamup.sock", load_trust=False
    )
    for config in (read_config(profile, load_trust=False), locked):
        assert config.tls.get_ca_certs() == []
        assert config.tls.verify_mode is ssl.CERT_REQUIRED
        assert config.tls.check_hostname
    assert loads == []


def test_a_profile_for_connecting_still_loads_its_trust(profile, loads):
    read_config(profile)
    assert loads == [{"cafile": None}]
    data = json.loads(profile.read_text(encoding="utf-8"))
    profile.write_text(json.dumps(data | {"ca_file": "missing.pem"}), encoding="utf-8")
    with pytest.raises(ConfigError, match="TLS trust"):
        read_config(profile)


def test_loopback_wakes_load_no_certificates(tmp_path, loads):
    state = bridge(tmp_path)

    async def run():
        assert await dsh.submit_dsh(state, "session-a", None, "hi") is False
        observed = await dsh.DshQueueDriver(state)._queue_request(
            "session-a", "marker", "submit", text="hi"
        )
        assert observed.status == "busy"
        assert await zcode.submit_zcode(state, "sess_a", None, "hi") is False

    asyncio.run(run())
    assert loads == []


def test_httpcore_finds_sniffio():
    # Without it, httpcore repeats a failed import several times per request.
    assert importlib.util.find_spec("sniffio") is not None
