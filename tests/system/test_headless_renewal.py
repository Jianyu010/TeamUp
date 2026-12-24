"""Terminal enrollment and an actual headless service with a synthetic clock."""

import asyncio
import json
import os
import secrets
import stat
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import httpx
import pytest
from teamup_client import _headless_renewal, _login
from teamup_client import main as cli
from teamup_client._config import read_config
from teamup_client._local import LocalError
from teamup_client._upstream import Upstream, WorkspaceRenewal
from teamup_client.ipc import ClientError
from teamup_core import Collaboration
from teamup_server.main import create_app

from tests.integration.test_loop import provision_private_root
from tests.scenarios._stack import allow


@pytest.fixture
def profile():
    with TemporaryDirectory(dir="/tmp" if os.name == "posix" else None) as directory:
        root = Path(directory).resolve()
        if os.name != "posix":
            # The product guards its database with an owner-only directory.
            root = provision_private_root(root / "private")
        path = root / "client.json"
        path.write_text(json.dumps({
            "server_url": "https://teamup.test",
            "socket_path": str(root / "client.sock"),
            "bindings": [],
        }))
        path.chmod(0o600)
        yield path


def _shutdown(core, app):
    """Release the fixture database handles Windows keeps open after the test."""
    core.close()

    async def drain():
        async with app.router.lifespan_context(app):
            pass

    asyncio.run(drain())


def test_renewable_cli_headless_restart_and_revocation(profile, monkeypatch, capsys, caplog):
    password = "Renewable test password"
    now = 1_800_000_000
    monkeypatch.setattr("teamup_core.collaboration.time", lambda: now)
    monkeypatch.setattr("teamup_client._upstream.monotonic", lambda: now)
    monkeypatch.setattr(_login.getpass, "getpass", lambda _: password)
    db = profile.parent / "authority.db"
    core = Collaboration(db, {})
    core.create_account("alice", password)
    app = create_app(db)
    try:
        renewals = []

        class Server(httpx.ASGITransport):
            async def handle_async_request(self, request):
                response = await super().handle_async_request(request)
                if request.url.path == "/v1/auth/session/renew":
                    renewals.append(response.status_code)
                return response

        @asynccontextmanager
        async def connect(config, **kwargs):
            async with httpx.AsyncClient(
                base_url=config.server_url, transport=Server(app=app)
            ) as http:
                yield Upstream([http], http)

        monkeypatch.setattr(_login, "connect", connect)
        monkeypatch.setattr(cli, "connect", connect)
        command = ["login", "--config", str(profile), "--username", "alice"]
        result = cli.main([*command, "--renewable"])
        if os.name != "posix":
            assert result == 1 and not renewals
            return
        assert result == 0
        config = read_config(profile)
        token = config.account_token
        secret = _headless_renewal.load_secret(profile, config)
        assert token and secret and secret != token
        assert secret not in profile.read_text()
        assert renewals == [200]

        # An absolute login and a relative serve must find the same sidecar,
        # even when a restart reaches the directory through a symlink.
        assert profile.is_absolute()
        monkeypatch.chdir(profile.parent)
        Path("alias").symlink_to(profile.parent, target_is_directory=True)

        async def exercise():
            nonlocal now
            sleeps = asyncio.Queue()
            tick = asyncio.Event()

            async def wait(seconds):
                sleeps.put_nowait(seconds)
                await tick.wait()
                tick.clear()

            monkeypatch.setattr(_headless_renewal, "sleep", wait)

            @asynccontextmanager
            async def running(relative_path):
                daemon = asyncio.create_task(cli._serve(relative_path))
                try:
                    assert await asyncio.wait_for(sleeps.get(), allow(5)) == 60
                    yield
                finally:
                    daemon.cancel()
                    with suppress(asyncio.CancelledError):
                        await daemon

            async with running(Path(profile.name)):
                now += 7 * 3600
                tick.set()
                assert await asyncio.wait_for(sleeps.get(), allow(5)) == 60
                now += 2 * 3600
                async with connect(config) as upstream:
                    await upstream.request("GET", "/account/members", token, member_auth=False)
            assert renewals == [200, 200, 200]
            now += 5 * 3600
            async with running(Path("alias") / profile.name):
                now += 2 * 3600
                async with connect(config) as upstream:
                    await upstream.request("GET", "/account/members", token, member_auth=False)
                core.change_password(token, password, "Changed test password")
                tick.set()
                async with asyncio.timeout(allow(5)):
                    while renewals[-1] != 401:
                        await asyncio.sleep(0.01)
                assert sleeps.empty()
            assert renewals == [200, 200, 200, 200, 401]

        asyncio.run(exercise())
        assert "Headless renewal stopped" in caplog.text
        monkeypatch.setattr(_login.getpass, "getpass", lambda _: "Changed test password")
        assert cli.main(command) == 0
        assert _headless_renewal.load_secret(profile, read_config(profile)) is None
        assert not list(profile.parent.glob('.teamup-renew-*'))
        printed = capsys.readouterr()
        for sensitive in (password, token, secret):
            assert sensitive not in printed.out + printed.err + caplog.text
    finally:
        _shutdown(core, app)


