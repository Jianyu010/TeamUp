import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from teamup_client._config import Binding, Install, owner_key
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client._notices import binding_scope, open_store
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import CommandScope, RoomScope, open_room_store
from teamup_client._room_sync import RoomSync
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator

MEMBER = "00000000-0000-4000-8000-000000000001"
REPLACEMENT = "00000000-0000-4000-8000-000000000002"
BINDING = Binding("binding", "member-token", "codex@mac", "session", harness="codex")
PARAMS = {"name": "Agent", "description": "Tests a stable binding"}


def config(*, server_socket=None):
    return SimpleNamespace(
        server_url="http://127.0.0.1:8000",
        server_socket=server_socket,
        account_token="account-token",
        enrollment_key=None,
        bindings=(BINDING,),
        installs=(),
    )


class Server:
    def __init__(self, member_id):
        self.member_id = member_id
        self.calls = []
        self.checked = asyncio.Event()
        self.owner_id = None
        self.signed_owner = None
        self.stream_opened = False
        self.generation = "generation-a"
        self.retired = False
        self.drop_retirement_reply = False

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        self.calls.append((method, path, query, body))
        profile = {"member_id": self.member_id, "role_description": "Agent"}
        if path == "/members/me":
            self.checked.set()
            if not self.member_id or self.retired:
                raise ClientError("not_registered", "Missing member")
            if self.owner_id and (query or {}).get("include_owner") == "true":
                profile["owner_id"] = self.owner_id
            return profile
        if path == "/members/me/displacement":
            raise ClientError("not_found", "No displacement for this credential")
        if path == "/auth/capabilities":
            assert token == "account-token" and kwargs["member_auth"] is False
            assert query == {"include_owner": "true"}
            return {"admin": False, **({"owner_id": self.signed_owner} if self.signed_owner else {})}
        if path == f"/members/{MEMBER}/archive":
            assert token == "account-token" and kwargs["member_auth"] is False
            if self.signed_owner != self.owner_id:
                raise ClientError("not_found", "Archive belongs to another account")
            return {"conversations": []}
        if path == "/members":
            self.member_id = REPLACEMENT
            return {**profile, "member_id": REPLACEMENT}
        if path == "/sync/capabilities":
            return {"version": 1, "server_generation": self.generation}
        if path in {"/members/me/retire", "/members/me/retirement"}:
            capture = body or query or {}
            if capture and capture["server_generation"] != self.generation:
                raise ClientError("server_generation_changed", "Generation changed")
            if capture and capture["expected_member_id"] != self.member_id:
                raise ClientError("member_identity_changed", "Member changed")
            if method == "POST":
                self.retired = True
                if self.drop_retirement_reply:
                    raise ClientError("unavailable", "The retirement reply was lost")
            elif not self.retired:
                raise ClientError("not_found", "Member is still active")
            receipt = {**profile, "retired": True}
            if capture:
                receipt["server_generation"] = self.generation
            return receipt
        assert path == "/rooms"
        return {"rooms": []}

    @asynccontextmanager
    async def events(self, token):
        self.stream_opened = True
        yield


@pytest.mark.parametrize("replacement", [None, REPLACEMENT])
def test_registration_pins_member_across_process_restarts(tmp_path, replacement):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        with open_store(socket) as notices:
            coordinator = build_coordinator(config(), Server(MEMBER), notices, None, None, {})
            result = await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            assert result["member_id"] == MEMBER
            session_id = coordinator.console_sessions()[0].id

        with open_store(socket) as notices:
            server = Server(replacement)
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            with pytest.raises(ClientError) as error:
                await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            assert error.value.code == "member_identity_changed"
            assert not any(path == "/members" for _, path, _, _ in server.calls)
            assert coordinator.console_sessions() == ()
            assert coordinator.console_retired_sessions() == []
            assert await coordinator.confirmed_binding(session_id) is None

            for method in ("notifications", "list_rooms", "retire_identity"):
                with pytest.raises(ClientError) as error:
                    await coordinator.execute(BINDING.binding_key, method, {})
                assert error.value.code == "member_identity_changed"
            assert not any(
                path in {"/rooms", "/members/me/retire"} for _, path, _, _ in server.calls
            )

            server.member_id = MEMBER
            assert (await coordinator.execute(BINDING.binding_key, "register", PARAMS))[
                "member_id"
            ] == MEMBER
            assert coordinator.console_sessions()[0].id == session_id

    asyncio.run(scenario())


