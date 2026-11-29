from teamup_client._console_cache import open_console_cache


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
        now[0] = 4600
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
    import asyncio

    import httpx
    from teamup_client._console import serve_console
    from teamup_client.ipc import ClientError

    class Reader:
        revoked = False

        async def verify_console_account(self):
            if self.revoked:
                raise ClientError("unauthorized", "Revoked")
            return "alice"

        async def workspace(self, **options):
            return {"rooms": [], "sessions": [], "fresh": True}

    async def scenario():
        reader = Reader()
        scope = "a" * 64

        async def sign_in(username, password, remember_scope):
            return reader, scope, "fixture-account-credential"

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
        now[0] = 4599
        assert cache.issue("scope", "alice", grant, profile_credential="renewed") == grant
        now[0] = 4600
        assert cache.view(grant, "scope", "/api/tasks", "room=one") is None
        cache.commit_workspace({"rooms": [], "sessions": []}, reset=True, renew=True)
        assert cache.admission(grant, "scope") == ("alice", 8200)
        assert cache.view(grant, "scope", "/api/tasks", "room=one") is None
        cache.bind_profile("unrelated-cli-token")
        assert cache.admission(grant, "scope") is None


def test_workspace_cutover_rejects_delayed_task_page(tmp_path):
    import asyncio

    from teamup_client._console import ConsoleSession

    class Reader:
        joined = True

        async def verify_console_account(self):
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
            return reader, "scope", "fixture-account-credential"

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
