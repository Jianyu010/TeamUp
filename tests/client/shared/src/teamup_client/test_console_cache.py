import asyncio
import json
import secrets
import sys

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


def test_large_task_backlog_preserves_saved_chat_and_the_start_of_the_board(tmp_path):
    with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
        grant = cache.issue("server-a", "alice")
        chat = {"state": "ready", "messages": ["saved chat"]}
        first = {"state": "ready", "tasks": ["first page"]}
        cache.save("/api/room", "room=one", chat)
        cache.save("/api/tasks", "room=one&status=open", first)
        for after in range(30, 3001, 30):
            cache.save(
                "/api/tasks", f"after={after}&room=one&status=open", {"tasks": [after]},
            )
        assert cache.view(grant, "server-a", "/api/room", "room=one") == chat
        assert cache.view(grant, "server-a", "/api/tasks", "room=one&status=open") == first
        assert cache.view(
            grant, "server-a", "/api/tasks", "after=30&room=one&status=open",
        ) == {"tasks": [30]}
        assert cache.view(
            grant, "server-a", "/api/tasks", "after=3000&room=one&status=open",
        ) is None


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


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_desktop_serves_saved_views_then_revalidates(tmp_path):
    import httpx
    from teamup_client._console import serve_console

    class Reader(WorkspaceReader):
        revoked = False

        def workspace_revision(self):
            return 0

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
                    assert live["workspace_poll_supported"] is True
                    poll = await desktop.get(workspace, params={"poll": "1"}, headers=local)
                    assert poll.status_code == 200 and poll.json()["connection"] == "live"
                    assert (await browser.get(workspace, params={"poll": "1"})).status_code == 404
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
    class Reader(WorkspaceReader):
        joined = True

        def workspace_revision(self):
            return 0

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
    local_revision = 0

    def workspace_revision(self):
        return self.local_revision

    async def verify_console_account(self, *, include_session_status=False):
        if self.account_error:
            raise ClientError(self.account_error, "Account check failed")
        return self.owner

    async def workspace(self, *, directory_deadline, require_confirmed_bindings=False):
        return {"rooms": [{"id": "one", "memberships": []}], "sessions": []}

    def workspace_with_wake_status(self, workspace):
        return workspace

    def for_offline_use(self, room_id, view):
        return view  # no hidden rooms here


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


def test_what_the_reader_withholds_is_shown_and_not_saved(tmp_path):
    class Reader(WorkspaceReader):
        withheld = False

        def for_offline_use(self, room_id, view):
            if not self.withheld:
                return view
            return {**view, "rooms": []} if room_id is None else None

    async def scenario():
        with open_console_cache(tmp_path / "client.sock") as cache:
            reader = Reader()
            console, grant = await open_workspace(cache, reader)

            async def page():
                return {"state": "ready", "tasks": []}

            def saved(path, query):
                return cache.view(grant, "scope", path, query)

            assert (await console.desktop_read(reader, "/api/tasks", "room=one", grant, page()))["state"] == "ready"
            assert saved("/api/tasks", "room=one") is not None and saved("/api/workspace", "")["rooms"]
            reader.withheld = True
            assert (await console.desktop_read(reader, "/api/tasks", "room=one", grant, page()))["state"] == "ready"
            assert saved("/api/tasks", "room=one") is None
            shown = await console._refresh_desktop_workspace(reader, poll=False)
            assert shown[0]["rooms"]
            assert saved("/api/workspace", "")["rooms"] == []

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
            ) == {**saved, "cached": True}
            reader.account_error = "unavailable"
            assert (await console.desktop_workspace(grant))["connection"] == "connecting"
            assert await console.desktop_read(reader, "/api/tasks", "room=one", grant, None) == {
                **saved, "cached": True,
            }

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


