import asyncio
import sys

import pytest
from teamup_client.ipc import ClientError


def test_previews_warm_unopened_rooms_and_share_presence():
    from teamup_client._console_previews import PreviewScope, RoomPreviews

    async def scenario():
        one = PreviewScope("one", "reader", "member", "joined-1", 1, 1)
        two = PreviewScope("two", "reader", "member", "joined-2", 1, 1)
        unblock_chat = asyncio.Event()
        presence_calls = []

        async def chat(scope):
            await unblock_chat.wait()
            return {"state": "ready", "messages": [{"id": scope.room}]}

        async def members(scope):
            return {"state": "ready", "members": [{"id": scope.member_id}, {"id": "other"}]}

        async def presence(scope):
            presence_calls.append(scope.session)
            return "present", {
                "other": {"state": "online", "observed_at": "present", "age_ms": 200}
            }

        async def generation(scope):
            return "server-1"

        previews = RoomPreviews(chat, members, presence, generation, lambda scope: True)
        try:
            previews.reconcile([one, two])
            roster_batch = await observe(
                previews, lambda data: len(data["scopes"]) == 2
            )
            assert roster_batch["reset"] is True
            assert len(presence_calls) == 1
            assert all("chat" not in row for row in roster_batch["previews"])
            assert all(row["members"]["members"][1]["presence"]["state"] == "online"
                       for row in roster_batch["previews"])

            unblock_chat.set()
            batch = await observe(
                previews, lambda data: all("chat" in row for row in data["previews"])
            )
            changes = previews.snapshot(roster_batch["revision"])
            assert changes["reset"] is False
            assert changes["scopes"] == batch["scopes"]
            assert len(changes["previews"]) == 2
            assert previews.snapshot(batch["revision"])["previews"] == []

            previews.invalidate(room=one.room)
            stale = previews.snapshot(batch["revision"], inventory_current=False)
            assert [item["room"] for item in stale["invalidated"]] == [one.room]
            assert stale["previews"] == stale["scopes"] == []
            resumed = previews.snapshot(stale["revision"])
            assert [item["room"] for item in resumed["previews"]] == [two.room]
            assert len(presence_calls) == 1
        finally:
            await previews.close()

    asyncio.run(scenario())


def test_transport_failure_retains_preview_until_a_definitive_denial():
    from teamup_client._console_previews import PreviewScope, RoomPreviews

    async def scenario():
        scope = PreviewScope("one", "reader", "member", "joined", 1, 1)
        now = [0.0]
        status = ["ready"]
        attempts = []

        async def chat(scope):
            attempts.append(status[0])
            return {"state": status[0], "messages": [{"id": "1"}]}

        async def members(scope):
            return {"state": status[0], "members": [{"id": "other"}]}

        async def presence(scope):
            if status[0] != "ready":
                raise ClientError("unavailable", "Disconnected")
            return "present", {"other": {"state": "online", "observed_at": "present", "age_ms": 5}}

        async def generation(scope):
            return "server-1"

        previews = RoomPreviews(chat, members, presence, generation, lambda scope: True, clock=lambda: now[0])
        try:
            previews.reconcile([scope])
            before = await observe(
                previews, lambda data: any("chat" in row and "members" in row for row in data["previews"])
            )
            status[0] = "unavailable"
            now[0] = 20
            previews.hint()
            await spin_until(lambda: len(attempts) >= 2)
            retained = previews.snapshot()
            assert retained["revision"] == before["revision"]
            row = retained["previews"][0]
            assert row["chat"] == before["previews"][0]["chat"]
            assert row["members"]["members"][0]["presence"]["age_ms"] == 20_005

            status[0] = "membership_changed"
            now[0] = 50
            previews.hint()
            denied = await observe(previews, lambda data: bool(data["invalidated"]))
            assert denied["scopes"] == denied["previews"] == []
            assert denied["invalidated"] == before["scopes"]
        finally:
            await previews.close()

    asyncio.run(scenario())