def test_storage_is_private_and_bound_to_transport_profile_and_account(profile):
    if os.name != "posix":
        with pytest.raises(_login.ConfigError):
            _headless_renewal.require_storage(profile, read_config(profile))
        return
    config = replace(read_config(profile), account_token=secrets.token_urlsafe())
    secret = secrets.token_urlsafe()
    path = _headless_renewal.save_secret(profile, config, secret)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _headless_renewal.load_secret(profile, config) == secret
    assert _headless_renewal.load_secret(profile.with_name("other"), config) is None
    for modified in (
        replace(config, account_token=secrets.token_urlsafe()),
        replace(config, server_url="https://unrelated.test"),
    ):
        assert _headless_renewal.load_secret(profile, modified) is None
    path.chmod(0o644)
    with pytest.raises(LocalError):
        _headless_renewal.load_secret(profile, config)
    path.unlink()
    path.symlink_to(profile)
    with pytest.raises(OSError):
        _headless_renewal.load_secret(profile, config)


@pytest.mark.parametrize("error", ["session_expired", "session_revoked", "unauthorized", "not_found"])
def test_retry_transient_failures_and_stop_on_terminal_error(error, monkeypatch):
    wait = AsyncMock()
    monkeypatch.setattr(_headless_renewal, "sleep", wait)
    renewal = AsyncMock()
    renewal.check.side_effect = [
        *[ClientError("unavailable", "offline") for _ in range(8)],
        None,
        ClientError("rate_limited", "later"),
        ClientError(error, "stop"),
    ]
    asyncio.run(_headless_renewal._run(renewal))
    assert [call.args[0] for call in wait.await_args_list] == [
        5, 10, 20, 40, 80, 160, 300, 300, 60, 5,
    ]


def test_rejects_unverified_transport(profile, monkeypatch):
    path = profile
    path.write_text(path.read_text().replace("https://teamup.test", "http://127.0.0.1"))
    monkeypatch.setattr(_login.getpass, "getpass", lambda _: pytest.fail("prompted"))
    assert cli.main(["login", "--config", str(path), "--username", "alice", "--renewable"]) == 1


@pytest.mark.parametrize(
    "legacy", ["reject_login", "missing_login", "reject_renewal", "missing_renewal"]
)
def test_unsupported_server_does_not_retry_or_publish_credentials(profile, monkeypatch, legacy, capsys):
    before = profile.read_bytes()
    calls = []

    def reject(request):
        calls.append(request.url.path)
        if legacy == "missing_login":
            return httpx.Response(404)
        if legacy == "reject_login":
            return httpx.Response(422, json={"error": {"code": "invalid_request"}})
        if request.url.path == "/v1/auth/login":
            return httpx.Response(200, json={"access_token": secrets.token_urlsafe(32), "expires_at": 12345})
        if legacy == "reject_renewal":
            return httpx.Response(422, json={"error": {"code": "invalid_request"}})
        return httpx.Response(404)

    @asynccontextmanager
    async def connect(config):
        async with httpx.AsyncClient(
            base_url=config.server_url, transport=httpx.MockTransport(reject)
        ) as http:
            yield Upstream([http], http)

    monkeypatch.setattr(_login, "connect", connect)
    monkeypatch.setattr(_login.getpass, "getpass", lambda _: "fixture")
    assert cli.main(["login", "--config", str(profile), "--username", "alice", "--renewable"]) == 1
    expected = ["/v1/auth/login"]
    if legacy.endswith("_renewal"):
        expected.append("/v1/auth/session/renew")
    assert calls == (expected if os.name == "posix" else [])
    if os.name == "posix":
        error = capsys.readouterr().err
        assert "fixture" not in error and "alice" not in error
        assert "Server does not support" not in error
        if legacy.endswith("_login"):
            assert "Server URL" in error and "login input" in error
        else:
            assert "renewal check" in error
    assert profile.read_bytes() == before
    assert not list(profile.parent.glob(".teamup-renew-*"))