def test_desktop_poll_checks_account_without_rereading_recent_inventory(tmp_path, monkeypatch):
    from teamup_client import _console

    async def scenario():
        now = [1000]
        elapsed = [0.0]
        monkeypatch.setattr(_console, "monotonic", lambda: elapsed[0], raising=False)

        class Reader(WorkspaceReader):
            checks = 0
            inventories = 0

            async def verify_console_account(self, *, include_session_status=False):
                self.checks += 1
                assert include_session_status
                return await super().verify_console_account(include_session_status=True)

            async def workspace(self, **options):
                self.inventories += 1
                snapshot = await super().workspace(**options)
                return {**snapshot, "inventory": self.inventories}

        reader = Reader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: now[0]) as cache:
            console, grant = await open_workspace(cache, reader)
            initial_checks = reader.checks
            for seconds in (5, 10, 29):
                now[0] = 1000 + seconds
                elapsed[0] = float(seconds)
                snapshot = await console.desktop_workspace(grant, poll=True)
                assert snapshot["inventory"] == 1
                assert snapshot["offline_expires_at"] == 1000 + OFFLINE_SECONDS
            assert reader.checks == initial_checks + 3
            assert reader.inventories == 1

            now[0] = 1030
            elapsed[0] = 30
            assert (await console.desktop_workspace(grant, poll=True))["inventory"] == 2
            assert (await console.desktop_workspace(grant))["inventory"] == 3
            reader.local_revision += 1
            assert (await console.desktop_workspace(grant, poll=True))["inventory"] == 4

            reader.account_error = "session_revoked"
            assert await console.desktop_workspace(grant, poll=True) == {
                "state": "sign_in_required", "reason": "session_revoked",
            }
            assert cache.admission(grant, "scope") is None

    asyncio.run(scenario())


def test_room_denial_invalidates_saved_pages_and_scheduled_inventory(tmp_path):
    async def scenario():
        class Reader(WorkspaceReader):
            inventories = 0

            async def workspace(self, **options):
                self.inventories += 1
                return await super().workspace(**options)

        reader = Reader()
        query = "room=one&session=reader"
        chat = {"state": "ready", "messages": ["saved"]}
        denied = {"state": "not_found", "members": []}

        async def page(result):
            return result

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            assert await console.desktop_read(reader, "/api/room", query, grant, page(chat)) == chat
            assert await console.desktop_read(
                reader, "/api/room-members", query, grant, page(denied),
            ) == denied
            assert cache.view(grant, "scope", "/api/room", query) is None
            assert reader.inventories == 1
            assert (await console.desktop_workspace(grant, poll=True))["connection"] == "live"
            assert reader.inventories == 2

    asyncio.run(scenario())


def test_explicit_workspace_refresh_after_coalescing_with_an_account_poll(tmp_path):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        class Reader(WorkspaceReader):
            inventories = 0
            delay = False

            async def verify_console_account(self, *, include_session_status=False):
                if self.delay:
                    self.delay = False
                    started.set()
                    await release.wait()
                return self.owner

            async def workspace(self, **options):
                self.inventories += 1
                return {**await super().workspace(**options), "inventory": self.inventories}

        reader = Reader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_workspace(cache, reader)
            reader.delay = True
            poll = asyncio.create_task(console.desktop_workspace(grant, poll=True))
            await started.wait()
            explicit = asyncio.create_task(console.desktop_workspace(grant))
            await asyncio.sleep(0)
            release.set()
            assert (await poll)["inventory"] == 1
            assert (await explicit)["inventory"] == 2

    asyncio.run(scenario())


def test_workspace_retries_inventory_that_overlapped_a_successful_write(tmp_path):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        class Reader(WorkspaceReader):
            hold = False
            room_name = "before"

            async def workspace(self, **options):
                name = self.room_name
                if self.hold:
                    self.hold = False
                    started.set()
                    await release.wait()
                return {"rooms": [{"id": name, "memberships": []}], "sessions": []}

            async def rename_room(self):
                self.room_name = "after"
                return {"state": "ready"}

        reader = Reader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_workspace(cache, reader)
            reader.hold = True
            initial = asyncio.create_task(console.desktop_workspace(grant))
            await started.wait()
            assert await console.desktop_write(reader, reader.rename_room()) == {"state": "ready"}
            explicit = asyncio.create_task(console.desktop_workspace(grant))
            await asyncio.sleep(0)
            release.set()
            assert (await initial)["rooms"][0]["id"] == "after"
            assert (await explicit)["rooms"][0]["id"] == "after"

    asyncio.run(scenario())