def test_preview_members_emit_unobserved_presence_before_presence_arrives_and_age_out_online():
    from teamup_client._console_previews import PreviewScope, RoomPreviews

    async def scenario():
        scope = PreviewScope("one", "reader", "member", "joined", 1, 1)
        now = [0.0]
        allow_presence = asyncio.Event()

        async def chat(scope):
            return {"state": "ready", "messages": [{"id": "1"}]}

        async def members(scope):
            return {"state": "ready", "members": [{"id": "alice"}, {"id": "bob"}]}

        async def presence(scope):
            await allow_presence.wait()
            return "2026-12-13T00:00:00Z", {
                "alice": {"state": "online", "observed_at": "2026-12-13T00:00:00Z", "age_ms": 5},
            }

        async def generation(scope):
            return "server-1"

        previews = RoomPreviews(chat, members, presence, generation, lambda scope: True, clock=lambda: now[0])
        try:
            previews.reconcile([scope])
            pending = await observe(
                previews, lambda data: any("members" in row for row in data["previews"])
            )
            pending_members = pending["previews"][0]["members"]
            assert pending_members["presence_as_of"] is None
            assert all(m["presence"] is None for m in pending_members["members"])

            allow_presence.set()
            observed = await observe(
                previews,
                lambda data: any(
                    row.get("members", {}).get("presence_as_of") is not None
                    for row in data["previews"]
                ),
            )
            by_id = {m["id"]: m["presence"] for m in observed["previews"][0]["members"]["members"]}
            assert by_id["alice"]["state"] == "online"
            assert by_id["bob"] == {"state": "unknown", "observed_at": None, "age_ms": None}

            # Online badge ages out after ONLINE_LEASE_MS (45s) without a fresh heartbeat.
            now[0] = 45.0
            aged = previews.snapshot()["previews"][0]["members"]
            aged_by_id = {m["id"]: m["presence"] for m in aged["members"]}
            assert aged_by_id["alice"] == {"state": "unknown", "observed_at": None, "age_ms": None}
        finally:
            await previews.close()

    asyncio.run(scenario())


def test_late_room_read_cannot_repopulate_a_replaced_scope():
    from teamup_client._console_previews import PreviewScope, RoomPreviews

    async def scenario():
        before = PreviewScope("one", "reader", "member", "joined-1", 1, 1)
        after = PreviewScope("one", "reader", "member", "joined-2", 2, 2)
        started = asyncio.Event()
        release = asyncio.Event()

        async def chat(scope):
            if scope == before:
                started.set()
                await release.wait()
            return {"state": "ready", "messages": [{"id": scope.membership_id}]}

        async def members(scope):
            return {"state": "ready", "members": []}

        async def presence(scope):
            return "present", {}

        async def generation(scope):
            return "server-1"

        previews = RoomPreviews(chat, members, presence, generation, lambda scope: True)
        try:
            previews.reconcile([before])
            async with asyncio.timeout(1):
                await started.wait()
            previews.reconcile([after])
            release.set()
            batch = await observe(previews, lambda data: any("chat" in row for row in data["previews"]))
            assert len(batch["scopes"]) == 1
            assert batch["scopes"][0]["membership_id"] == "joined-2"
            assert batch["previews"][0]["chat"]["messages"] == [{"id": "joined-2"}]
        finally:
            await previews.close()

    asyncio.run(scenario())


async def spin_until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


