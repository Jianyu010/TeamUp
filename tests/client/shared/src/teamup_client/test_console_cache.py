import asyncio
import json
import secrets

import pytest
from teamup_client._config import locked_config
from teamup_client._console import ConsoleSession
from teamup_client._console_cache import open_console_cache
from teamup_client._login import sign_in_profile
from teamup_client.ipc import ClientError

OFFLINE_SECONDS = 72 * 60 * 60


def test_offline_grant_is_profile_bound_and_survives_restart(tmp_path):
    now = [1000]
    socket = tmp_path / "client.sock"
    with open_console_cache(socket, clock=lambda: now[0]) as cache:
        grant = cache.issue("server-a", "alice")
        cache.save("/api/workspace", "", {"rooms": [], "sessions": []})
        cache.save("/api/room", "room=one", {"state": "ready", "messages": ["saved"]})
        cache.save("/api/tasks", "room=one", {"state": "ready", "tasks": ["saved task"]})
        assert cache.view(grant, "server-b", "/api/workspace", "") is None
        assert cache.view(grant, "server-a", "/api/admin/session", "") is None
        assert cache.view(grant, "server-a", "/api/tasks", "room=two") is None

    with open_console_cache(socket, clock=lambda: now[0]) as cache:
        assert cache.view(grant, "server-a", "/api/room", "room=one")["messages"] == ["saved"]
        assert cache.view(grant, "server-a", "/api/tasks", "room=one")["tasks"] == ["saved task"]
        now[0] = 999
        assert cache.admission(grant, "server-a") is None
        now[0] = 1000 + OFFLINE_SECONDS
        assert cache.admission(grant, "server-a") is None
        renewed = cache.issue("server-a", "alice", grant)
        assert cache.view(renewed, "server-a", "/api/workspace", "") is None
        cache.save("/api/workspace", "", {"rooms": ["alice"]})
        assert cache.forget(renewed)
        assert cache.admission(renewed, "server-a") is None


def test_account_change_and_cutover_remove_previous_pages(tmp_path):
    with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
        grant = cache.issue("server-a", "alice")
        cache.save("/api/workspace", "", {"rooms": ["saved"]})
        cache.save("/api/tasks", "room=one", {"state": "ready", "tasks": ["saved"]})
        assert cache.issue("server-a", "alice", grant) == grant
        assert cache.view(grant, "server-a", "/api/workspace", "")["rooms"] == ["saved"]
        cache.cutover()
        assert cache.view(grant, "server-a", "/api/tasks", "room=one") is None
        cache.save("/api/workspace", "", {"rooms": ["new"]})
        new_grant = cache.issue("server-a", "bob", grant)
        assert new_grant != grant
        assert cache.admission(grant, "server-a") is None
        assert cache.view(new_grant, "server-a", "/api/workspace", "") is None


def test_desktop_serves_saved_views_then_revalidates(tmp_path):
    import httpx
    from teamup_client._console import serve_console

    class Reader:
        revoked = False

        async def verify_console_account(self, *, include_session_status=False):
            if self.revoked:
                raise ClientError("session_revoked", "Revoked")
            return "alice"

        async def workspace(self, **options):
            return {"rooms": [], "sessions": [], "fresh": True}

    async def scenario():
        reader = Reader()
        scope = "a" * 64

        async def sign_in(username, password, remember_scope):
            return reader, scope, "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock") as cache:
            grant = cache.issue(scope, "alice")
            cache.save("/api/workspace", "", {"rooms": [], "sessions": [], "fresh": False})
            async with serve_console(
                None, sign_in=sign_in, desktop=True, remember_scope=scope, offline_cache=cache
            ) as endpoints:
                url, socket = endpoints.splitlines()
                base, secret = url.split("/#")
                headers = {"Authorization": "Bearer " + secret, "Origin": base}
                async with (
                    httpx.AsyncClient(base_url=base, trust_env=False, headers=headers) as browser,
                    httpx.AsyncClient(
                        base_url=base, transport=httpx.AsyncHTTPTransport(uds=socket), headers=headers,
                    ) as desktop,
                ):
                    local = {"X-TeamUp-Offline-Grant": grant}
                    workspace = "/api/workspace"
                    assert (await browser.get(workspace, headers=local)).status_code == 409
                    saved = (await desktop.get(workspace, headers=local)).json()
                    assert saved["connection"] == "connecting" and not saved["fresh"]
                    assert (
                        await desktop.post("/api/wake-settings", headers=local, json={"enabled": True})
                    ).status_code == 409
                    signed_in = await desktop.post("/api/login", headers=local, json={
                        "username": "alice", "password": "fixture",
                        "remember_offline": True, "remember_scope": scope,
                    })
                    assert signed_in.json()["offline_grant"] == grant
                    assert (await desktop.get(workspace, headers=local)).json()["connection"] == "updating"
                    live = (await desktop.get(workspace, headers=local)).json()
                    assert live["connection"] == "live" and live["fresh"]
                    reader.revoked = True
                    assert (await desktop.get(workspace, headers=local)).status_code == 409
                    assert cache.admission(grant, scope) is None

    asyncio.run(scenario())