@pytest.mark.parametrize("changed_scope", [False, True])
def test_roster_denial_after_a_transport_failure_is_applied_only_in_its_original_scope(
    tmp_path, changed_scope,
):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        class Reader(WorkspaceReader):
            membership_id = "before"

            async def workspace(self, **options):
                snapshot = await super().workspace(**options)
                snapshot["rooms"][0]["memberships"] = [
                    {"session": "reader", "membership_id": self.membership_id},
                ]
                return snapshot

        reader = Reader()
        query = "room=one&session=reader"
        saved = {"state": "ready", "messages": ["saved"]}
        denied = {"state": "not_found", "members": []}

        async def page(result):
            return result

        async def roster():
            entered.set()
            await release.wait()
            return denied

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            await console.desktop_read(reader, "/api/room", query, grant, page(saved))
            delayed = asyncio.create_task(console.desktop_read(reader, "/api/room-members", query, grant, roster()))
            await entered.wait()
            reader.account_error = "unavailable"
            assert (await console.desktop_workspace(grant))["connection"] == "connecting"
            reader.account_error = None
            if changed_scope:
                reader.membership_id = "after"
                assert (await console.desktop_workspace(grant))["connection"] == "updating"
                assert (await console.desktop_workspace(grant))["connection"] == "live"
                await console.desktop_read(reader, "/api/room", query, grant, page(saved))
            release.set()
            if changed_scope:
                assert await delayed == {"state": "unavailable"}
                assert cache.view(grant, "scope", "/api/room", query) == saved
            else:
                assert await delayed == denied
                assert cache.view(grant, "scope", "/api/room", query) is None

    asyncio.run(scenario())


def test_older_console_can_replace_a_page_without_inheriting_its_cutover_scope(tmp_path):
    import sqlite3
    from contextlib import closing

    from teamup_client._console_cache import ChatScope

    socket = tmp_path / "client.sock"
    query = "room=one&session=reader"
    chat = ChatScope("one", "reader", "member", "joined", 1, 1, "retained")
    scopes = {("one", "reader"): chat}
    page = {"state": "ready", "messages": ["old"]}
    with open_console_cache(socket, clock=lambda: 1000) as cache:
        grant = cache.issue("server", "owner")
        cache.save("/api/room", query, page, chat_scope=(chat, "generation"))
        assert cache.saved_chat_scopes(scopes, owner="owner", scope="server")

    with closing(sqlite3.connect(socket.with_name("client.sock.console.sqlite3"))) as legacy, legacy:
        legacy.execute("INSERT OR REPLACE INTO views VALUES (?, ?, ?, ?)",
                       ("/api/room", query, json.dumps(page), 1001))

    with open_console_cache(socket, clock=lambda: 1002) as cache:
        assert cache.view(grant, "server", "/api/room", query) == page
        assert not cache.saved_chat_scopes(scopes, owner="owner", scope="server")


def test_workspace_commit_during_clock_rollback_clears_only_matching_saved_views(tmp_path):
    now = [1000]
    with open_console_cache(tmp_path / "client.sock", clock=lambda: now[0]) as cache:
        grant = cache.issue("server", "owner")
        query = "room=one&session=reader"
        page = {"state": "ready", "messages": ["old"]}
        cache.save("/api/room", query, page)
        workspace = {"rooms": [], "sessions": []}
        for owner, scope in (("other", "server"), ("owner", "other")):
            now[0] = 999
            cache.commit_workspace(workspace, reset=True, owner=owner, scope=scope, recovering=True)
            now[0] = 1000
            assert cache.view(grant, "server", "/api/room", query) == page

        now[0] = 999
        cache.commit_workspace(workspace, reset=True, owner="owner", scope="server", recovering=True)
        now[0] = 1000
        assert cache.view(grant, "server", "/api/room", query) is None
        assert cache.admission(grant, "server") == ("owner", 1000 + OFFLINE_SECONDS)