def test_failed_publication_preserves_previous_grant(profile, monkeypatch):
    if os.name != "posix":
        return
    previous_token = secrets.token_urlsafe(32)
    previous_secret = secrets.token_urlsafe(32)
    before = json.dumps({**json.loads(profile.read_bytes()), "account_token": previous_token})
    profile.write_text(before)
    config = read_config(profile)
    existing = _headless_renewal.save_secret(profile, config, previous_secret)
    token = secrets.token_urlsafe(32)

    def respond(request):
        if request.url.path == "/v1/auth/login":
            return httpx.Response(200, json={"access_token": token, "expires_at": 12345})
        assert request.url.path == "/v1/auth/session/renew"
        return httpx.Response(200, json={"expires_at": 12345})

    @asynccontextmanager
    async def connect(config):
        async with httpx.AsyncClient(
            base_url=config.server_url, transport=httpx.MockTransport(respond)
        ) as http:
            yield Upstream([http], http)

    def fail(*args):
        raise _login.ConfigError("write denied")

    monkeypatch.setattr(_login, "connect", connect)
    monkeypatch.setattr(_login.getpass, "getpass", lambda _: "fixture")
    monkeypatch.setattr(_login, "save_account_token", fail)
    assert cli.main(["login", "--config", str(profile), "--username", "alice", "--renewable"]) == 1
    assert profile.read_text() == before
    assert _headless_renewal.load_secret(profile, config) == previous_secret
    assert list(profile.parent.glob(".teamup-renew-*")) == [existing]


def test_os_errors_retry_with_capped_backoff_and_reset(monkeypatch):
    wait = AsyncMock()
    monkeypatch.setattr(_headless_renewal, "sleep", wait)
    renewal = AsyncMock()
    renewal.check.side_effect = [
        *[OSError("network") for _ in range(8)],
        None,
        TimeoutError(),
        ClientError("not_found", "old server"),
    ]
    asyncio.run(_headless_renewal._run(renewal))
    assert [call.args[0] for call in wait.await_args_list] == [
        5, 10, 20, 40, 80, 160, 300, 300, 60, 5,
    ]


@pytest.mark.parametrize("error", [RuntimeError, _login.ConfigError])
def test_renewal_stops_without_logging_exception_details(error, caplog):
    renewal = AsyncMock()
    renewal.check.side_effect = error("fixture-sensitive-detail")
    asyncio.run(_headless_renewal._run(renewal))
    renewal.check.assert_awaited_once()
    assert "Headless renewal stopped" in caplog.text
    assert "fixture-sensitive-detail" not in caplog.text
    assert all(not record.exc_info for record in caplog.records)


def test_cancellation_during_retry_exits_cleanly(monkeypatch, caplog):
    async def scenario():
        waiting = asyncio.Event()
        cancelled = asyncio.Event()

        async def blocked(seconds):
            assert seconds == 5
            waiting.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        monkeypatch.setattr(_headless_renewal, "sleep", blocked)
        renewal = AsyncMock()
        renewal.check.side_effect = OSError("network")
        async with _headless_renewal.renewing(renewal):
            await asyncio.wait_for(waiting.wait(), allow(2))
        assert cancelled.is_set()
        renewal.check.assert_awaited_once()

    asyncio.run(scenario())
    assert "Headless renewal stopped" not in caplog.text