async def observe(previews, predicate):
    batch = None

    def update():
        nonlocal batch
        batch = previews.snapshot()
        return predicate(batch)

    await spin_until(update)
    return batch


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_preview_route_is_private_authorized_and_checks_workspace(tmp_path):
    import httpx
    from teamup_client._console import serve_console
    from teamup_client._console_cache import open_console_cache
    from teamup_client._console_data import ConsoleReader, ConsoleSession

    room = "11111111-1111-4111-8111-111111111111"
    member = "22222222-2222-4222-8222-222222222222"
    membership = "3" * 32
    session = "a" * 64

    class Lifecycle:
        revoked = False
        tasks_offline = False

        def console_inactive_read_errors(self, prior_readers=None):
            return {"not_found"} if prior_readers is None or "other-room-reader" in prior_readers else set()


        def console_workspace_revision(self):
            return 0

        def console_bindings_pending(self):
            return False

        def console_retired_sessions(self):
            return []

        async def console_account_sessions(self):
            return frozenset({session})

        async def verify_console_account(self, *, include_session_status):
            if self.revoked:
                raise ClientError("session_revoked", "Revoked")
            return "owner"

    async def scenario():
        lifecycle = Lifecycle()
        binding = ConsoleSession(session, "fixture", "Reader", "credential")
        detail = {
            "room_id": room, "name": "Room", "latest_message_id": None,
            "membership_id": membership, "acked_board_version": 1,
            "current_board_version": 1, "history_policy": "full",
        }
        roster_member = {
            "member_id": member, "role_description": "Reader",
            "membership_id": membership, "acked_board_version": 1,
        }

        async def request(method, path, token, *, query=None):
            assert method == "GET"
            assert token == "credential"
            match path:
                case "/members/me":
                    return roster_member
                case "/rooms":
                    return {"rooms": [detail]}
                case "/room-directory":
                    return {"rooms": [], "next": None}
                case "/sync/capabilities":
                    return {"version": 1, "server_generation": "generation"}
                case "/presence":
                    return {"members": [], "as_of": "present"}
                case _:
                    if path == f"/rooms/{room}":
                        return detail
                    if path == f"/rooms/{room}/members":
                        return {"members": [roster_member]}
                    if path == f"/rooms/{room}/messages":
                        return {"messages": []}
                    if path == f"/rooms/{room}/tasks":
                        if lifecycle.tasks_offline:
                            raise ClientError("unavailable", "Room reader temporarily unavailable")
                        return {"tasks": [], "next_after": None}
                    raise ClientError("not_found", "Route unavailable")

        reader = ConsoleReader(lambda: (binding,), request, lifecycle)
        scope = "f" * 64

        async def sign_in(*args):
            return reader, scope, "profile-secret", "owner"

        with open_console_cache(tmp_path / "client.sock") as cache:
            async with serve_console(
                None, desktop=True, sign_in=sign_in,
                remember_scope=scope, offline_cache=cache,
            ) as endpoint:
                url, socket = endpoint.splitlines()
                origin, credential = url.split("/#")
                headers = {"Authorization": f"Bearer {credential}", "Origin": origin}
                async with (
                    httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as browser,
                    httpx.AsyncClient(
                        base_url=origin, headers=headers, transport=httpx.AsyncHTTPTransport(uds=socket),
                    ) as desktop,
                ):
                    response = await desktop.get("/api/room-previews")
                    assert response.json() == {"state": "unavailable"}
                    login = await desktop.post("/api/login", json={
                        "username": "owner", "password": "fixture", "remember_offline": True,
                    })
                    assert login.json()["state"] == "ready"
                    grant = login.json()["offline_grant"]
                    desktop.headers["X-TeamUp-Offline-Grant"] = grant
                    await desktop.get("/api/workspace")
                    workspace = await desktop.get("/api/workspace")
                    assert workspace.json()["room_previews_supported"] is True
                    assert workspace.json()["connection"] == "live"

                    async with asyncio.timeout(2):
                        while True:
                            batch = (await desktop.get("/api/room-previews")).json()
                            if any("chat" in item and "members" in item for item in batch["previews"]):
                                break
                            await asyncio.sleep(0)
                    assert batch["scopes"] == [{
                        "room": room, "session": session, "member_id": member,
                        "membership_id": membership, "current": 1, "acknowledged": 1,
                    }]
                    assert cache.view(grant, scope, "/api/room", f"room={room}&session={session}") is None
                    assert (await browser.get("/api/room-previews")).status_code == 404
                    assert (await desktop.get("/api/room-previews", params={"room": room})).status_code == 400
                    assert (await desktop.get("/api/room-previews", headers={"Authorization": ""})).status_code == 401
                    changes = await desktop.get("/api/room-previews", params={
                        "after": batch["revision"], "session": session, "room": room,
                    })
                    assert changes.json()["previews"] == []
                    saved_tasks = (await desktop.get("/api/tasks", params={"room": room})).json()
                    assert saved_tasks["state"] == "ready"
                    lifecycle.tasks_offline = True
                    retry = await desktop.get("/api/tasks", params={"room": room})
                    assert retry.json() == {**saved_tasks, "cached": True}
                    lifecycle.revoked = True
                    assert (await desktop.get("/api/workspace")).json()["state"] == "sign_in_required"
                    assert (await desktop.get("/api/room-previews")).json() == {"state": "unavailable"}

    asyncio.run(scenario())