def test_clock_rollback_allows_live_workspace_after_forgetting_offline_access(tmp_path):
    async def scenario():
        now = [1000]
        reader = WorkspaceReader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: now[0]) as cache:
            console, grant = await open_workspace(cache, reader)
            try:
                assert await console.forget_offline(grant) == {"state": "ready"}
                now[0] = 999
                workspace = await console.desktop_workspace(None)
                assert workspace["connection"] == "live" and workspace["rooms"][0]["id"] == "one"
                assert "offline_expires_at" not in workspace
                assert cache.admission(grant, "scope") is None
            finally:
                await console.close()

    asyncio.run(scenario())


def test_new_reader_fences_cached_views_after_a_denial_before_first_inventory(tmp_path):
    async def scenario():
        class Reader(WorkspaceReader):
            def workspace_has_denied_binding(self, workspace):
                return any(s["id"] == "lost" for s in workspace["sessions"])

        async def sign_in(*args):
            return Reader(), "scope", "renewed-credential", "alice"

        with open_console_cache(tmp_path / "client.sock") as cache:
            grant = cache.issue("scope", "alice")
            cache.save("/api/workspace", "", {"sessions": [{"id": "lost", "state": "ready"}], "rooms": []})
            cache.save("/api/room", "session=lost&room=one", {"state": "ready", "messages": ["old"]})
            console = ConsoleSession(None, sign_in, "scope", cache)
            try:
                await console.login("alice", "fixture", private=True, remember_offline=True, grant=grant)
                result = await console.desktop_read(console.reader, "/api/room", "session=lost&room=one", grant, None)
                assert result == {"state": "unavailable"}
                assert cache.view(grant, "scope", "/api/workspace", "") is None
            finally:
                await console.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("error", ["session_expired", "unauthorized", "forbidden"])
def test_authority_becomes_reauth_required_on_auth_errors_while_connecting(tmp_path, error):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()

        async def sign_in(*args):
            return reader, "scope", "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock", clock=lambda: int(now[0])) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache, clock=lambda: now[0])
            try:
                await console.login("alice", "fixture", private=True, remember_offline=False)
                assert (await console.desktop_workspace(None))["connection"] == "updating"
                live = await console.desktop_workspace(None)
                assert live["connection"] == "live" and live["authority"] == "authorized"
                reader.account_error = "unavailable"
                connecting = await console.desktop_workspace(None)
                assert connecting["connection"] == "connecting"
                assert connecting["authority"] == "authorized"
                assert connecting["rooms"][0]["id"] == "one"
                reader.account_error = error
                denied = await console.desktop_workspace(None)
                assert denied["connection"] == "connecting"
                assert denied["authority"] == "reauth_required"
                assert denied["reauthenticate"] is True
                assert denied["rooms"] == []
            finally:
                await console.close()

    asyncio.run(scenario())


def test_account_switch_while_connecting_denies_authority_and_clears_views(tmp_path):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()

        async def sign_in(*args):
            return reader, "scope", "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock", clock=lambda: int(now[0])) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache, clock=lambda: now[0])
            try:
                await console.login("alice", "fixture", private=True, remember_offline=False)
                await console.desktop_workspace(None)
                live = await console.desktop_workspace(None)
                assert live["authority"] == "authorized"
                reader.account_error = "unavailable"
                assert (await console.desktop_workspace(None))["authority"] == "authorized"
                reader.account_error = None
                reader.owner = "bob"
                switched = await console.desktop_workspace(None)
                assert switched == {"state": "sign_in_required"}
            finally:
                await console.close()

    asyncio.run(scenario())


