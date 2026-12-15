import asyncio

from teamup_client._console import ConsoleSession
from teamup_client._console_cache import open_console_cache
from test_console_cache import OFFLINE_SECONDS, WorkspaceReader


def _session(cache, reader, now):
    async def sign_in(*args):
        return reader, "scope", "fixture-account-credential", "alice"

    return ConsoleSession(None, sign_in, "scope", cache, clock=lambda: now[0])


def test_fallback_workspace_does_not_resurrect_a_room_invalidated_in_this_session(tmp_path):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()
        reader.invalidate_room_preview = lambda *a: None
        with open_console_cache(tmp_path / "c.sock", clock=lambda: int(now[0])) as cache:
            console = _session(cache, reader, now)
            try:
                await console.login("alice", "fixture", private=True, remember_offline=False)
                await console.desktop_workspace(None)
                live = await console.desktop_workspace(None)
                assert live["rooms"][0]["id"] == "one"
                # A definitive denial / departure for room "one" arrives.
                console._invalidate_preview_scopes(room="one", session="s1")
                reader.account_error = "unavailable"
                fallback = await console.desktop_workspace(None)
                assert fallback["connection"] == "connecting"
                assert [room["id"] for room in fallback["rooms"]] == []
            finally:
                await console.close()

    asyncio.run(scenario())


def test_no_grant_pane_reads_while_connecting_do_not_report_sign_in_required(tmp_path):
    async def scenario():
        now = [1000.0]
        reader = WorkspaceReader()
        with open_console_cache(tmp_path / "c.sock", clock=lambda: int(now[0])) as cache:
            console = _session(cache, reader, now)
            try:
                await console.login("alice", "fixture", private=True, remember_offline=False)
                await console.desktop_workspace(None)
                await console.desktop_workspace(None)
                reader.account_error = "unavailable"
                connecting = await console.desktop_workspace(None)
                assert connecting["authority"] == "authorized"
                result = await console.desktop_read(reader, "/api/room", "room=one&session=s1", None, None)
                assert result.get("state") != "sign_in_required", result
            finally:
                await console.close()

    asyncio.run(scenario())


def test_pane_read_after_offline_grant_expiry_reports_offline_expired(tmp_path):
    async def scenario():
        now = [1000]
        reader = WorkspaceReader()
        with open_console_cache(tmp_path / "c.sock", clock=lambda: now[0]) as cache:
            console = _session(cache, reader, now)
            try:
                result = await console.login("alice", "fixture", private=True, remember_offline=True)
                grant = result["offline_grant"]
                await console.desktop_workspace(grant)
                assert (await console.desktop_workspace(grant))["connection"] == "live"
                reader.account_error = "unavailable"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                now[0] += OFFLINE_SECONDS
                ended = {"state": "sign_in_required", "reason": "offline_expired"}
                pane = await console.desktop_read(reader, "/api/room", "room=one&session=s1", grant, None)
                assert pane == ended
                assert await console.desktop_workspace(grant) == ended
            finally:
                await console.close()

    asyncio.run(scenario())