class PreviewReader:
    room_id = "11111111-1111-4111-8111-111111111111"
    member = "22222222-2222-4222-8222-222222222222"
    membership = "3" * 32
    session = "a" * 64
    board_version = 1
    auth_error = None
    coverage = True

    def __init__(self):
        from types import SimpleNamespace

        self.stamp = SimpleNamespace(scope=SimpleNamespace(server_generation="generation"))
        self.chat_started = asyncio.Event()
        self.chat_release = asyncio.Event()
        self.hold_chat = False
        self.lose_roster = False

    def workspace_revision(self):
        return 0

    def workspace_with_wake_status(self, workspace):
        return workspace

    def for_offline_use(self, room_id, view):
        return view  # no hidden rooms here

    async def verify_console_account(self, **options):
        if self.auth_error:
            raise ClientError(self.auth_error, "Account unavailable")
        return "owner"

    async def workspace(self, **options):
        return {
            "sessions": [{"id": self.session, "member_id": self.member, "state": "ready"}],
            "rooms": [{"id": self.room_id, "memberships": [{
                "session": self.session, "membership_id": self.membership,
                "current": self.board_version, "acknowledged": self.board_version,
            }]}],
        }

    def room_preview_binding(self, identity):
        return "approved-binding" if identity == self.session else None

    def room_history_scope(self, *args, **options):
        return self.stamp if self.coverage else None

    def invalidate_room_preview(self, identity, room):
        assert (identity, room) == (self.session, self.room_id)
        self.coverage = False

    def watch_room_preview_hints(self, callback):
        self.hint = callback
        return lambda: None

    def watch_room_preview_invalidations(self, callback):
        self.sync_reset = callback
        return lambda: None

    async def room(self, identity, room, **options):
        board = self.board_version
        if self.hold_chat:
            self.chat_started.set()
            await self.chat_release.wait()
        return {
            "state": "ready", "messages": [{"id": str(board)}], "board": {
                "current": board, "acknowledged": board, "membership_id": self.membership,
            },
        }

    async def room_members(self, identity, room, *, include_presence):
        if self.lose_roster:
            await self.chat_started.wait()
            return {"state": "not_found"}
        return {
            "state": "ready", "current": self.board_version,
            "members": [{"id": self.member, "membership_id": self.membership,
                         "acknowledged": self.board_version}],
        }

    async def room_preview_generation(self, identity, room):
        return self.stamp.scope.server_generation

    async def room_preview_presence(self, identity):
        return "observed", {}


async def open_preview_workspace(cache, reader):
    from teamup_client._console import ConsoleSession
    from teamup_client._console_previews import RoomPreviews

    async def sign_in(*args):
        return reader, "scope", "profile-secret", "owner"

    console = ConsoleSession(None, sign_in, "scope", cache)
    result = await console.login("owner", "fixture", private=True, remember_offline=True)
    grant = result["offline_grant"]
    await console.desktop_workspace(grant)
    assert (await console.desktop_workspace(grant))["connection"] == "live"
    assert isinstance(console._previews, RoomPreviews)
    await observe(
        console._previews, lambda data: any("chat" in row and "members" in row for row in data["previews"]),
    )
    return console, grant


def test_latest_chat_failure_returns_saved_page_to_a_reopened_window(tmp_path):
    from teamup_client._console_cache import open_console_cache

    async def scenario():
        reader = PreviewReader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                query = f"session={reader.session}&room={reader.room_id}&limit=20"
                async def unavailable():
                    return {"state": "unavailable"}

                missing = await console.desktop_read(reader, "/api/room", query, grant, unavailable())
                assert missing == {"state": "unavailable"}
                assert console.connection == "live"
                saved = await console.desktop_read(
                    reader, "/api/room", query, grant, reader.room(reader.session, reader.room_id),
                )
                result = await console.desktop_read(reader, "/api/room", query, grant, unavailable())
                assert result == {**saved, "cached": True}
                assert console.connection == "live"
            finally:
                await console.close()

    asyncio.run(scenario())


def test_reconfirmed_reader_reloads_preview_without_invalidating_open_chat(tmp_path):
    from teamup_client._console_cache import open_console_cache
    from teamup_client._console_data import ConsoleSession

    class Reader(PreviewReader):
        revision = 0

        def room_preview_binding(self, identity):
            return ConsoleSession(identity, "fixture", "Reader", "member-token", self.revision)

        def room_preview_binding_interrupted(self, binding):
            return binding.revision == 0

    async def scenario():
        reader = Reader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                before = await console.desktop_previews(grant)
                reader.revision += 1
                reader.hold_chat = True
                await console.desktop_workspace(grant)
                pending = await console.desktop_previews(grant, after=before["revision"])
                assert pending["invalidated"] == []
                assert pending["previews"] == []
                reader.chat_release.set()
                await observe(console._previews, lambda data: any("chat" in p for p in data["previews"]))
            finally:
                await console.close()

    asyncio.run(scenario())


def test_preview_poll_during_binding_recheck_does_not_report_room_loss(tmp_path):
    from teamup_client._console_cache import open_console_cache

    async def scenario():
        reader = PreviewReader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                before = await console.desktop_previews(grant)
                reader.workspace_revision = lambda: 1
                during = await console.desktop_previews(grant, after=before["revision"])
                assert not during.get("invalidated")
                assert not during.get("previews")
                assert not during.get("scopes")
                reader.hint(reader.session, reader.room_id, invalidated=True)
                denied = await console.desktop_previews(grant, after=before["revision"])
                assert denied["invalidated"] == before["scopes"]
            finally:
                await console.close()

    asyncio.run(scenario())


