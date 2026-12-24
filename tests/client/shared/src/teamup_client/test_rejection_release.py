"""A rejected session's member binding is released on the Server, or stays owed (#657)."""

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client import _bindings
from teamup_client._bindings import BindingManager
from teamup_client._config import Install
from teamup_client._notices import NoticeStore, open_store
from teamup_client.ipc import ClientError

MEMBER = str(uuid4())
SESSION = str(uuid4())
INSTALL = Install("installer", "codex-mac", auto_approve=True)
IDENTITY = (INSTALL.harness_instance_id, SESSION)
ACCOUNT = "account-bearer"
SERVER = "https://example.invalid"


class ReleaseServer:
    """The three Server routes a rejection uses, with the Server's own answers."""

    def __init__(self):
        self.bound = {}  # member token -> member ID
        self.epoch = 1
        self.fail = {}  # route -> error code, raised until removed
        self.account_enabled = True
        self.requests = []
        self.release_started = asyncio.Event()
        self.release_gate = asyncio.Event()
        self.release_gate.set()

    async def request(self, method, path, token, *, body=None, query=None, **kwargs):
        self.requests.append((method, path))
        if path == "/auth/capabilities":
            assert token == ACCOUNT and kwargs["member_auth"] is False
            if not self.account_enabled:
                raise ClientError("unauthorized", "account disabled")
            return {"owner_id": "owner"}
        if path == "/members/me":
            if code := self.fail.get("read"):
                raise ClientError(code, code)
            # A disabled account's members are refused exactly like an unknown credential.
            if token not in self.bound or not self.account_enabled:
                raise ClientError("not_registered", "not current")
            return {"member_id": self.bound[token], "binding_epoch": self.epoch}
        if path == f"/account/members/{MEMBER}/release":
            assert method == "POST" and token == ACCOUNT and kwargs["member_auth"] is False
            assert body["owner_override"] is False
            self.release_started.set()
            await self.release_gate.wait()
            if code := self.fail.get("release"):
                raise ClientError(code, code)
            if body["binding_epoch"] != self.epoch:
                raise ClientError("binding_changed", "epoch")
            if MEMBER not in self.bound.values():
                raise ClientError("binding_unbound", "unbound")
            self.bound = {t: m for t, m in self.bound.items() if m != MEMBER}
            self.epoch += 1
            return {"member_id": MEMBER, "released": True, "binding_epoch": self.epoch}
        raise AssertionError((method, path))


def manager_for(store, server, *, legacy=False, auto_approve=True):
    install = Install("installer", "codex-mac", auto_approve=auto_approve)
    config = SimpleNamespace(
        server_url=SERVER,
        account_token=None if legacy else ACCOUNT,
        enrollment_key="legacy" if legacy else None,
        bindings=(),
        installs=(install,),
    )
    class Notifier:
        async def show(self, *args):
            pass

    manager = BindingManager(config, server, store, Notifier(), {"codex": object()})
    manager.stopped = []
    manager.set_lifecycle_callbacks(
        start_session=lambda s: None,
        stop_session=manager.stopped.append,
        invalidate_binding=lambda s: None,
        invalidate_rooms=lambda s, r: None,
    )
    return manager, install


async def resolve(manager, install):
    return await manager.resolve(IDENTITY, install, {"kind": "codex", "id": SESSION})


async def enrolled(manager, install, server):
    session = await resolve(manager, install)
    server.bound[session.binding.member_token] = MEMBER
    return session


def owing(store):
    return [(r["harness_instance_id"], r["session_key"]) for r in store.sessions_owing_release()]


def run(scenario, tmp_path):
    async def body():
        with open_store(tmp_path / "client.sock") as store:
            await scenario(store)

    asyncio.run(asyncio.wait_for(body(), 20))


def test_rejection_releases_the_binding_the_session_credential_holds(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        transitions = []
        manager.subscribe_transitions(transitions.append)

        result = await manager.decide_session(IDENTITY, "rejected")

        assert result == {"state": "rejected", "server_release": "released"}
        assert server.bound == {} and server.epoch == 2
        assert manager.stopped == [session] and IDENTITY not in manager.sessions
        assert owing(store) == []
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["binding_epoch"]) == ("unbound", MEMBER, 2)
        assert [(t.kind, t.member_id, t.binding_epoch) for t in transitions] == [("released", MEMBER, 2)]
        with pytest.raises(ClientError) as declined:
            await resolve(manager, install)
        assert declined.value.code == "unauthorized"
        # Approving again restores the local approval, never the released member.
        assert await manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        assert manager.sessions[IDENTITY].unbound and manager.sessions[IDENTITY].member_id is None
        assert server.bound == {}

    run(scenario, tmp_path)