def test_forwarded_servers_at_the_same_url_have_independent_retirement_state(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        first = config(server_socket=tmp_path / "gateway-a.sock")
        second = config(server_socket=tmp_path / "gateway-b.sock")
        # The same session with a credential of its own for the other Server (#854).
        second.bindings = (replace(BINDING, member_token="other-member-token"),)
        first_server = Server(MEMBER)
        first_server.drop_retirement_reply = True

        with open_store(socket) as notices:
            coordinator = build_coordinator(first, first_server, notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            with pytest.raises(ClientError) as error:
                await coordinator.execute(BINDING.binding_key, "retire_identity", {})
            assert error.value.code == "unavailable"

        with open_store(socket) as notices:
            coordinator = build_coordinator(second, Server(REPLACEMENT), notices, None, None, {})
            profile = await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            assert profile["member_id"] == REPLACEMENT
            assert coordinator.console_retired_sessions() == []

        with open_store(socket) as notices:
            coordinator = build_coordinator(first, first_server, notices, None, None, {})
            assert coordinator.console_sessions() == ()
            receipt = await coordinator.execute(BINDING.binding_key, "retire_identity", {})
            assert receipt["member_id"] == MEMBER

        with open_store(socket) as notices:
            coordinator = build_coordinator(second, Server(REPLACEMENT), notices, None, None, {})
            profile = await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            assert profile["member_id"] == REPLACEMENT
            assert coordinator.console_retired_sessions() == []

    asyncio.run(scenario())


def test_reconnect_invalidates_previous_binding_without_opening_an_event_stream(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        with open_store(socket) as notices:
            server = Server(MEMBER)
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            session_id = coordinator.console_sessions()[0].id
            binding = await coordinator.confirmed_binding(session_id)
            assert binding is not None and binding.member_id == MEMBER
            server.checked.clear()
            server.member_id = REPLACEMENT
            async with coordinator.watching_inboxes():
                await asyncio.wait_for(server.checked.wait(), 1)
                assert not coordinator.binding_current(binding)
                assert coordinator.console_sessions() == ()
                assert not server.stream_opened

    asyncio.run(scenario())


def test_durable_retirement_carries_captured_actor_and_generation_after_restart(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        server = Server(MEMBER)
        server.drop_retirement_reply = True
        with open_store(socket) as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            with pytest.raises(ClientError) as unavailable:
                await coordinator.execute(BINDING.binding_key, "retire_identity", {})
            assert unavailable.value.code == "unavailable"
            assert server.calls[-1] == (
                "POST", "/members/me/retire", None,
                {"expected_member_id": MEMBER, "server_generation": "generation-a"},
            )
            assert coordinator.console_sessions() == ()

        server.generation = "generation-b"
        with open_store(socket) as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            assert coordinator.console_sessions() == ()
            with pytest.raises(ClientError) as error:
                await coordinator.execute(BINDING.binding_key, "retire_identity", {})
            assert error.value.code == "server_generation_changed"
            assert coordinator.console_retired_sessions() == []
            assert [call[1] for call in server.calls].count("/members/me/retire") == 1

            server.generation = "generation-a"
            assert await coordinator.execute(BINDING.binding_key, "retire_identity", {}) == {
                "member_id": MEMBER,
                "role_description": "Agent",
                "retired": True,
            }
            assert coordinator.console_retired_sessions()[0]["member_id"] == MEMBER

    asyncio.run(scenario())


def test_signed_in_console_requires_the_confirmed_members_owner(tmp_path):
    async def scenario():
        socket = tmp_path / "teamup.sock"
        server = Server(MEMBER)
        server.owner_id = "account-a"
        server.signed_owner = "account-a"
        with open_store(socket) as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {}, signed_in_console=True)
            profile = await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            assert "owner_id" not in profile
            session_id = coordinator.console_sessions()[0].id
            for _ in range(2):
                binding = await coordinator.confirmed_binding(session_id)
                assert binding is not None and binding.account_id == "account-a"
            assert [c[1] for c in server.calls].count("/auth/capabilities") == 1
            server.owner_id = None
            assert await coordinator.confirmed_binding(session_id) is None
            assert coordinator.console_sessions() == ()

        server.owner_id = "account-a"
        server.signed_owner = "account-b"
        with open_store(socket) as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {}, signed_in_console=True)
            assert await coordinator.confirmed_binding(session_id) is None
            assert coordinator.console_sessions() == ()
            assert coordinator.console_retired_sessions() == []
            with pytest.raises(ClientError) as error:
                await coordinator.execute(BINDING.binding_key, "list_rooms", {})
            assert error.value.code == "member_identity_changed"
            assert not any(path == "/rooms" for _, path, _, _ in server.calls)

        server.owner_id = server.signed_owner = None
        with open_store(socket) as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {}, signed_in_console=True)
            assert await coordinator.confirmed_binding(session_id) is None
            assert coordinator.console_sessions() == ()

    asyncio.run(scenario())


def test_legacy_archive_requires_authorization_from_the_signed_in_account(tmp_path):
    async def scenario():
        config_ = config()
        identity = (BINDING.harness_instance_id, BINDING.session_key)
        server = Server(MEMBER)
        server.owner_id = "account-a"
        server.signed_owner = "account-b"
        with open_store(tmp_path / "teamup.sock") as notices:
            scope = binding_scope(config_.server_url, BINDING)
            notices.retire_session(
                config_.server_url, identity, scope, "codex",
                {"member_id": MEMBER, "role_description": "Former member"},
            )
            coordinator = build_coordinator(config_, server, notices, None, None, {}, signed_in_console=True)
            await coordinator.verify_console_bindings()
            assert coordinator.console_retired_sessions() == []
            with pytest.raises(ClientError) as error:
                await coordinator.console_retired_history(coordinator._console_id(identity), after=0)
            assert error.value.code == "not_found"

            server.signed_owner = "account-a"
            coordinator = build_coordinator(config_, server, notices, None, None, {}, signed_in_console=True)
            await coordinator.verify_console_bindings()
            session_id = coordinator.console_retired_sessions()[0]["id"]
            assert (await coordinator.console_retired_history(session_id, after=0))["notifications"] == []
            # A workspace inventory grant cannot authorize a legacy history read after revocation.
            server.signed_owner = "account-b"
            with pytest.raises(ClientError) as denied:
                await coordinator.console_retired_history(session_id, after=0)
            assert denied.value.code == "not_found"

    asyncio.run(scenario())


def test_late_read_is_discarded_even_if_original_member_is_reconfirmed(tmp_path):
    class DeferredRead(Server):
        def __init__(self):
            super().__init__(MEMBER)
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def request(self, method, path, token, **kwargs):
            if path == "/rooms":
                self.started.set()
                await self.release.wait()
            return await super().request(method, path, token, **kwargs)

    async def scenario():
        server = DeferredRead()
        with open_store(tmp_path / "teamup.sock") as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            session_id = coordinator.console_sessions()[0].id
            read = asyncio.create_task(coordinator.execute(BINDING.binding_key, "list_rooms", {}))
            try:
                await asyncio.wait_for(server.started.wait(), 1)
                server.member_id = REPLACEMENT
                assert await coordinator.confirmed_binding(session_id) is None
                server.member_id = MEMBER
                assert await coordinator.confirmed_binding(session_id) is not None
            finally:
                server.release.set()
            with pytest.raises(ClientError) as error:
                await read
            assert error.value.code == "unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("revocation", ["identity_change", "owner_rejection"])
@pytest.mark.parametrize("dispatched", [False, True])
def test_binding_revocation_blocks_queued_work_even_after_reapproval(tmp_path, revocation, dispatched):
    async def scenario():
        path = tmp_path / "teamup.sock"
        server = Server(MEMBER)
        cfg = config()
        cfg.bindings = ()
        cfg.installs = (Install(BINDING.binding_key, BINDING.harness_instance_id),)
        identity = {
            "harness_instance_id": BINDING.harness_instance_id,
            "session_key": BINDING.session_key,
        }
        session_ref = {"id": BINDING.session_key, "kind": "codex"}
        with open_store(path) as notices, open_room_store(path) as store:
            notices.add_session(
                BINDING.harness_instance_id, BINDING.session_key, BINDING.member_token, "approved",
            )
            coordinator = build_coordinator(cfg, server, notices, None, None, {})
            service = RoomCommands(store, server.request, coordinator.binding_current)
            coordinator.set_room_commands(service)
            sync = RoomSync(store, coordinator.confirmed_binding, coordinator.binding_current)
            coordinator.set_room_invalidator(sync.invalidate)
            await coordinator.execute(BINDING.binding_key, "register", PARAMS, session_ref)
            session_id = coordinator.console_sessions()[0].id
            bound = await coordinator.confirmed_binding(session_id)
            assert bound is not None
            actor = (bound.server_profile, bound.account_id, bound.member_id)
            room = "00000000-0000-4000-8000-000000000003"
            scope = CommandScope(*actor, room)
            view = RoomScope(actor[0], server.generation, *actor[1:], room, "membership")
            store.begin(view)
            request = {
                "kind": "send_message", "operation_id": "operation", "parameters": {"text": "private"},
            }
            command = store.stage_command(
                scope, server.generation, "membership", "message-key", "intent", request,
            )
            assert command is not None
            if dispatched:
                assert store.mark_command_dispatch(command)

            if revocation == "owner_rejection":
                for state in ("rejected", "approved"):
                    await coordinator.execute(owner_key(cfg), "decide_session", {**identity, "state": state})
                    reader = ConsoleReader(coordinator.console_sessions, server.request, coordinator)
                    saved = {"sessions": [{"id": session_id, "state": "ready", "member_id": MEMBER}]}
                    assert reader.workspace_has_denied_binding(saved) is (state == "rejected")
            else:
                server.member_id = REPLACEMENT
                assert await coordinator.confirmed_binding(session_id) is None
                server.member_id = MEMBER

            assert await coordinator.confirmed_binding(session_id) is not None
            assert not coordinator.binding_current(bound)
            assert store.load(view) is None
            saved = store.find_command(scope, "send_message", "message-key", "intent")
            assert saved is not None and saved.blocked and saved.request is None
            assert saved.attempts == (2 if dispatched else 0) and saved.receipt is None  # the block counts as a try
            assert store.reconnect_queue(scope, 10) == []

    asyncio.run(scenario())


def test_owner_decisions_apply_in_the_order_received_except_behind_a_retirement_check(tmp_path):
    """mcp-client-v1.md#session-attachment, Rejection, Decisions (#657)."""

    async def scenario():
        server = Server(MEMBER)
        cfg = config()
        cfg.bindings = ()
        cfg.installs = (Install(BINDING.binding_key, BINDING.harness_instance_id),)
        identity = (BINDING.harness_instance_id, BINDING.session_key)
        params = {"harness_instance_id": identity[0], "session_key": identity[1]}

        def decide(state):
            return asyncio.ensure_future(
                coordinator.execute(owner_key(cfg), "decide_session", {**params, "state": state})
            )

        with open_store(tmp_path / "teamup.sock") as notices:
            notices.add_session(*identity, BINDING.member_token, "approved")
            coordinator = build_coordinator(cfg, server, notices, None, None, {})
            await coordinator.execute(
                BINDING.binding_key, "register", PARAMS, {"id": identity[1], "kind": "codex"}
            )
            # Received together, in this order, and none waits for the Server.
            calls = len(server.calls)
            states = ["rejected", "approved", "rejected", "rejected", "approved", "rejected", "approved"]
            answers = await asyncio.gather(*[decide(state) for state in states])
            assert [answer["state"] for answer in answers] == states
            assert notices.session(*identity)["state"] == "approved"
            assert len(server.calls) == calls

            # A session awaiting its retirement's confirmation: the Server is asked
            # first, and while it confirms nothing the decision is refused.
            coordinator.bindings.sessions[identity].retirement_generation = server.generation
            for state in ("rejected", "approved"):
                with pytest.raises(ClientError) as refused:
                    await decide(state)
                assert refused.value.code == "retirement_pending"
            assert notices.session(*identity)["state"] == "approved"
            assert len(server.calls) > calls

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["not_registered", "unavailable"])
def test_automatic_binding_backoff_preserves_explicit_registration(tmp_path, monkeypatch, code):
    async def scenario():
        attempts = []
        waiting = asyncio.Event()
        streaming = asyncio.Event()
        real_timeout = asyncio.timeout

        class DelayedServer(Server):
            reject = True

            async def request(self, method, path, token, **kwargs):
                if path == "/members/me" and self.reject:
                    raise ClientError(code, "Member check failed")
                return await super().request(method, path, token, **kwargs)

            @asynccontextmanager
            async def events(self, token):
                streaming.set()
                await asyncio.Future()
                yield

        server = DelayedServer(MEMBER)
        with open_store(tmp_path / "teamup.sock") as notices:
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            session = coordinator._sessions[BINDING.harness_instance_id, BINDING.session_key]

            @asynccontextmanager
            async def observe_timeout(seconds):
                if asyncio.current_task() is watcher:
                    attempts.append(seconds)
                    if len(attempts) < 7:
                        raise TimeoutError
                    waiting.set()
                async with real_timeout(seconds):
                    yield

            monkeypatch.setattr(asyncio, "timeout", observe_timeout)
            watcher = asyncio.create_task(coordinator._watch(BINDING, session))
            try:
                await asyncio.wait_for(waiting.wait(), 1)
                if code == "not_registered":
                    assert attempts[0] == 5
                    assert all(40 <= delay <= 60 for delay in attempts[-2:])
                else:
                    assert attempts == [0.25, 0.5, 1, 2, 4, 5, 5]
                server.reject = False
                assert (await coordinator.execute(BINDING.binding_key, "register", PARAMS))[
                    "member_id"
                ] == MEMBER
                await asyncio.wait_for(streaming.wait(), 1)
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    asyncio.run(scenario())