def test_temporary_older_page_failure_keeps_the_desktop_workspace_live(tmp_path):
    from teamup_client._console_cache import open_console_cache

    async def scenario():
        reader = PreviewReader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                previous = await console.desktop_previews(grant)
                query = f"before=20&limit=20&room={reader.room_id}&session={reader.session}"

                async def delayed_page():
                    return {"state": "unavailable", "messages": []}

                result = await console.desktop_read(reader, "/api/room", query, grant, delayed_page())
                assert result["state"] == "unavailable"
                assert not result.get("cached")
                assert console.connection == "live"
                assert (await console.desktop_previews(grant))["scopes"] == previous["scopes"]

                reader.auth_error = "unavailable"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                assert (await console.desktop_previews(grant))["state"] == "unavailable"
            finally:
                await console.close()

    asyncio.run(scenario())


def test_member_denial_fences_held_chat_and_disallows_local_history(tmp_path, monkeypatch):
    from teamup_client import _console
    from teamup_client._console_cache import open_console_cache
    from teamup_client._console_previews import RoomPreviews

    async def scenario():
        reader = PreviewReader()
        elapsed = [0]
        preview_class = RoomPreviews

        def with_clock(*args, **kwargs):
            return preview_class(*args, clock=lambda: elapsed[0], **kwargs)

        monkeypatch.setattr(_console, "RoomPreviews", with_clock)
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                assert console.room_history_scope(reader, reader.session, reader.room_id) is reader.stamp
                reader.hold_chat = True
                reader.lose_roster = True
                elapsed[0] = 20
                reader.hint(reader.session, reader.room_id)
                denied = await observe(console._previews, lambda data: bool(data["invalidated"]))
                assert denied["scopes"] == []
                assert console.room_history_scope(reader, reader.session, reader.room_id) is None
                assert reader.coverage is False

                reader.chat_release.set()
                await spin_until(lambda: not console._previews._refreshes)
                assert (await console.desktop_previews(grant))["previews"] == []
            finally:
                await console.close()

    asyncio.run(scenario())


def test_observed_board_advance_invalidates_all_retained_room_reads(tmp_path):
    from teamup_client._console_cache import open_console_cache

    async def scenario():
        reader = PreviewReader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                query = f"room={reader.room_id}&session={reader.session}"

                async def latest_board():
                    return {"state": "ready", "board": {"version": 2}}

                ready = await console.desktop_read(
                    reader, "/api/room-board", query, grant, latest_board(),
                )
                assert ready["board"]["version"] == 2
                invalidated = await console.desktop_previews(grant)
                assert invalidated["scopes"] == []
                assert invalidated["invalidated"][0]["current"] == 1
                assert console.room_history_scope(reader, reader.session, reader.room_id) is None
            finally:
                await console.close()

    asyncio.run(scenario())


def test_generation_cutover_drops_saved_room_pages_on_same_scope_restore(tmp_path):
    from teamup_client._console_cache import open_console_cache

    async def scenario():
        reader = PreviewReader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                query = f"room={reader.room_id}&session={reader.session}"

                async def room_page():
                    return {"state": "ready", "messages": [{"id": "old-generation-message"}]}

                await console.desktop_read(reader, "/api/room", query, grant, room_page())
                assert cache.view(grant, "scope", "/api/room", query) is not None
                old = await console.desktop_previews(grant)
                epoch = (await console.desktop_workspace(grant, poll=True))["room_history_epoch"]

                reader.stamp.scope.server_generation = "restored-generation"
                reader.sync_reset(None, None)
                workspace = await console.desktop_workspace(grant)
                assert workspace["connection"] == "live"
                assert workspace["room_history_epoch"] != epoch
                current = await console.desktop_previews(grant, after=old["revision"])
                assert current["reset"] is True
                assert cache.view(grant, "scope", "/api/room", query) is None
                reader.auth_error = "unavailable"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                page = await console.desktop_read(reader, "/api/room", query, grant, None)
                assert page == {"state": "unavailable"}
            finally:
                await console.close()

    asyncio.run(scenario())