@pytest.mark.parametrize(
    "obstacle",
    [
        "server_unreachable",
        "release_outcome_unknown",
        "binding_cooldown",
        "binding_changed",
        "member_of_another_account",
        "account_disabled",
        "legacy_enrollment_key",
    ],
)
def test_a_release_that_cannot_be_made_stays_owed_and_never_delays_the_rejection(
    tmp_path, obstacle
):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server, legacy=obstacle == "legacy_enrollment_key")
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        if obstacle == "account_disabled":
            server.account_enabled = False
        else:
            server.fail = {
                "server_unreachable": {"read": "unavailable"},
                "release_outcome_unknown": {"release": "unavailable"},
                "binding_cooldown": {"release": "binding_cooldown"},
                "binding_changed": {"release": "binding_changed"},
                "member_of_another_account": {"release": "not_found"},
            }.get(obstacle, {})

        result = await manager.decide_session(IDENTITY, "rejected")

        assert result == {"state": "rejected", "server_release": "pending"}
        # The Server still holds the binding, and the Client says so instead of hiding it.
        assert server.bound == {token: MEMBER}
        assert owing(store) == [IDENTITY]
        assert store.session_member_binding(SERVER, IDENTITY) is None
        # The local half is complete all the same.
        assert IDENTITY not in manager.sessions and manager.stopped == [session]
        with pytest.raises(ClientError) as declined:
            await resolve(manager, install)
        assert declined.value.code == "unauthorized"

        # An approval cancels the owed release and the session resumes its member.
        assert await manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        assert owing(store) == []
        resumed = manager.sessions[IDENTITY]
        assert not resumed.unbound and resumed.binding.member_token == token
        server.fail, server.account_enabled = {}, True
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {token: MEMBER}

    run(scenario, tmp_path)


def test_a_session_that_never_enrolled_owes_nothing_and_can_still_be_approved(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server, auto_approve=False)
        with pytest.raises(ClientError) as pending:
            await resolve(manager, install)
        assert pending.value.code == "session_pending"

        result = await manager.decide_session(IDENTITY, "rejected")

        assert result == {"state": "rejected", "server_release": "none"}
        assert owing(store) == [] and ("POST", f"/account/members/{MEMBER}/release") not in server.requests
        assert store.session_member_binding(SERVER, IDENTITY) is None
        await manager.decide_session(IDENTITY, "approved")
        session = await resolve(manager, install)
        assert not session.unbound  # It may still enroll its first member.

    run(scenario, tmp_path)


def test_an_approval_waits_for_a_release_that_is_in_flight(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        server.release_gate.clear()

        rejecting = asyncio.create_task(manager.decide_session(IDENTITY, "rejected"))
        await server.release_started.wait()
        # The rejection is already in force while the Server still works on the release.
        assert store.session(*IDENTITY)["state"] == "rejected"
        assert IDENTITY not in manager.sessions
        approving = asyncio.create_task(manager.decide_session(IDENTITY, "approved"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not approving.done() and store.session(*IDENTITY)["state"] == "rejected"

        server.release_gate.set()
        assert await rejecting == {"state": "rejected", "server_release": "released"}
        assert await approving == {"state": "approved"}
        # The approved session is what the Server left: unbound, never bound by a stale record.
        assert manager.sessions[IDENTITY].unbound and server.bound == {}
        assert owing(store) == []

    run(scenario, tmp_path)


def test_an_owed_release_is_retried_and_survives_a_client_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)
    server = ReleaseServer()

    async def reject_offline(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        server.fail = {"read": "unavailable"}
        assert (await manager.decide_session(IDENTITY, "rejected"))["server_release"] == "pending"

    async def restarted(store):
        manager, install = manager_for(store, server)
        assert IDENTITY not in manager.sessions and owing(store) == [IDENTITY]
        retry = asyncio.create_task(manager.release_rejected_sessions())
        try:
            while server.requests.count(("GET", "/members/me")) < 4:
                await asyncio.sleep(0.005)
            assert owing(store) == [IDENTITY] and server.bound
            server.fail = {}
            while owing(store):
                await asyncio.sleep(0.005)
            assert server.bound == {} and server.epoch == 2
            assert store.session_member_binding(SERVER, IDENTITY)["state"] == "unbound"
            # Nothing is owed any more, so the loop stops asking the Server.
            await asyncio.sleep(0.1)
            settled = len(server.requests)
            await asyncio.sleep(0.1)
            assert len(server.requests) == settled
        finally:
            retry.cancel()
        with pytest.raises(ClientError) as declined:
            await resolve(manager, install)
        assert declined.value.code == "unauthorized"

    run(reject_offline, tmp_path)
    run(restarted, tmp_path)


def test_a_candidate_credential_left_by_an_interrupted_bind_is_released_too(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await resolve(manager, install)
        candidate = "candidate-member-token"
        # The bind request reached the Server, and its answer never reached the Client.
        store.start_bind(SERVER, IDENTITY, MEMBER, candidate)
        server.bound[candidate] = MEMBER

        result = await manager.decide_session(IDENTITY, "rejected")

        assert result == {"state": "rejected", "server_release": "released"}
        assert server.bound == {} and owing(store) == []
        assert store.pending_bind(SERVER, IDENTITY) is None
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_token"]) == ("unbound", candidate)

    run(scenario, tmp_path)


def test_sessions_an_older_client_rejected_owe_their_release_after_the_upgrade(tmp_path):
    path = tmp_path / "store.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            """CREATE TABLE sessions (
                harness_instance_id TEXT NOT NULL, session_key TEXT NOT NULL,
                member_token TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected')),
                harness TEXT, PRIMARY KEY (harness_instance_id, session_key)
            ) WITHOUT ROWID"""
        )
        db.executemany(
            "INSERT INTO sessions VALUES ('codex-mac', ?, ?, ?, 'codex')",
            [("old-rejected", "t1", "rejected"), ("old-approved", "t2", "approved"),
             ("old-pending", "t3", "pending")],
        )
        db.commit()
    for _ in range(2):  # The upgrade records the debt once and reopening changes nothing.
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            assert owing(store) == [("codex-mac", "old-rejected")]
    with closing(sqlite3.connect(path)) as db:
        store = NoticeStore(db)
        assert store.settle_session_release(SERVER, ("codex-mac", "old-rejected"), "t1")
    with closing(sqlite3.connect(path)) as db:
        assert owing(NoticeStore(db)) == []