def test_no_grant_authority_expires_after_fifteen_minutes_without_verification(tmp_path):
    from teamup_client._console import NO_GRANT_MAX_VIEW_AGE_SECONDS

    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()

        async def sign_in(*args):
            return reader, "scope", "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock", clock=lambda: int(now[0])) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache, clock=lambda: now[0])
            try:
                await console.login("alice", "fixture", private=True, remember_offline=False)
                await console.desktop_workspace(None)
                live = await console.desktop_workspace(None)
                assert live["connection"] == "live" and live["authority"] == "authorized"
                assert "offline_expires_at" not in live
                reader.account_error = "unavailable"
                now[0] += NO_GRANT_MAX_VIEW_AGE_SECONDS - 1
                still_ok = await console.desktop_workspace(None)
                assert still_ok["connection"] == "connecting"
                assert still_ok["authority"] == "authorized"
                assert still_ok["rooms"][0]["id"] == "one"
                now[0] += 1
                expired = await console.desktop_workspace(None)
                assert expired["connection"] == "connecting"
                assert expired["authority"] == "reauth_required"
                assert expired["rooms"] == []
            finally:
                await console.close()

    asyncio.run(scenario())


def test_no_grant_live_connecting_updating_live_preserves_authorized_workspace(tmp_path):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()

        async def sign_in(*args):
            return reader, "scope", "fixture-account-credential", "alice"

        with open_console_cache(tmp_path / "client.sock", clock=lambda: int(now[0])) as cache:
            console = ConsoleSession(None, sign_in, "scope", cache, clock=lambda: now[0])
            try:
                await console.login("alice", "fixture", private=True, remember_offline=False)
                await console.desktop_workspace(None)
                live = await console.desktop_workspace(None)
                assert live["connection"] == "live" and live["authority"] == "authorized"
                assert live["rooms"][0]["id"] == "one"
                reader.account_error = "unavailable"
                connecting = await console.desktop_workspace(None)
                assert connecting["connection"] == "connecting"
                assert connecting["authority"] == "authorized"
                assert connecting["rooms"][0]["id"] == "one"
                reader.account_error = None
                updating = await console.desktop_workspace(None)
                assert updating["connection"] == "updating"
                assert updating["authority"] == "authorized"
                assert updating["rooms"][0]["id"] == "one"
                recovered = await console.desktop_workspace(None)
                assert recovered["connection"] == "live"
                assert recovered["authority"] == "authorized"
                assert recovered["rooms"][0]["id"] == "one"
            finally:
                await console.close()

    asyncio.run(scenario())


def test_stale_console_cache_cannot_downgrade_live_board_during_updating_but_new_epoch_can(tmp_path):
    async def scenario():
        class BoardReader(WorkspaceReader):
            board_version = 5

            async def workspace(self, **options):
                return {
                    "rooms": [{
                        "id": "one",
                        "memberships": [{
                            "session": "s1",
                            "membership_id": "m1",
                            "current": self.board_version,
                            "acknowledged": self.board_version,
                        }],
                    }],
                    "sessions": [{"id": "s1", "state": "ready", "member_id": "mem-1"}],
                }

        reader = BoardReader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            try:
                # Overwrite ConsoleCache with an older board version to simulate a stale cache row.
                cache.save("/api/workspace", "", {
                    "rooms": [{
                        "id": "one",
                        "memberships": [{
                            "session": "s1", "membership_id": "m1", "current": 2, "acknowledged": 2,
                        }],
                    }],
                    "sessions": [{"id": "s1", "state": "ready", "member_id": "mem-1"}],
                })
                reader.account_error = "unavailable"
                connecting = await console.desktop_workspace(grant)
                assert connecting["connection"] == "connecting"
                assert connecting["authority"] == "authorized"
                assert connecting["rooms"][0]["memberships"][0]["current"] == 5
                reader.account_error = None
                updating = await console.desktop_workspace(grant)
                assert updating["connection"] == "updating"
                assert updating["rooms"][0]["memberships"][0]["current"] == 5
                # A generation reset (new room_history_epoch) allows a restored Server to present a lower board.
                old_epoch = updating["room_history_epoch"]
                console._preview_sync_reset(None, None)
                reader.board_version = 1
                recovered = await console.desktop_workspace(grant)
                assert recovered["connection"] == "live"
                assert recovered["room_history_epoch"] != old_epoch
                assert recovered["rooms"][0]["memberships"][0]["current"] == 1
            finally:
                await console.close()

    asyncio.run(scenario())