def test_directory_is_checked_before_opening_a_matching_secret(profile, monkeypatch):
    if os.name != "posix":
        return
    config = replace(read_config(profile), account_token=secrets.token_urlsafe(32))
    profile.parent.chmod(0o755)
    assert _headless_renewal.load_secret(profile, config) is None
    profile.parent.chmod(0o700)
    _headless_renewal.save_secret(profile, config, secrets.token_urlsafe(32))
    profile.parent.chmod(0o755)
    monkeypatch.setattr(_headless_renewal, "private_file", lambda _: pytest.fail("opened file"))
    with pytest.raises(LocalError):
        _headless_renewal.load_secret(profile, config)


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 401, 403, 404, 405, 422, 451])
def test_permanent_proxy_error_stops_required_renewal(status, monkeypatch, caplog):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(
            status, text="<html>sensitive-body</html>",
            headers={"Location": "https://other.test/sensitive-target"},
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="https://teamup.test", transport=httpx.MockTransport(respond),
            follow_redirects=True,
        ) as http:
            renewal = WorkspaceRenewal(Upstream([http], http), "token", "secret", required=True)
            await _headless_renewal._run(renewal)

    async def unexpected_retry(_):
        pytest.fail("Permanent renewal error retried")

    monkeypatch.setattr(_headless_renewal, "sleep", unexpected_retry)
    asyncio.run(run())
    assert calls == ["/v1/auth/session/renew"]
    assert "Headless renewal stopped" in caplog.text
    assert "sensitive" not in caplog.text


@pytest.mark.parametrize("status", [408, 425, 429, 500, 503, 504])
def test_transient_proxy_error_retries_required_renewal(status, monkeypatch):
    responses = iter([httpx.Response(status, text="proxy"), httpx.Response(404)])
    wait = AsyncMock()
    monkeypatch.setattr(_headless_renewal, "sleep", wait)

    async def run():
        async with httpx.AsyncClient(
            base_url="https://teamup.test", transport=httpx.MockTransport(lambda _: next(responses))
        ) as http:
            renewal = WorkspaceRenewal(Upstream([http], http), "token", "secret", required=True)
            await _headless_renewal._run(renewal)

    asyncio.run(run())
    wait.assert_awaited_once_with(5)


@pytest.mark.parametrize("status", [307, 401, 403, 404, 405])
def test_ordinary_login_and_desktop_keep_legacy_proxy_handling(status):
    async def run():
        async with httpx.AsyncClient(
            base_url="https://teamup.test", transport=httpx.MockTransport(
                lambda _: httpx.Response(status, text="proxy")
            )
        ) as http:
            upstream = Upstream([http], http)
            with pytest.raises(ClientError) as login:
                await upstream.login("alice", "password")
            assert login.value.code == "unavailable"
            desktop = WorkspaceRenewal(upstream, "token", "secret")
            if status == 404:
                await desktop.check()
            else:
                with pytest.raises(ClientError) as renewal:
                    await desktop.check()
                assert renewal.value.code == "unavailable"

    asyncio.run(run())


@pytest.mark.parametrize(("status", "code"), [
    (401, "session_expired"), (401, "session_revoked"),
    (401, "unauthorized"), (422, "invalid_request"), (429, "rate_limited"),
])
def test_required_renewal_preserves_server_errors(status, code):
    async def run():
        async with httpx.AsyncClient(
            base_url="https://teamup.test", transport=httpx.MockTransport(
                lambda _: httpx.Response(status, json={"error": {"code": code, "message": "sensitive"}})
            )
        ) as http:
            with pytest.raises(ClientError) as result:
                await WorkspaceRenewal(Upstream([http], http), "token", "secret", required=True).check()
            assert result.value.code == code
            assert "sensitive" not in result.value.message

    asyncio.run(run())



def test_a_renewal_answer_gates_repeated_checks_for_sixty_seconds(monkeypatch):
    """A successful check throttles the next one for 60 seconds (#675)."""
    clock = [1_800_000_000.0]
    monkeypatch.setattr("teamup_client._upstream.monotonic", lambda: clock[0])
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"expires_at": int(clock[0]) + 8 * 3600})

    async def run():
        async with httpx.AsyncClient(
            base_url="https://teamup.test", transport=httpx.MockTransport(respond)
        ) as http:
            renewal = WorkspaceRenewal(Upstream([http], http), "token", "secret")
            await renewal.check()
            # A second check inside the window asks the Server nothing.
            await renewal.check()
            assert calls == ["/v1/auth/session/renew"]
            clock[0] += 60.1
            await renewal.check()
            assert calls == ["/v1/auth/session/renew"] * 2

    asyncio.run(run())