def test_local_join_invalidates_the_console_inventory_revision(tmp_path):
    room_id = "00000000-0000-4000-8000-000000000010"

    class RoomServer(Server):
        async def request(self, method, path, token, **options):
            if path == f"/rooms/{room_id}/join":
                return {"room_id": room_id, "name": "Room"}
            return await super().request(method, path, token, **options)

    async def scenario():
        with open_store(tmp_path / "teamup.sock") as notices:
            coordinator = build_coordinator(config(), RoomServer(MEMBER), notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            before = coordinator.console_workspace_revision()
            await coordinator.execute(BINDING.binding_key, "join_room", {"room_id": room_id})
            assert coordinator.console_workspace_revision() != before

    asyncio.run(scenario())


@pytest.mark.parametrize("reconfirmed", [False, True])
@pytest.mark.parametrize("failure", ["unavailable", "transport"])
@pytest.mark.parametrize("owner_id", [None, "stable-account"])
def test_console_reads_remain_retryable_across_member_verification_failure(
    tmp_path, failure, reconfirmed, owner_id,
):
    room = "00000000-0000-4000-8000-000000000003"

    class DelayedServer(Server):
        failing = False

        def __init__(self):
            super().__init__(MEMBER)
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.tasks_started = asyncio.Event()

        async def request(self, method, path, token, **kwargs):
            if path == "/members/me" and self.failing:
                if failure == "transport":
                    raise OSError("Connection lost")
                raise ClientError("unavailable", "Verification timed out")
            if path == f"/rooms/{room}/tasks":
                self.tasks_started.set()
                await self.release.wait()
                return {"tasks": [], "next_after": None}
            if path == "/rooms":
                self.started.set()
                await self.release.wait()
            return await super().request(method, path, token, **kwargs)

    async def scenario():
        path = tmp_path / "teamup.sock"
        server = DelayedServer()
        server.owner_id = owner_id
        with open_store(path) as notices, open_room_store(path) as store:
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            sync = RoomSync(store, coordinator.confirmed_binding, coordinator.binding_current)
            coordinator.set_room_invalidator(sync.invalidate)
            reader = ConsoleReader(coordinator.console_sessions, server.request, coordinator, room_sync=sync)
            session = coordinator.console_sessions()[0]
            pending = asyncio.create_task(reader.room(session.id, room))
            pending_tasks = asyncio.create_task(reader.tasks(room, "open", 0))
            try:
                await asyncio.wait_for(server.started.wait(), 1)
                await asyncio.wait_for(server.tasks_started.wait(), 1)
                server.failing = True
                assert await reader.room(session.id, room) == {"state": "unavailable"}
                assert coordinator.console_sessions() == ()
                assert await reader.room(session.id, room) == {"state": "unavailable"}
                assert await reader.room_members(session.id, room) == {"state": "unavailable", "members": []}
                assert await reader.room_board(session.id, room) == {"state": "unavailable"}
                assert await reader.tasks(room, "open", 0) == {
                    "state": "unavailable", "tasks": [], "next_after": None, "next_before": None,
                }
                assert await reader.room("other-session", room) == {"state": "not_found"}
                if reconfirmed:
                    server.failing = False
                    assert await coordinator.confirmed_binding(session.id) is not None
                    assert reader.room_preview_binding_interrupted(session)
            finally:
                server.release.set()
                delayed, delayed_tasks = await asyncio.gather(pending, pending_tasks)
            assert delayed == {"state": "unavailable"}
            assert delayed_tasks == {
                "state": "unavailable", "tasks": [], "next_after": None, "next_before": None,
            }
            server.failing = False
            if owner_id is None:
                server.member_id = REPLACEMENT
            else:
                server.owner_id = "replacement-account"
            assert await coordinator.confirmed_binding(session.id) is None
            assert await reader.room(session.id, room) == {"state": "not_found"}
            assert not reader.room_preview_binding_interrupted(session)

    asyncio.run(scenario())


def test_local_error_confirming_member_owner_suspends_console_reads(tmp_path, monkeypatch):
    import sqlite3

    def busy(*args):
        raise sqlite3.OperationalError("Database is busy")

    async def scenario():
        path = tmp_path / "teamup.sock"
        server = Server(MEMBER)
        with open_store(path) as notices, open_room_store(path) as store:
            coordinator = build_coordinator(config(), server, notices, None, None, {})
            await coordinator.execute(BINDING.binding_key, "register", PARAMS)
            session = coordinator.console_sessions()[0]
            sync = RoomSync(store, coordinator.confirmed_binding, coordinator.binding_current)
            reader = ConsoleReader(coordinator.console_sessions, server.request, coordinator, room_sync=sync)
            server.owner_id = "account"
            with monkeypatch.context() as patch:
                patch.setattr(notices, "confirm_binding_member", busy)
                result = await reader.room(session.id, "00000000-0000-4000-8000-000000000003")
            assert result == {"state": "unavailable"}
            assert coordinator.console_sessions() == ()
            assert reader.room_preview_binding_interrupted(session)
            binding = await coordinator.confirmed_binding(session.id)
            assert binding is not None and binding.account_id == "account"
            assert not reader.room_preview_binding_interrupted(session)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("member_errors", "task_errors", "expected", "workspace_waits", "first_reader_state"),
    [
        ((), (), "not_found", False, "not_found"),
        (("not_found",), (None,), "not_found", False, "not_found"),
        (("forbidden",), (None,), "not_found", False, "not_found"),
        (("unavailable",), (None,), "unavailable", True, "unavailable"),
        (("unavailable", "forbidden"), (None, None), "not_found", True, "unavailable"),
        (("forbidden", None), (None, "unavailable"), "not_found", False, "not_found"),
        (("unavailable", None), (None, "not_found"), "not_found", True, "unavailable"),
        ((None, None), ("unavailable", "forbidden"), "not_found", False, "unavailable"),
        ((None, None), ("not_registered", "unavailable"), "not_registered", False, "not_registered"),
        (("forbidden", None), (None, None), "ready", False, "ready"),
    ],
)
def test_task_page_requires_a_retryable_failure_from_every_unsuccessful_reader(
    tmp_path, member_errors, task_errors, expected, workspace_waits, first_reader_state,
):
    room = "00000000-0000-4000-8000-000000000003"

    task = {"task_id": "one", "version": 1, "task_number": 1}

    class MemberServer(Server):
        def __init__(self):
            super().__init__(MEMBER)
            self.failures = {}

        async def request(self, method, path, token, **kwargs):
            if code := self.failures.get((token, path)):
                raise ClientError(code, "Server rejected the read")
            if path == f"/rooms/{room}/tasks":
                return {"tasks": [task], "next_after": None}
            if path == "/room-directory":
                return {"rooms": [], "next_after": None}
            return await super().request(method, path, token, **kwargs)

    async def scenario():
        cfg = config()
        cfg.bindings = tuple(
            Binding(f"key-{i}", f"token-{i}", "codex@mac", f"session-{i}")
            for i in range(len(member_errors))
        )
        server = MemberServer()
        with open_store(tmp_path / "teamup.sock") as notices:
            coordinator = build_coordinator(cfg, server, notices, None, None, {})
            for binding in cfg.bindings:
                await coordinator.execute(binding.binding_key, "register", PARAMS)
            reader = ConsoleReader(coordinator.console_sessions, server.request, coordinator)
            sessions = coordinator.console_sessions()
            invalidated = []

            def observe_invalidation(identity, room, revoked):
                if revoked:
                    invalidated.append(identity)

            coordinator.watch_console_room_hints(observe_invalidation)
            for session, member_error, task_error in zip(
                sessions, member_errors, task_errors, strict=True,
            ):
                server.failures[session.token, f"/rooms/{room}/tasks"] = task_error
                if member_error:
                    server.failures[session.token, "/members/me"] = member_error
                    assert await coordinator.confirmed_binding(session.id) is None
            visible_tasks = []
            if expected == "ready":
                visible_tasks.append({**task, "task_number": "1", "visible_to": [sessions[-1].id]})
            expected_payload = (
                {
                    "state": expected,
                    "tasks": visible_tasks,
                    "next_after": None,
                    "next_before": None,
                    "total_count": len(visible_tasks),
                    "total_count_exact": True,
                    "freshness": "live",
                }
                if expected == "ready"
                else {"state": expected, "tasks": [], "next_after": None, "next_before": None}
            )
            assert await reader.tasks(room, "open", 0) == expected_payload
            first = frozenset(session.id for session in sessions[:1])
            for prior_readers, state in (
                (first, first_reader_state),
                (frozenset(session.id for session in sessions), expected),
                (frozenset(), "ready" if expected == "ready" else "not_found"),
                (first | {"removed-reader"},
                 first_reader_state if first_reader_state in {"ready", "not_registered"} else "not_found"),
            ):
                prior_payload = (
                    {
                        "state": state,
                        "tasks": visible_tasks,
                        "next_after": None,
                        "next_before": None,
                        "total_count": len(visible_tasks),
                        "total_count_exact": True,
                        "freshness": "live",
                    }
                    if state == "ready"
                    else {"state": state, "tasks": [], "next_after": None, "next_before": None}
                )
                assert await reader.tasks(room, "open", 0, prior_readers=prior_readers) == prior_payload
            assert coordinator.console_bindings_pending() is workspace_waits
            assert ("bindings_pending" in await reader.live_workspace()) is workspace_waits
            for session, member_error in zip(sessions, member_errors, strict=True):
                saved = {"sessions": [{"id": session.id, "state": "ready", "member_id": MEMBER}]}
                assert reader.workspace_has_denied_binding(saved) is (member_error in {"not_found", "forbidden"})
                if member_error is None:
                    saved["sessions"][0]["member_id"] = REPLACEMENT
                    assert reader.workspace_has_denied_binding(saved)
                saved["sessions"][0]["state"] = "unavailable"
                assert not reader.workspace_has_denied_binding(saved)
            unknown = {"sessions": [{"id": "unknown", "state": "ready", "member_id": MEMBER}]}
            assert not reader.workspace_has_denied_binding(unknown)
            legacy = ConsoleReader(lambda: (), server.request)
            assert not legacy.workspace_has_denied_binding(unknown)
            if member_errors == ("forbidden",):
                session_id = sessions[0].id
                assert invalidated == [session_id]
                server.failures["token-0", "/members/me"] = "unavailable"
                assert await coordinator.confirmed_binding(session_id) is None
                assert (await reader.tasks(room, "open", 0))["state"] == "not_found"
                assert not coordinator.console_bindings_pending()

    asyncio.run(scenario())