def test_renewal_keeps_previous_deadline_until_workspace_cutover(tmp_path):
    now = [1000]
    with open_console_cache(tmp_path / "client.sock", clock=lambda: now[0]) as cache:
        grant = cache.issue("scope", "alice", profile_credential="original")
        cache.save("/api/tasks", "room=one", {"state": "ready", "tasks": ["old"]})
        now[0] = 1000 + OFFLINE_SECONDS - 1
        assert cache.issue("scope", "alice", grant, profile_credential="renewed") == grant
        now[0] = 1000 + OFFLINE_SECONDS
        assert cache.view(grant, "scope", "/api/tasks", "room=one") is None
        cache.commit_workspace({"rooms": [], "sessions": []}, reset=True, owner="alice", scope="scope")
        assert cache.admission(grant, "scope") == ("alice", now[0] + OFFLINE_SECONDS)
        assert cache.view(grant, "scope", "/api/tasks", "room=one") is None
        cache.bind_profile("unrelated-cli-token")
        assert cache.admission(grant, "scope") is None


def test_workspace_cutover_rejects_delayed_task_page(tmp_path):
    class Reader:
        joined = True

        async def verify_console_account(self, *, include_session_status=False):
            return "alice"

        async def workspace(self, **options):
            room = {"id": "one", "memberships": [{"session": "member", "membership_id": "join"}]}
            return {"rooms": [room] if self.joined else [], "sessions": []}

    async def scenario():
        reader = Reader()
        reached = asyncio.Event()
        release = asyncio.Event()

        async def delayed():
            reached.set()
            await release.wait()
            return {"state": "ready", "tasks": ["prior membership"]}

        async def sign_in(*args):
            return reader, "scope", "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock") as cache:
            console = ConsoleSession(None, sign_in, "scope", cache)
            grant = (await console.login("alice", "fixture", private=True,
                                         remember_offline=True))["offline_grant"]
            assert (await console.desktop_workspace(grant))["connection"] == "updating"
            assert (await console.desktop_workspace(grant))["connection"] == "live"
            read = asyncio.create_task(console.desktop_read(
                reader, "/api/tasks", "room=one", grant, delayed(),
            ))
            await reached.wait()
            reader.joined = False
            assert (await console.desktop_workspace(grant))["rooms"] == []
            release.set()
            assert await read == {"state": "unavailable"}
            assert cache.view(grant, "scope", "/api/tasks", "room=one") is None

    asyncio.run(scenario())


class WorkspaceReader:
    account_error = None
    owner = "alice"

    async def verify_console_account(self, *, include_session_status=False):
        if self.account_error:
            raise ClientError(self.account_error, "Account check failed")
        return self.owner

    async def workspace(self, *, directory_deadline, require_confirmed_bindings=False):
        return {"rooms": [{"id": "one", "memberships": []}], "sessions": []}


async def open_workspace(cache, reader):
    async def sign_in(username, password, remember_scope):
        return reader, "scope", "fixture-account-credential", "alice"

    console = ConsoleSession(None, sign_in, "scope", cache)
    result = await console.login("alice", "fixture", private=True, remember_offline=True)
    grant = result["offline_grant"]
    assert (await console.desktop_workspace(grant))["connection"] == "updating"
    assert (await console.desktop_workspace(grant))["connection"] == "live"
    return console, grant