def test_board_advance_seen_by_alternate_reader_fences_held_primary(tmp_path, monkeypatch):
    from teamup_client import _console
    from teamup_client._console_cache import open_console_cache
    from teamup_client._console_previews import RoomPreviews

    class TwoReaders(PreviewReader):
        other_session = "b" * 64
        other_member = "44444444-4444-4444-8444-444444444444"
        saw_new_board = False

        def __init__(self):
            super().__init__()
            self.invalidated_readers = []

        async def workspace(self, **options):
            data = await super().workspace(**options)
            data["sessions"].append({
                "id": self.other_session, "member_id": self.other_member, "state": "ready",
            })
            joins = data["rooms"][0]["memberships"]
            joins.append({**joins[0], "session": self.other_session})
            return data

        def room_preview_binding(self, identity):
            if identity == self.other_session:
                return "approved-alternate"
            return super().room_preview_binding(identity)

        async def room_members(self, identity, room, *, include_presence):
            result = await super().room_members(identity, room, include_presence=include_presence)
            if identity == self.other_session:
                result["members"][0]["id"] = self.other_member
                if self.saw_new_board:
                    result["current"] = 2
            return result

        def invalidate_room_preview(self, identity, room):
            assert room == self.room_id
            self.invalidated_readers.append(identity)

    async def scenario():
        reader = TwoReaders()
        elapsed = [0]

        def with_clock(*args, **kwargs):
            return RoomPreviews(*args, clock=lambda: elapsed[0], **kwargs)

        monkeypatch.setattr(_console, "RoomPreviews", with_clock)
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                reader.hold_chat = True
                elapsed[0] = 20
                reader.hint(reader.session, reader.room_id)
                async with asyncio.timeout(1):
                    await reader.chat_started.wait()
                reader.saw_new_board = True
                await console.desktop_previews(grant, room=reader.room_id, session=reader.other_session)
                invalidated = await observe(
                    console._previews, lambda data: len(data["invalidated"]) == 2,
                )
                assert invalidated["scopes"] == []
                assert set(reader.invalidated_readers) == {reader.session, reader.other_session}
                assert console.room_history_scope(reader, reader.session, reader.room_id) is None

                reader.chat_release.set()
                await spin_until(lambda: not console._previews._refreshes)
                assert (await console.desktop_previews(grant))["previews"] == []
            finally:
                await console.close()

    asyncio.run(scenario())


def test_invalidation_reports_previously_selected_alternate_scope():
    from teamup_client._console_previews import PreviewScope, RoomPreviews

    async def scenario():
        primary = PreviewScope("room", "primary", "member-1", "joined-1", 1, 1)
        alternate = PreviewScope("room", "alternate", "member-2", "joined-2", 1, 1)

        async def chat(scope):
            return {"state": "ready", "messages": []}

        async def members(scope):
            return {"state": "ready", "members": []}

        async def presence(scope):
            return "present", {}

        async def generation(scope):
            return "server-1"

        previews = RoomPreviews(chat, members, presence, generation, lambda scope: True)
        try:
            previews.reconcile([primary, alternate])
            previews.prioritize(alternate.key)
            await observe(previews, lambda data: len(data["scopes"]) == 2)
            previews.prioritize(None)
            assert {row["session"] for row in previews.snapshot()["scopes"]} == {"primary"}
            previews.invalidate(room=primary.room)
            assert {row["session"] for row in previews.snapshot()["invalidated"]} == {
                "primary", "alternate",
            }
            previews.prioritize(alternate.key)
            assert previews.snapshot()["scopes"] == []
        finally:
            await previews.close()

    asyncio.run(scenario())


