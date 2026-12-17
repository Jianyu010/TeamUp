import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from teamup_client._config import ConfigError, create_managed_profile, read_config
from teamup_client._connection import Connection, TransportError
from teamup_client._local import LocalError, private_forward_socket


class Transport:
    def __init__(self):
        self.starts = asyncio.Queue()
        self.stops = 0
        self.failure = None

    async def verify_stopped(self):
        pass

    @asynccontextmanager
    async def open(self):
        lease = asyncio.get_running_loop().create_future()
        await self.starts.put(lease)
        if self.failure:
            raise TransportError(self.failure)
        try:
            yield lease
        finally:
            self.stops += 1


async def next_lease(transport):
    return await asyncio.wait_for(transport.starts.get(), timeout=2)


def test_disconnect_waits_for_owned_forward_and_survives_restart(tmp_path):
    async def exercise():
        intent = tmp_path / "intent.json"
        transport = Transport()
        async with Connection(intent, transport, retry_delay=0.01) as connection:
            await next_lease(transport)
            assert connection.status() == {"intent": "connected", "state": "ready"}
            disconnected = {"intent": "disconnected", "state": "disconnected"}
            assert await connection.set_intent("disconnected") == disconnected
            assert await connection.set_intent("disconnected") == disconnected
            assert not connection.available()
            assert transport.stops == 1
        async with Connection(intent, transport, retry_delay=0.01) as connection:
            assert connection.status() == disconnected
            await asyncio.sleep(0.03)
            assert transport.starts.empty()
            await asyncio.gather(*[connection.set_intent("connected") for _ in range(3)])
            await next_lease(transport)
            assert connection.available()
            assert transport.starts.empty()

    asyncio.run(exercise())


def test_unexpected_transport_exit_retries_only_while_connected(tmp_path):
    async def exercise():
        transport = Transport()
        async with Connection(tmp_path / "intent.json", transport, retry_delay=0.01) as connection:
            lease = await next_lease(transport)
            lease.set_result(1)
            await next_lease(transport)
            assert connection.available()
            await connection.set_intent("disconnected")
            await asyncio.sleep(0.03)
            assert transport.starts.empty()

    asyncio.run(exercise())


def test_setup_failure_is_reported_as_a_fixed_code(tmp_path):
    async def exercise():
        transport = Transport()
        transport.failure = "host_verification_failed"
        async with Connection(tmp_path / "intent.json", transport) as connection:
            await next_lease(transport)
            assert connection.status() == {
                "intent": "connected",
                "state": "connecting",
                "error": "host_verification_failed",
            }

    asyncio.run(exercise())


def test_setup_writes_only_an_absent_private_profile():
    with TemporaryDirectory(prefix="tu-profile-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        profile = Path(directory) / "nested" / "client.json"
        if sys.platform == "win32":
            with pytest.raises(ConfigError):
                create_managed_profile(profile, "alice@work", 8765)
            assert not profile.exists()
            return
        create_managed_profile(profile, "alice@work", 8765)
        data = json.loads(profile.read_text())
        config = read_config(profile)
        assert data["managed_ssh"] == {"host": "alice@work", "remote_port": 8765}
        assert Path(data["server_socket"]) == config.server_socket
        assert config.account_token is None
        assert config.remember_scope is not None
        assert profile.stat().st_mode & 0o777 == 0o600
        with pytest.raises(ConfigError, match="already exists"):
            create_managed_profile(profile, "new-host", 8766)
        assert data == json.loads(profile.read_text())


@pytest.mark.parametrize("host,port", [("-oProxyCommand=unexpected", 8765), ("host", 65536), ("host", True)])
def test_setup_rejects_invalid_destinations(tmp_path, host, port):
    profile = tmp_path / "client.json"
    with pytest.raises(ConfigError):
        create_managed_profile(profile, host, port)
    assert not profile.exists()


def test_failed_transport_stop_cannot_acknowledge_disconnect(tmp_path):
    class FailedStop(Transport):
        @asynccontextmanager
        async def open(self):
            async with super().open() as lease:
                try:
                    yield lease
                finally:
                    raise TransportError("transport_unavailable")

    async def exercise():
        transport = FailedStop()
        connection = Connection(tmp_path / "connection.intent", transport)
        await connection.__aenter__()
        await next_lease(transport)
        try:
            with pytest.raises(TransportError, match="transport_unavailable"):
                await asyncio.wait_for(connection.set_intent("disconnected"), timeout=1)
            assert not connection.available()
        finally:
            with pytest.raises(TransportError, match="transport_unavailable"):
                await connection.__aexit__(None, None, None)

    asyncio.run(exercise())


def test_shutdown_blocks_reconnect_without_changing_saved_intent(private_test_dir, assert_inherited_private_acl):
    async def exercise():
        intent_file = private_test_dir / "connection.intent"
        intent_file.write_bytes(b"connected\n")
        assert_inherited_private_acl(intent_file)
        intent_file.chmod(0o600)
        transport = Transport()
        async with Connection(intent_file, transport, retry_delay=0.01) as connection:
            await next_lease(transport)
            await connection.shutdown()
            await connection.shutdown()
            assert not connection.available()
            assert transport.stops == 1
            with pytest.raises(OSError, match="shutting down"):
                await connection.set_intent("connected")
            assert transport.starts.empty()
            assert intent_file.read_text() == "connected\n"

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows forwarding boundary")
def test_windows_rejects_unix_forwarding(tmp_path):
    with pytest.raises(LocalError, match="not supported on Windows"):
        private_forward_socket(tmp_path / "server.sock")