def test_reconfirmed_room_reader_can_retry_after_an_outsiders_inflight_task_read():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        sessions = [ConsoleSession("outsider", "codex", "Other room", "other-token")]

        async def read(method, path, token, *, query):
            assert token == "other-token"
            started.set()
            await release.wait()
            raise ClientError("not_found", "Not a room member")

        reader = ConsoleReader(lambda: tuple(sessions), read)
        result = asyncio.create_task(reader.tasks(
            "room", "open", 0, prior_readers=frozenset({"prior-reader"}),
        ))
        await asyncio.wait_for(started.wait(), 1)
        sessions.append(ConsoleSession("prior-reader", "codex", "Reconnected", "member-token"))
        release.set()
        assert await result == {
            "state": "unavailable", "tasks": [], "next_after": None, "next_before": None,
        }

    asyncio.run(scenario())


@pytest.mark.parametrize("lost_receipt", [False, True])
def test_remote_transfer_resolves_pending_self_retirement_without_archiving(tmp_path, lost_receipt):
    class TransferServer(Server):
        transferred = False
        retirement_writes = 0

        async def request(self, method, path, token, **kwargs):
            if path == "/members/me/retire":
                assert kwargs["body"] == {
                    "expected_member_id": MEMBER, "server_generation": self.generation,
                }
                self.retirement_writes += 1
                self.transferred = True
                code = "unavailable" if lost_receipt else "not_registered"
                raise ClientError(code, "Retirement has no usable receipt")
            if self.transferred and path in {"/members/me", "/members/me/retirement"}:
                raise ClientError("not_registered", "The session token was displaced")
            if self.transferred and path == "/members/me/displacement":
                assert token == BINDING.member_token
                return {
                    "kind": "displaced", "member_id": MEMBER, "binding_epoch": 2,
                    "name": "Lead", "displaced_by_harness": "claude",
                    "displaced_by_session_key": "new-session",
                }
            if path == "/account/members":
                return {"members": [{"member_id": MEMBER}]}
            return await super().request(method, path, token, **kwargs)

    async def run():
        server = TransferServer(MEMBER)
        socket = tmp_path / "client.sock"
        output = SimpleNamespace(emit=lambda notice: None)
        with open_store(socket) as notices:
            client = build_coordinator(config(), server, notices, output, None, {})
            await client.execute(BINDING.binding_key, "register", PARAMS)
            with pytest.raises(ClientError) as error:
                await client.execute(BINDING.binding_key, "retire_identity", {})
            assert error.value.code == ("unavailable" if lost_receipt else "binding_displaced")
        with open_store(socket) as notices:
            client = build_coordinator(config(), server, notices, output, None, {})
            status = await client.execute(BINDING.binding_key, "binding_status", {})
            assert status["state"] == "displaced"
            assert status["displaced_by"]["displaced_by_session_key"] == "new-session"
            assert client.console_retired_sessions() == []
            with pytest.raises(ClientError) as error:
                await client.execute(BINDING.binding_key, "retire_identity", {})
            assert error.value.code == "binding_displaced"
            assert server.retirement_writes == 1
    asyncio.run(run())


@pytest.mark.parametrize("query", [
    {"conversation": MEMBER}, {"kind": "room"}, {"before": 3},
    {"kind": "other", "conversation": MEMBER},
    {"kind": "room", "conversation": "../private"},
    {"kind": "dm", "conversation": MEMBER, "before": 0},
    {"after": 0, "kind": "room", "conversation": MEMBER},
])
def test_retired_history_rejects_invalid_selector_before_reading(tmp_path, query):
    async def run():
        cfg = config()
        server = Server(MEMBER)
        identity = BINDING.harness_instance_id, BINDING.session_key
        with open_store(tmp_path / "client.sock") as notices:
            notices.retire_session(
                cfg.server_url, identity, binding_scope(cfg.server_url, BINDING), "codex",
                {"member_id": MEMBER, "role_description": "Former member"},
            )
            client = build_coordinator(cfg, server, notices, None, None, {})
            with pytest.raises(ClientError) as invalid:
                await client.console_retired_history(client._console_id(identity), **query)
            assert invalid.value.code == "invalid_request"
            assert server.calls == []
    asyncio.run(run())