def test_a_withheld_room_is_not_saved_while_the_kept_chat_waits_for_its_generation(tmp_path):
    """The Workspace is saved once before the generation is known; when that fails, it is the only save."""
    from teamup_client._console import ConsoleSession
    from teamup_client._console_cache import open_console_cache

    class Reader(PreviewReader):
        withheld = False

        async def workspace(self, **options):
            snapshot = await super().workspace(**options)
            snapshot["rooms"][0]["history_policy"] = "retained"
            snapshot["rooms"].append({"id": "withheld", "name": "Withheld", "memberships": []})
            return snapshot

        def for_offline_use(self, room_id, view):
            if room_id is not None or not self.withheld:
                return view
            return {**view, "rooms": [room for room in view["rooms"] if room["id"] != "withheld"]}

        async def room_preview_generation(self, identity, room):
            if self.withheld:
                raise ClientError("unavailable", "Try again")
            return await super().room_preview_generation(identity, room)

    async def scenario():
        reader = Reader()
        query = f"limit=20&room={reader.room_id}&session={reader.session}"

        async def sign_in(*args):
            return reader, "scope", "renewed-credential", "owner"

        with open_console_cache(tmp_path / "client.sock") as cache:
            def saved():
                return {room["id"] for room in cache.view(grant, "scope", "/api/workspace", "")["rooms"]}

            console, grant = await open_preview_workspace(cache, reader)
            try:
                page = await console.desktop_read(
                    reader, "/api/room", query, grant, reader.room(reader.session, reader.room_id),
                )
            finally:
                await console.close()
            assert saved() == {reader.room_id, "withheld"}
            reader.withheld = True
            console = ConsoleSession(None, sign_in, "scope", cache)
            try:
                await console.login("owner", "fixture", private=True, remember_offline=True, grant=grant)
                assert (await console.desktop_workspace(grant))["connection"] == "updating"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                assert cache.view(grant, "scope", "/api/room", query) == page
                assert saved() == {reader.room_id}
            finally:
                await console.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("change", [
    None, "room_id", "session", "member", "membership", "board_version", "acknowledged",
    "history_policy", "generation", "unconfirmed_generation", "missing_directory", "later_directory",
])
def test_saved_chat_cutover_after_restart_checks_exact_scope_and_page(tmp_path, change, monkeypatch):
    from teamup_client._console import ConsoleSession
    from teamup_client._console_cache import open_console_cache

    class Reader(PreviewReader):
        history_policy = "retained"
        acknowledged = 1
        generation_error = False

        async def workspace(self, **options):
            snapshot = await super().workspace(**options)
            room = snapshot["rooms"][0]
            if self.history_policy is not None:
                room["history_policy"] = self.history_policy
            room["memberships"][0]["acknowledged"] = self.acknowledged
            return snapshot

        async def room_preview_generation(self, identity, room):
            if self.generation_error:
                raise ClientError("unavailable", "Try again")
            return await super().room_preview_generation(identity, room)

    async def scenario():
        socket = tmp_path / "client.sock"
        reader = Reader()
        if change == "later_directory":
            reader.history_policy = None
        query = f"limit=20&room={reader.room_id}&session={reader.session}"
        now = [1000]
        monkeypatch.setattr("teamup_client._console.monotonic", lambda: float(now[0]))
        with open_console_cache(socket, clock=lambda: now[0]) as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                now[0] += 31  # A fresh pane read can follow an older inventory.
                page = await console.desktop_read(
                    reader, "/api/room", query, grant, reader.room(reader.session, reader.room_id),
                )
                cache.save("/api/tasks", f"room={reader.room_id}", {"state": "ready"})
            finally:
                await console.close()

        if change == "missing_directory":
            reader.history_policy = None
        elif change == "later_directory":
            reader.history_policy = "retained"
        elif change == "generation":
            reader.stamp.scope.server_generation = "replacement"
        elif change == "unconfirmed_generation":
            reader.generation_error = True
        elif change is not None:
            setattr(reader, change, {
                "room_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
                "session": "f" * 64, "member": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
                "membership": "d" * 32, "board_version": 2, "acknowledged": 0,
                "history_policy": "since_joining",
            }[change])

        async def sign_in(*args):
            return reader, "scope", "renewed-credential", "owner"

        with open_console_cache(socket, clock=lambda: now[0]) as cache:
            now[0] += 30
            console = ConsoleSession(None, sign_in, "scope", cache)
            try:
                signed_in = await console.login(
                    "owner", "fixture", private=True, remember_offline=True, grant=grant,
                )
                assert signed_in["offline_grant"] == grant
                updating = await console.desktop_workspace(grant)
                assert updating["connection"] == "updating"
                result = await console.desktop_workspace(grant)
                if change == "unconfirmed_generation":
                    assert result["connection"] == "connecting"
                    assert result["offline_expires_at"] == 1000 + 72 * 3600
                    assert cache.view(grant, "scope", "/api/room", query) == page
                    reader.generation_error = False
                    await console.desktop_workspace(grant)
                    result = await console.desktop_workspace(grant)
                assert result["connection"] == "live"
                if change in {None, "generation"}:
                    changed_epoch = result["room_history_epoch"] != updating["room_history_epoch"]
                    assert changed_epoch == (change == "generation")
                expected = page if change in (None, "unconfirmed_generation", "missing_directory", "later_directory") else None
                assert cache.view(grant, "scope", "/api/room", query) == expected
                assert cache.view(grant, "scope", "/api/room", query + "&before=4") is None
                assert cache.view(grant, "scope", "/api/tasks", f"room={PreviewReader.room_id}") is None
                if change in {"missing_directory", "later_directory"}:
                    second = query + "&before=4"
                    await console.desktop_read(
                        reader, "/api/room", second, grant, reader.room(reader.session, reader.room_id),
                    )
                    reader.history_policy = "since_joining"
                    assert (await console.desktop_workspace(grant))["connection"] == "live"
                    assert cache.view(grant, "scope", "/api/room", query) is None
                    assert cache.view(grant, "scope", "/api/room", second) is None
            finally:
                await console.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("probe", ["unavailable", "not_found", "forbidden", "success", "stale_denial"])