def test_outage_keeps_saved_workspace_for_three_days_from_last_live_refresh(tmp_path):
    async def scenario():
        now = [1000]
        reader = WorkspaceReader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: now[0]) as cache:
            console, grant = await open_workspace(cache, reader)
            now[0] += 2 * 60 * 60
            assert (await console.desktop_workspace(grant))["connection"] == "live"
            deadline = now[0] + OFFLINE_SECONDS
            now[0] = deadline - 1
            reader.account_error = "unavailable"
            cached = await console.desktop_workspace(grant)
            assert cached["connection"] == "connecting"
            assert cached["rooms"][0]["id"] == "one"
            assert cached["offline_expires_at"] == deadline
            now[0] = deadline
            reader.account_error = None
            ended = {"state": "sign_in_required", "reason": "offline_expired"}
            assert await console.desktop_workspace(grant) == ended
            assert cache.admission(grant, "scope") is None
            assert await console.login(
                "alice", "fixture", private=True, remember_scope="scope", remember_offline=True,
                grant=grant,
            ) == ended
            assert await console.desktop_workspace(grant) == ended
            assert (await console.login("alice", "fixture", private=True))["state"] == "ready"

    asyncio.run(scenario())


@pytest.mark.parametrize("error", ["session_expired", "unauthorized"])
def test_credential_renewal_keeps_cache_until_explicit_revocation(tmp_path, error):
    async def scenario():
        reader = WorkspaceReader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            reader.account_error = error
            reconnecting = await console.desktop_workspace(grant)
            assert reconnecting["connection"] == "connecting"
            assert reconnecting["reauthenticate"] is True
            assert reconnecting["rooms"][0]["id"] == "one"
            assert console.status()["state"] == "sign_in_required"
            reader.account_error = "session_revoked"
            assert await console.desktop_workspace(grant) == {
                "state": "sign_in_required", "reason": "session_revoked",
            }
            assert cache.admission(grant, "scope") is None

    asyncio.run(scenario())


def test_cold_workspace_checks_revocation_with_the_previous_account_credential(tmp_path):
    async def scenario():
        checked = asyncio.Event()

        async def verify_saved_account():
            checked.set()
            raise ClientError("session_revoked", "Revoked")

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            grant = cache.issue("scope", "alice")
            console = ConsoleSession(None, None, "scope", cache, verify_saved_account=verify_saved_account)
            try:
                await console.desktop_workspace(grant)
                await asyncio.wait_for(checked.wait(), 1)
                assert await console.desktop_workspace(grant) == {
                    "state": "sign_in_required", "reason": "session_revoked",
                }
                assert cache.admission(grant, "scope") is None
            finally:
                await console.close()

    asyncio.run(scenario())


def test_missing_capability_route_keeps_the_previous_workspace(tmp_path):
    async def scenario():
        reader = WorkspaceReader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            reader.owner = None
            snapshot = await console.desktop_workspace(grant)
            assert snapshot.get("connection") == "connecting"
            assert snapshot["rooms"][0]["id"] == "one"
            assert console.status()["state"] == "ready"

    asyncio.run(scenario())


def test_expired_grant_blocks_automatic_sign_in_across_restart(tmp_path):
    async def scenario():
        now = [1000]
        socket = tmp_path / "client.sock"
        reader = WorkspaceReader()
        attempts = 0

        async def sign_in(username, password, remember_scope):
            nonlocal attempts
            attempts += 1
            return reader, "scope", "fixture-account-credential", "alice"

        with open_console_cache(socket, clock=lambda: now[0]) as cache:
            grant = cache.issue("scope", "alice")
        now[0] += OFFLINE_SECONDS
        ended = {"state": "sign_in_required", "reason": "offline_expired"}
        with open_console_cache(socket, clock=lambda: now[0]) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache)
            assert await console.login(
                "alice", "fixture", private=True, remember_scope="scope", remember_offline=True, grant=grant,
            ) == ended
            assert attempts == 0
        with open_console_cache(socket, clock=lambda: now[0]) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache)
            assert await console.desktop_workspace(None) == ended
            assert await console.login("alice", "fixture", private=True, remember_scope="scope") == ended
            assert attempts == 0
            assert (await console.login("alice", "fixture", private=True))["state"] == "ready"
        with open_console_cache(socket, clock=lambda: now[0]) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache)
            assert await console.desktop_workspace(None) == {"state": "sign_in_required"}

    asyncio.run(scenario())