def test_late_response_fenced_by_authority_epoch_not_freshness_only_transition(tmp_path):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_read():
            entered.set()
            await release.wait()
            return {"state": "ready", "messages": ["arrived"]}

        with open_console_cache(tmp_path / "client.sock", clock=lambda: int(now[0])) as cache:
            console, grant = await open_workspace(cache, reader)
            try:
                # 1. Freshness-only transition (live -> connecting) does NOT discard an in-flight read.
                read = asyncio.create_task(
                    console.desktop_read(reader, "/api/room", "room=one&session=s1", grant, slow_read()),
                )
                await entered.wait()
                reader.account_error = "unavailable"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                release.set()
                assert await read == {"state": "ready", "messages": ["arrived"]}

                # 2. Authority transition (session_expired) DOES discard an in-flight read.
                reader.account_error = None
                assert (await console.desktop_workspace(grant))["connection"] == "updating"
                assert (await console.desktop_workspace(grant))["connection"] == "live"
                entered.clear()
                release.clear()
                read2 = asyncio.create_task(
                    console.desktop_read(reader, "/api/room", "room=one&session=s1", grant, slow_read()),
                )
                await entered.wait()
                reader.account_error = "session_expired"
                reauth = await console.desktop_workspace(grant)
                assert reauth["authority"] == "reauth_required"
                release.set()
                assert await read2 == {"state": "unavailable"}
            finally:
                await console.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("denial", ["membership_changed", "board_ack_required", "room_archived"])
def test_authoritative_room_denials_clear_immediately(tmp_path, denial):
    async def scenario():
        reader = WorkspaceReader()
        query = "room=one&session=s1"

        async def page(result):
            return result

        with open_console_cache(tmp_path / "client.sock", clock=lambda: 1000) as cache:
            console, grant = await open_workspace(cache, reader)
            try:
                saved = {"state": "ready", "messages": ["secret"]}
                assert await console.desktop_read(reader, "/api/room", query, grant, page(saved)) == saved
                assert cache.view(grant, "scope", "/api/room", query) == saved
                epoch_before = console._authority_epoch
                result = await console.desktop_read(
                    reader, "/api/room", query, grant, page({"state": denial, "messages": []}),
                )
                assert result["state"] == denial
                assert console._authority_epoch == epoch_before + 1
                assert cache.view(grant, "scope", "/api/room", query) is None
            finally:
                await console.close()

    asyncio.run(scenario())


def test_single_pane_unavailable_keeps_workspace_live_when_account_is_fresh(tmp_path):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()

        async def page(result):
            return result

        with open_console_cache(tmp_path / "client.sock", clock=lambda: int(now[0])) as cache:
            console, grant = await open_workspace(cache, reader)
            try:
                # Single-pane unavailable with fresh account verification does not tear down global live phase.
                result = await console.desktop_read(
                    reader, "/api/tasks", "room=one", grant, page({"state": "unavailable"}),
                )
                assert result == {"state": "unavailable"}
                assert console.connection == "live"
                # Another pane continues working normally.
                chat = {"state": "ready", "messages": ["ok"]}
                assert await console.desktop_read(
                    reader, "/api/room", "room=one&session=s1", grant, page(chat),
                ) == chat
                assert console.connection == "live"
            finally:
                await console.close()

    asyncio.run(scenario())