def test_cutover_applies_current_denial_and_retries_when_generation_probe_changes_inventory(tmp_path, probe):
    from teamup_client._console_cache import open_console_cache

    class Reader(PreviewReader):
        other_room = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        include_both = True
        fail_probe = False
        revision = 0
        inventories = 0

        def workspace_revision(self):
            return self.revision

        async def workspace(self, **options):
            self.inventories += 1
            snapshot = await super().workspace(**options)
            room = snapshot["rooms"][0]
            snapshot["rooms"] = [room, {**room, "id": self.other_room}] if self.include_both else [room]
            return snapshot

        def invalidate_room_preview(self, identity, room):
            assert identity == self.session and room in {self.room_id, self.other_room}

        async def room_preview_generation(self, identity, room):
            if self.fail_probe:
                self.revision += 1
                if probe == "stale_denial":
                    self.hint(self.session, self.other_room, True)
                    raise ClientError("forbidden", "Denial returned after the Console scope changed")
                if probe != "success":
                    raise ClientError(probe, "Binding changed during generation verification")
            return await super().room_preview_generation(identity, room)

    async def scenario():
        reader = Reader()
        with open_console_cache(tmp_path / "client.sock") as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                def query(room):
                    return f"room={room}&session={reader.session}"

                for room in (reader.room_id, reader.other_room):
                    await console.desktop_read(
                        reader, "/api/room", query(room), grant, reader.room(reader.session, room),
                    )
                reader.auth_error = "unavailable"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                reader.auth_error = None
                reader.include_both = False
                reader.fail_probe = True
                assert (await console.desktop_workspace(grant))["connection"] == "updating"
                workspace = await console.desktop_workspace(grant)
                assert workspace["connection"] == "connecting"
                assert cache.view(grant, "scope", "/api/room", query(reader.other_room)) is None
                candidate = cache.view(grant, "scope", "/api/room", query(reader.room_id))
                if probe in {"not_found", "forbidden"}:
                    assert candidate is None
                else:
                    assert candidate["messages"]
                    assert [room["id"] for room in workspace["rooms"]] == [reader.room_id]

                reader.fail_probe = False
                inventories = reader.inventories
                assert (await console.desktop_workspace(grant, poll=True))["connection"] == "updating"
                assert (await console.desktop_workspace(grant, poll=True))["connection"] == "live"
                assert reader.inventories == inventories + 1
            finally:
                await console.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("first_has_grant", [True, False])
def test_offline_deadline_during_generation_verification_requires_sign_in(tmp_path, first_has_grant):
    from teamup_client._console_cache import GRANT_SECONDS, open_console_cache

    class Reader(PreviewReader):
        waiting = False

        async def room_preview_generation(self, identity, room):
            if self.waiting:
                started.set()
                await release.wait()
            return await super().room_preview_generation(identity, room)

    now = [1000]
    started = asyncio.Event()
    release = asyncio.Event()

    async def scenario():
        reader = Reader()
        with open_console_cache(tmp_path / "client.sock", clock=lambda: now[0]) as cache:
            console, grant = await open_preview_workspace(cache, reader)
            try:
                query = f"room={reader.room_id}&session={reader.session}"
                await console.desktop_read(
                    reader, "/api/room", query, grant, reader.room(reader.session, reader.room_id),
                )
                reader.auth_error = "unavailable"
                assert (await console.desktop_workspace(grant))["connection"] == "connecting"
                reader.auth_error = None
                reader.waiting = True
                now[0] += GRANT_SECONDS - 1
                first = grant if first_has_grant else None
                assert (await console.desktop_workspace(first, poll=True))["connection"] == "updating"
                await started.wait()
                second = None if first_has_grant else grant
                joined = asyncio.create_task(console.desktop_workspace(second, poll=True))
                await asyncio.sleep(0)
                assert not joined.done()
                now[0] += 1
                release.set()
                assert await joined == {
                    "state": "sign_in_required", "reason": "offline_expired",
                }
                assert cache.admission(grant, "scope") is None
            finally:
                await console.close()

    asyncio.run(scenario())