def test_failed_live_read_preserves_the_cached_page(tmp_path):
    async def scenario():
        reader = WorkspaceReader()
        saved = {"state": "ready", "tasks": ["saved"]}

        async def page(result):
            return result

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            assert await console.desktop_read(reader, "/api/tasks", "room=one", grant, page(saved)) == saved
            assert await console.desktop_read(
                reader, "/api/tasks", "room=one", grant, page({"state": "unavailable"}),
            ) == saved
            reader.account_error = "unavailable"
            assert (await console.desktop_workspace(grant))["connection"] == "connecting"
            assert await console.desktop_read(reader, "/api/tasks", "room=one", grant, None) == saved

    asyncio.run(scenario())


def test_cold_saved_sign_in_checks_for_revocation_before_replacing_the_session(tmp_path):
    async def scenario():
        async def verify_saved_account():
            raise ClientError("session_revoked", "Revoked")

        async def sign_in(*args):
            pytest.fail("A saved password must not replace an explicitly revoked session")

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            grant = cache.issue("scope", "alice")
            console = ConsoleSession(None, sign_in, "scope", cache, verify_saved_account=verify_saved_account)
            try:
                result = await console.login(
                    "alice", "fixture", private=True, remember_scope="scope", remember_offline=True, grant=grant,
                )
                assert result == {"state": "sign_in_required", "reason": "session_revoked"}
            finally:
                await console.close()

    asyncio.run(scenario())


def test_workspace_does_not_deliver_live_snapshot_after_concurrent_revocation(tmp_path):
    async def scenario():
        writer = None
        queued = asyncio.Event()
        release = asyncio.Event()

        class Reader(WorkspaceReader):
            async def verify_console_account(self, *, include_session_status=False):
                if asyncio.current_task() is writer:
                    queued.set()
                    await release.wait()
                    raise ClientError("session_revoked", "Revoked")
                return "alice"

            async def workspace(self, *, directory_deadline, require_confirmed_bindings=False):
                if writer is not None:
                    release.set()
                return await super().workspace(directory_deadline=directory_deadline)

        async def operation():
            pytest.fail("A write after revocation must be blocked")

        reader = Reader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            writer = asyncio.create_task(console.desktop_write(reader, operation()))
            try:
                await queued.wait()
                snapshot = await console.desktop_workspace(grant)
                assert await writer == {"state": "offline"}
                assert snapshot == {"state": "sign_in_required", "reason": "session_revoked"}
            finally:
                await console.close()

    asyncio.run(scenario())


def test_revocation_cancels_a_pending_console_action(tmp_path):
    async def scenario():
        reader = WorkspaceReader()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def operation():
            entered.set()
            await release.wait()
            return {"state": "ready"}

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            pending = asyncio.create_task(console.desktop_write(reader, operation()))
            await entered.wait()
            reader.account_error = "session_revoked"
            assert (await console.desktop_workspace(grant))["reason"] == "session_revoked"
            release.set()
            assert await pending == {"state": "unavailable"}

    asyncio.run(scenario())


def test_failed_activation_preserves_previous_profile_credential(tmp_path):
    path = tmp_path / "client.json"
    previous, fresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    path.write_text(json.dumps({
        "server_url": "http://127.0.0.1:1", "socket_path": str(tmp_path / "client.sock"),
        "account_token": previous, "bindings": [],
    }))
    path.chmod(0o600)

    async def authenticate(username, password):
        return fresh

    async def fail_to_start(config):
        assert config.account_token == fresh
        raise OSError("Replacement did not start")

    with locked_config(path) as profile, pytest.raises(OSError, match="Replacement did not start"):
        asyncio.run(sign_in_profile(path, profile, authenticate, "alice", "fixture", prepare=fail_to_start))
    assert json.loads(path.read_text())["account_token"] == previous


def test_reconnect_waits_for_previously_known_bindings_before_replacing_cache(tmp_path):
    async def scenario():
        class Reader(WorkspaceReader):
            pending = False

            async def workspace(self, *, directory_deadline, require_confirmed_bindings=False):
                if self.pending:
                    if require_confirmed_bindings:
                        raise ClientError("unavailable", "Bindings are still reconnecting")
                    return {"rooms": [], "sessions": []}
                return await super().workspace(directory_deadline=directory_deadline)

        reader = Reader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            reader.pending = True
            snapshot = await console.desktop_workspace(grant)
            assert snapshot["connection"] == "connecting"
            assert snapshot["rooms"][0]["id"] == "one"
            reader.pending = False
            assert (await console.desktop_workspace(grant))["connection"] == "updating"
            assert (await console.desktop_workspace(grant))["connection"] == "live"

    asyncio.run(scenario())
