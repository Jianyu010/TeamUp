"""The approved Client keeps credentials and ownership across interrupted handoffs."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from teamup_client import _upstream
from teamup_client._bindings import BindingManager
from teamup_client._config import Binding, Install
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError

MEMBER = str(uuid4())
SESSION = str(uuid4())
INSTALL = Install("installer", "codex-mac", auto_approve=True)
ACCOUNT = "account-bearer"


class BindingServer:
    supports_displacement = True

    def __init__(self):
        self.member_id = MEMBER
        self.active = None
        self.epoch = 1
        self.wake = True
        self.lost_reply = False
        self.cooldown = False
        self.posts = []
        self.previous = {}

    async def request(self, method, path, token, *, body=None, query=None, **kwargs):
        if method == "POST":
            self.posts.append((path, token, body))
        if path == "/members/me":
            if token != self.active:
                raise ClientError("not_registered", "not current")
            return {
                "member_id": self.member_id,
                "owner_id": "owner",
                "name": "Lead",
                "role_description": "Lead",
                "binding_epoch": self.epoch,
                "binding_pinned": False,
                "wake_connected": self.wake,
            }
        if path == "/invitations":
            assert method == "GET" and token is not None and token == self.active
            return {"invitations": []}
        if path == "/members/me/displacement":
            if token not in self.previous:
                raise ClientError("not_found", "unknown")
            return self.previous[token]
        if path == "/account/members":
            assert token == ACCOUNT
            return {"members": []}
        if path in {
            f"/members/{self.member_id}/bind",
            f"/account/members/{self.member_id}/bind",
        }:
            assert token == ACCOUNT and kwargs["member_auth"] is False
            if self.active != body["member_token"]:
                self.epoch += 1
            self.wake = body["connect_wake"]
            self.active = body["member_token"]
            result = {
                "member_id": self.member_id,
                "binding_epoch": self.epoch,
                "wake_connected": self.wake,
                "displaced": False,
            }
            if self.lost_reply:
                self.lost_reply = False
                raise ClientError("unavailable", "lost receipt")
            return result
        if path == "/members/me/release":
            assert token == ACCOUNT and body == {"member_token": self.active}
            if self.cooldown:
                raise ClientError("binding_cooldown", "wait")
            self.epoch += 1
            self.previous[self.active] = {
                "kind": "released",
                "member_id": self.member_id,
                "binding_epoch": self.epoch,
            }
            self.active = None
            return {
                "released": True,
                "member_id": self.member_id,
                "binding_epoch": self.epoch,
            }
        if path == "/members/me/wake":
            assert token == self.active
            self.wake = body["connected"]
            return {
                "member_id": self.member_id,
                "binding_epoch": self.epoch,
                "wake_connected": self.wake,
            }
        raise AssertionError((method, path))


async def not_retired(session):
    return False


def setup(store, upstream, *, legacy=False, static=(), install=INSTALL):
    config = SimpleNamespace(
        server_url="https://example.invalid",
        account_token=None if legacy else ACCOUNT,
        enrollment_key="legacy" if legacy else None,
        bindings=static,
        installs=(install,),
    )
    manager = BindingManager(config, upstream, store, None, {"codex": object()})
    manager.set_lifecycle_callbacks(
        start_session=lambda s: None,
        stop_session=lambda s: None,
        invalidate_binding=lambda s: None,
        invalidate_rooms=lambda s, r: None,
        sync_retirement=not_retired,
    )
    return manager


async def caller(manager):
    identity = (INSTALL.harness_instance_id, SESSION)
    return await manager.resolve(identity, INSTALL, {"kind": "codex", "id": SESSION})


@pytest.mark.parametrize("prior", ["unenrolled", "released", "displaced"])
def test_lost_bind_receipt_recovers_same_credential_on_restart_without_stealing(
    tmp_path, prior
):
    async def exercise():
        server = BindingServer()
        socket = tmp_path / "client.sock"
        with open_store(socket) as store:
            manager = setup(store, server)
            session = await caller(manager)
            if prior != "unenrolled":
                await manager.connect_binding(session, MEMBER, not_retired)
                if prior == "released":
                    await manager.release_binding(session, not_retired)
                else:
                    server.epoch += 1
                    server.previous[server.active] = {
                        "kind": "displaced",
                        "member_id": MEMBER,
                        "binding_epoch": server.epoch,
                        "displaced_by_harness": "claude",
                        "displaced_by_session_key": "successor",
                    }
                    server.active = "other-member-token"
                    displaced = await manager.binding_status(session, not_retired)
                    assert displaced["state"] == "displaced"
                    assert "Do NOT reconnect" in displaced["displaced_by"]["message"]
            server.lost_reply = True
            with pytest.raises(ClientError, match="lost receipt"):
                await manager.connect_binding(session, MEMBER, not_retired, force=True)
            committed_token = server.active
            attempts = len(server.posts)
        with open_store(socket) as store:
            manager = setup(store, server)
            session = await caller(manager)
            transitions = []
            manager.subscribe_transitions(transitions.append)
            status = await manager.binding_status(session, not_retired)
            assert status["bound_member"]["member_id"] == MEMBER
            assert status["pending_invitations"] == 0
            assert manager.wake_target(session.identity).member_token == committed_token
            assert [e.kind for e in transitions][-1] == "verified"
            assert len(server.posts) == attempts

    asyncio.run(exercise())


def test_cooldown_rejection_resumes_verified_session_and_release_requires_account(
    tmp_path,
):
    async def exercise():
        server = BindingServer()
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            await manager.connect_binding(session, MEMBER, not_retired)
            events = []
            manager.subscribe_transitions(events.append)
            server.cooldown = True
            with pytest.raises(ClientError) as error:
                await manager.release_binding(session, not_retired)
            assert error.value.code == "binding_cooldown"
            assert [t.kind for t in events] == ["hold", "verified"]
            assert session.identity_ready.is_set()
            server.cooldown = False
            receipt = await manager.release_binding(session, not_retired)
            assert receipt["released"] and session.unbound
            with pytest.raises(ClientError) as error:
                await manager.register(
                    session, {"name": "Codex", "description": "neutral"}, passive=True
                )
            assert error.value.code == "binding_unbound"
            assert len(server.posts) == 3
            legacy = setup(store, server, legacy=True)
            with pytest.raises(ClientError) as error:
                await legacy.connect_binding(await caller(legacy), MEMBER, not_retired)
            assert error.value.code == "unauthorized"

    asyncio.run(exercise())


def test_idempotent_reconnect_preserves_live_watchers_and_authorization_revision(
    tmp_path,
):
    async def exercise():
        server = BindingServer()
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            await manager.connect_binding(session, MEMBER, not_retired)
            captured = session.binding
            revision = session.revision
            await manager.connect_binding(session, MEMBER, not_retired)
            assert session.binding is captured
            assert session.revision == revision

    asyncio.run(exercise())


def test_existing_member_keeps_its_inbox_and_wake_grants_when_session_changes_roles(
    tmp_path,
):
    async def exercise():
        server = BindingServer()
        room = str(uuid4())
        sender = str(uuid4())
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            await manager.connect_binding(session, MEMBER, not_retired)
            former_scope = session.scope
            notice = {
                "event_id": 1,
                "room_id": room,
                "sender_member_id": sender,
                "message_id": 2,
            }
            store.record(former_scope, notice)
            manager.set_wake_permissions(session.identity, [room], [sender])
            await manager.release_binding(session, not_retired)
            server.member_id = str(uuid4())
            await manager.connect_binding(session, server.member_id, not_retired)
            assert session.scope != former_scope
            assert store.page(session.scope, 0, 50) == []
            # The narrow grant stays with the former member; the new one uses the default.
            assert store.wake(
                *session.identity, server_url=manager.state_profile, member_id=server.member_id
            ) is None
            await manager.release_binding(session, not_retired)
            server.member_id = MEMBER
            other = await manager.resolve(
                (INSTALL.harness_instance_id, "second"),
                INSTALL,
                {"kind": "codex", "id": "second"},
            )
            await manager.connect_binding(other, MEMBER, not_retired)
            assert other.scope == former_scope
            assert [x["message_id"] for x in store.page(other.scope, 0, 50)] == [2]
            assert manager.wake_allowed(other.identity, notice)

    asyncio.run(exercise())


def test_pending_retirement_is_cleared_only_with_a_confirmed_transfer(tmp_path):
    async def exercise():
        server = BindingServer()
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            await manager.connect_binding(session, MEMBER, not_retired)
            manager.begin_retirement(session, "generation")
            assert await manager.reconcile_displacement(session) is None
            assert session.retirement_generation == "generation"
            old_token, scope = session.binding.member_token, session.scope
            server.previous[old_token] = {
                "kind": "displaced",
                "member_id": MEMBER,
                "binding_epoch": server.epoch + 1,
                "displaced_by_harness": "claude",
                "displaced_by_session_key": "new-session",
            }
            server.active = "another-token"
            outcome = await manager.reconcile_displacement(session)
            assert outcome.code == "binding_displaced"
            assert not manager.suspended(session)
            assert store.binding_member(scope) == (MEMBER, "owner", None)
            assert session.displaced_info["displaced_by_session_key"] == "new-session"

    asyncio.run(exercise())


def test_lost_success_followed_by_displacement_never_replays_force(tmp_path):
    async def exercise():
        server = BindingServer()
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            server.lost_reply = True
            with pytest.raises(ClientError, match="lost receipt"):
                await manager.connect_binding(session, MEMBER, not_retired, force=True)
            server.previous[server.active] = {
                "member_id": MEMBER,
                "kind": "displaced",
                "binding_epoch": server.epoch + 1,
                "displaced_by_harness": "other",
                "displaced_by_session_key": "new-session",
            }
            server.active = "successor"
            with pytest.raises(ClientError) as error:
                await manager.connect_binding(session, MEMBER, not_retired, force=True)
            assert error.value.code == "binding_displaced"
            assert len(server.posts) == 1
            assert server.active == "successor"

    asyncio.run(exercise())


def test_replacing_the_configured_static_credential_cannot_restore_another_members_token(
    tmp_path,
):
    async def exercise():
        socket = tmp_path / "client.sock"
        original = Binding(
            "local", "original-static-token", "codex", "stable", harness="codex"
        )
        replacement = Binding(
            "local", "replacement-static-token", "codex", "stable", harness="codex"
        )
        server = BindingServer()
        with open_store(socket) as store:
            manager = setup(store, server, static=(original,))
            session = manager.sessions[("codex", "stable")]
            await manager.connect_binding(session, MEMBER, not_retired, owner=True)
            saved_token = session.binding.member_token
        with open_store(socket) as store:
            same = setup(store, server, static=(original,))
            assert (
                same.sessions[("codex", "stable")].binding.member_token == saved_token
            )
            changed = setup(store, server, static=(replacement,))
            assert (
                changed.sessions[("codex", "stable")].binding.member_token
                == replacement.member_token
            )

    asyncio.run(exercise())


def test_verified_transfer_can_recover_role_after_old_install_was_removed(tmp_path):
    async def exercise():
        server = BindingServer()
        socket = tmp_path / "client.sock"
        with open_store(socket) as store:
            first = setup(store, server)
            old = await caller(first)
            await first.connect_binding(old, MEMBER, not_retired)
            first.begin_retirement(old, "previous-server-generation")
        with open_store(socket) as store:
            install = Install("new-install", "claude", auto_approve=True)
            second = setup(store, server, install=install)
            session = await second.resolve(
                ("claude", "new-session"),
                install,
                {"id": "new-session", "kind": "claude-code"},
            )
            assert old.identity not in second.sessions
            receipt = await second.connect_binding(
                session, MEMBER, not_retired, force=True
            )
            assert receipt["member_id"] == MEMBER
            assert store.binding_member(session.scope) == (MEMBER, "owner", None)

    asyncio.run(exercise())


@pytest.mark.parametrize("member_valid", [True, False])
def test_binding_status_survives_expired_account_token(tmp_path, member_valid):
    class ExpiredAccountServer(BindingServer):
        async def request(self, method, path, token, **kwargs):
            if path == "/account/members":
                assert token == ACCOUNT and kwargs["member_auth"] is False
                raise ClientError("unauthorized", "Account session expired")
            return await super().request(method, path, token, **kwargs)

    async def exercise():
        server = ExpiredAccountServer()
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            if member_valid:
                server.active = session.binding.member_token
            status = await manager.binding_status(session, not_retired)
            assert status["state"] == ("bound" if member_valid else "unbound")
            assert status["account_members"] == []
            assert status["account_members_status"] == "sign_in_required"
            if member_valid:
                assert status["bound_member"]["member_id"] == MEMBER
            else:
                assert status["bound_member"] is None

    asyncio.run(exercise())


def test_a_check_that_waits_too_long_in_the_client_keeps_the_binding(tmp_path, monkeypatch):
    """A full request pool must not suspend the session, as commands in progress would fail."""

    async def exercise():
        server, release = BindingServer(), asyncio.Event()
        started, reachable = 0, True

        async def answer(request):
            nonlocal started
            if not reachable:
                raise httpx.ConnectError("refused")
            started += 1
            await release.wait()
            return httpx.Response(200, json={"ok": True})

        http = httpx.AsyncClient(
            base_url="https://teamup.example.test", transport=httpx.MockTransport(answer)
        )
        with open_store(tmp_path / "client.sock") as store:
            manager = setup(store, server)
            session = await caller(manager)
            await manager.connect_binding(session, MEMBER, not_retired)
            assert session.identity_ready.is_set()
            revision = session.revision
            busy = _upstream.Upstream([http], http)
            manager._upstream = busy
            async with http, asyncio.TaskGroup() as group:
                for _ in range(_upstream.POOL_REQUESTS):
                    group.create_task(busy.request("GET", "/rooms", "another-session"))
                async with asyncio.timeout(20):
                    while started < _upstream.POOL_REQUESTS:
                        await asyncio.sleep(0.01)
                monkeypatch.setattr(_upstream, "POOL_WAIT_SECONDS", 0.01)
                with pytest.raises(ClientError) as waited:
                    await manager.verify_member(session, not_retired)
                # An OSError such as TimeoutError would suspend the binding in verify_member.
                assert type(waited.value) is _upstream.NoTurn
                assert waited.value.code == "unavailable"
                assert session.revision == revision and session.identity_ready.is_set()
                manager.require_binding(session, revision)  # Commands in progress go on.
                release.set()

            # A check that can't reach the Server still suspends the binding.
            reachable = False
            http = httpx.AsyncClient(
                base_url="https://teamup.example.test", transport=httpx.MockTransport(answer)
            )
            async with http:
                manager._upstream = _upstream.Upstream([http], http)
                with pytest.raises(ClientError):
                    await manager.verify_member(session, not_retired)
            assert session.revision != revision and not session.identity_ready.is_set()

    asyncio.run(exercise())
