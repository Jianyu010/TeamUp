"""A rejected session's member binding is released on the Server, or stays owed (#657)."""

import asyncio
import random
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
    """The Server routes a rejection and its reconciliation use, with the Server's own answers."""

    def __init__(self):
        self.listed = []  # What the account sees of its members' bindings.
        self.bound = {}  # member token -> member ID
        self.epochs = {}  # member ID -> binding epoch, 1 when absent
        self.fail = {}  # route -> error code, raised until removed
        self.account_enabled = True
        self.requests = []
        self.releases = []  # (member ID, body) of every release request
        self.after_read = None
        self.unreachable = set()  # credentials whose read gets no answer
        self.lose_release_answer = None  # "applied" or "dropped": the answer never arrives
        self.release_started = asyncio.Event()
        self.release_gate = asyncio.Event()
        self.release_gate.set()
        # Cleared, the Server accepts every request and answers none of them.
        self.answering = asyncio.Event()
        self.answering.set()
        self.receipts = {}  # detached member token -> the Server's release receipt
        self.jitter = None  # a random.Random: every request yields a random number of times
        self.release_seconds = 0  # how long the Server takes to answer a release
        self.answer_gate = asyncio.Event()  # cleared: a release is applied, its answer held
        self.answer_gate.set()
        self.on_request = None  # called with the path of every request as it arrives
        self.malformed = set()  # credentials whose read is answered with a non-object body
        self.malformed_receipt = False  # a release is answered with a non-object body

    @property
    def epoch(self):
        return self.epochs.get(MEMBER, 1)

    async def request(self, method, path, token, *, body=None, query=None, **kwargs):
        self.requests.append((method, path))
        await self.answering.wait()
        for _ in range(self.jitter.randint(0, 10) if self.jitter else 0):
            await asyncio.sleep(0)
        if self.on_request:
            self.on_request(path)
        if path == "/members/me" and token in self.malformed:
            return ["not", "an", "object"]
        if path == "/members/me/displacement":
            if token not in self.receipts:
                raise ClientError("not_found", "no receipt")
            return self.receipts[token]
        if path == "/auth/capabilities":
            assert token == ACCOUNT and kwargs["member_auth"] is False
            if not self.account_enabled:
                raise ClientError("unauthorized", "account disabled")
            return {"owner_id": "owner"}
        if path == "/members/me":
            if code := self.fail.get("read"):
                raise ClientError(code, code)
            if token in self.unreachable:
                raise ClientError("unavailable", "no answer")
            # A disabled account's members are refused exactly like an unknown credential.
            if token not in self.bound or not self.account_enabled:
                if self.after_read:
                    self.after_read()
                raise ClientError("not_registered", "not current")
            member_id = self.bound[token]
            answer = {
                "member_id": member_id, "owner_id": "owner", "wake_connected": True,
                "binding_epoch": self.epochs.get(member_id, 1),
            }
            if self.after_read:
                self.after_read()
            return answer
        if path.startswith("/account/members/") and path.endswith("/release"):
            member_id = path.split("/")[3]
            assert method == "POST" and token == ACCOUNT and kwargs["member_auth"] is False
            self.releases.append((member_id, body))
            self.release_started.set()
            await self.release_gate.wait()
            for _ in range(self.jitter.randint(0, 10) if self.jitter else 0):
                await asyncio.sleep(0)  # The request is with the Server.
            await asyncio.sleep(self.release_seconds)
            if code := self.fail.get("release"):
                raise ClientError(code, code)
            if not self.account_enabled:
                raise ClientError("unauthorized", "account disabled")
            if self.lose_release_answer == "dropped":
                raise ClientError("unavailable", "the request is still in transit")
            receipt = self.land(member_id, body["binding_epoch"])
            if self.malformed_receipt:
                return ["not", "an", "object"]
            await self.answer_gate.wait()
            if self.lose_release_answer == "applied":
                raise ClientError("unavailable", "the answer was lost")
            return receipt
        if path == f"/members/{MEMBER}/bind":
            assert method == "POST" and token == ACCOUNT
            if MEMBER in self.bound.values():
                # The session's earlier binding is still held: one member per session.
                raise ClientError("conflict", "Request conflicts with existing server state")
            self.bound[body["member_token"]] = MEMBER
            self.epochs[MEMBER] = self.epoch + 1
            return {
                "member_id": MEMBER, "owner_id": "owner", "binding_epoch": self.epoch,
                "wake_connected": True, "displaced": False,
            }
        if path == "/account/members":
            return {"members": self.listed}
        if path == "/invitations":
            return {"invitations": []}
        raise AssertionError((method, path))

    def land(self, member_id, binding_epoch):
        """Apply a release request as the Server does, whenever it arrives."""
        if member_id not in self.bound.values():
            raise ClientError("binding_unbound", "unbound")
        if binding_epoch != self.epochs.get(member_id, 1):
            raise ClientError("binding_changed", "epoch")
        self.epochs[member_id] = self.epochs.get(member_id, 1) + 1
        for token in [t for t, m in self.bound.items() if m == member_id]:
            del self.bound[token]
            self.receipts[token] = {
                "kind": "released", "member_id": member_id,
                "binding_epoch": self.epochs[member_id],
            }
        return {
            "member_id": member_id, "released": True,
            "binding_epoch": self.epochs[member_id],
        }


def manager_for(
    store, server, *, legacy=False, account=ACCOUNT, installs=None, bindings=()
):
    install = Install("installer", "codex-mac")
    config = SimpleNamespace(
        server_url=SERVER,
        account_token=None if legacy else account,
        enrollment_key="legacy" if legacy else None,
        bindings=bindings,
        installs=(install,) if installs is None else installs,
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


async def waits(manager, install):
    """The profile has only the old shared key, so a new session waits (docs/modules/joining.md)."""
    with pytest.raises(ClientError) as pending:
        await resolve(manager, install)
    assert pending.value.code == "session_pending"


async def enrolled(manager, install, server):
    session = await resolve(manager, install)
    server.bound[session.binding.member_token] = MEMBER
    return session


def owing(store):
    return [(r["harness_instance_id"], r["session_key"]) for r in store.sessions_owing_release()]


async def not_retired(session):
    return False


def run(scenario, tmp_path, limit=20):
    async def body():
        with open_store(tmp_path / "client.sock") as store:
            await scenario(store)

    asyncio.run(asyncio.wait_for(body(), limit))


def test_rejection_releases_the_binding_the_session_credential_holds(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        transitions = []
        manager.subscribe_transitions(transitions.append)

        result = manager.decide_session(IDENTITY, "rejected")

        # The decision is local and complete before any Server request is made.
        assert result == {"state": "rejected", "server_release": "pending"}
        assert server.requests == [] and owing(store) == [IDENTITY]
        assert manager.stopped == [session] and IDENTITY not in manager.sessions
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
        assert server.bound == {} and server.epoch == 2
        assert owing(store) == []
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["binding_epoch"]) == ("unbound", MEMBER, 2)
        assert [(t.kind, t.member_id, t.binding_epoch) for t in transitions] == [("released", MEMBER, 2)]
        with pytest.raises(ClientError) as declined:
            await resolve(manager, install)
        assert declined.value.code == "unauthorized"
        # Approving again restores the local approval, never the released member.
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        approved = manager.sessions[IDENTITY]
        assert approved.unbound and approved.member_id is None and server.bound == {}
        # Nothing is left over from the rejection: it connects again without a conflict.
        assert "server_release" not in await manager.binding_status(approved, not_retired)
        assert (await manager.connect_binding(approved, MEMBER, not_retired))["binding_epoch"] == 3
        assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "pending"
        assert await manager.release_rejected(IDENTITY) == "released"
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        # A session that holds no binding owes nothing when it is rejected again.
        assert manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "none",
        }
        assert owing(store) == [] and len(server.releases) == 2

    run(scenario, tmp_path)


@pytest.mark.parametrize(
    "obstacle",
    [
        "server_unreachable",
        "binding_cooldown",
        "binding_changed",
        "member_of_another_account",
        "account_disabled",
        "account_token_refused",
        "legacy_enrollment_key",
    ],
)
def test_a_release_that_cannot_be_made_stays_owed_and_never_delays_the_rejection(
    tmp_path, obstacle
):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server, legacy=obstacle == "legacy_enrollment_key")
        if obstacle == "legacy_enrollment_key":
            await waits(manager, install)
            manager.decide_session(IDENTITY, "approved")
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        if obstacle == "account_disabled":
            server.account_enabled = False
        else:
            server.fail = {
                "server_unreachable": {"read": "unavailable"},
                "binding_cooldown": {"release": "binding_cooldown"},
                "binding_changed": {"release": "binding_changed"},
                "member_of_another_account": {"release": "not_found"},
                "account_token_refused": {"release": "unauthorized"},
            }.get(obstacle, {})

        result = manager.decide_session(IDENTITY, "rejected")

        assert result == {"state": "rejected", "server_release": "pending"}
        assert await manager.release_rejected(IDENTITY) == "pending"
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
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        assert owing(store) == []
        resumed = manager.sessions[IDENTITY]
        assert not resumed.unbound and resumed.binding.member_token == token
        server.fail, server.account_enabled = {}, True
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {token: MEMBER}

    run(scenario, tmp_path)


def test_an_approved_session_that_never_enrolled_owes_nothing_after_the_quiet_period(
    tmp_path, monkeypatch
):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await resolve(manager, install)

        # Its enrollment may be on its way to the Server, so the release is owed.
        assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "pending"

        # One refusal settles nothing.
        clock.now = 100.0
        assert await manager.release_rejected(IDENTITY) == "pending"
        clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS - 1
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY]
        clock.now += 1
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == [] and server.releases == []
        assert store.session_member_binding(SERVER, IDENTITY) is None
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        session = await resolve(manager, install)
        assert not session.unbound  # It may still enroll its first member.

    run(scenario, tmp_path)


def test_rejecting_a_session_that_was_never_approved_owes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)

    async def scenario(store):
        server = ReleaseServer()
        # It has waited since before the person signed in, and goes on waiting until its own next call.
        await waits(*manager_for(store, server, legacy=True))
        manager, _ = manager_for(store, server)
        assert store.session(*IDENTITY)["state"] == "pending"
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            # A pending session never reached the Server: nothing is owed or asked.
            for _ in range(2):
                assert manager.decide_session(IDENTITY, "rejected") == {
                    "state": "rejected", "server_release": "none",
                }
                assert owing(store) == []
                await asyncio.sleep(0.05)
            assert await manager.release_rejected(IDENTITY) == "none"
            assert server.requests == []
        finally:
            worker.cancel()
        # Approved and rejected after that, it is treated like any approved session.
        manager.decide_session(IDENTITY, "approved")
        assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "pending"

    run(scenario, tmp_path)


def test_a_server_that_never_answers_delays_no_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        identities = [(INSTALL.harness_instance_id, f"session-{n}") for n in range(4)]
        tokens = {}
        for identity in identities:
            session = await manager.resolve(identity, install, {"kind": "codex", "id": identity[1]})
            tokens[identity] = session.binding.member_token
            server.bound[session.binding.member_token] = str(uuid4())
        rejected, bystander = identities[:3], identities[3]
        server.answering.clear()
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            for count, identity in enumerate(rejected, 1):
                answer = manager.decide_session(identity, "rejected")
                assert answer == {"state": "rejected", "server_release": "pending"}
                assert identity not in manager.sessions
                while len(server.requests) < 1:  # The worker is stuck in its first request.
                    await asyncio.sleep(0)
                assert len(owing(store)) == count
            # An unrelated session is decided at once, both ways, behind three owed releases.
            for state in ("rejected", "approved"):
                answer = manager.decide_session(bystander, state)
                assert answer["state"] == state
            assert not manager.sessions[bystander].unbound
            assert server.requests == [("GET", "/members/me")] and server.releases == []

            server.answering.set()
            while owing(store):
                await asyncio.sleep(0.005)
            assert set(server.bound) == {tokens[bystander]}
            assert len(server.releases) == 3
        finally:
            worker.cancel()

    run(scenario, tmp_path)


def test_the_release_names_the_member_and_epoch_the_server_reports(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        stale_member = str(uuid4())
        # The Client's record names another member and an old epoch. That member is
        # bound on the Server to another session, at exactly the recorded epoch.
        store.save_session_member_binding(
            SERVER, IDENTITY, member_id=stale_member, member_token=token,
            scope=session.scope, binding_epoch=4,
        )
        server.bound["successor-token"] = stale_member
        server.epochs = {stale_member: 4, MEMBER: 7}
        manager.decide_session(IDENTITY, "rejected")

        assert await manager.release_rejected(IDENTITY) == "released"

        assert server.releases == [(MEMBER, {"binding_epoch": 7, "owner_override": False})]
        assert server.bound == {"successor-token": stale_member}
        assert server.epochs == {stale_member: 4, MEMBER: 8}
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["binding_epoch"]) == ("unbound", MEMBER, 8)

    run(scenario, tmp_path)


def test_a_binding_that_changes_hands_after_the_read_is_not_released(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        token = session.binding.member_token

        def takeover():
            # Another session takes the member between the read and the release.
            server.after_read = None
            server.bound = {"successor-token": MEMBER}
            server.epochs[MEMBER] = 2

        server.after_read = takeover
        manager.decide_session(IDENTITY, "rejected")

        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
        assert server.bound == {"successor-token": MEMBER} and server.epoch == 2
        # The next attempts ask again: the credential holds nothing now.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {"successor-token": MEMBER} and len(server.releases) == 1
        assert token not in server.bound and owing(store) == []

    run(scenario, tmp_path)


def test_an_account_disabled_during_the_attempt_leaves_the_release_owed(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        manager.decide_session(IDENTITY, "rejected")
        # The account is disabled just before the credential is read, so the Server
        # refuses the credential although its member is still bound.
        server.account_enabled = False

        # However long its credentials are refused, a disabled account settles nothing.
        for _ in range(3):
            assert await manager.release_rejected(IDENTITY) == "pending"
            clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS + 10
        assert owing(store) == [IDENTITY] and server.bound == {token: MEMBER}

        server.account_enabled = True
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.bound == {}

    run(scenario, tmp_path)


def test_an_owed_release_is_retried_and_survives_a_client_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)
    server = ReleaseServer()

    async def reject_offline(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        server.fail = {"read": "unavailable"}
        assert (manager.decide_session(IDENTITY, "rejected"))["server_release"] == "pending"
        assert await manager.release_rejected(IDENTITY) == "pending"

    async def restarted(store):
        manager, install = manager_for(store, server)
        assert IDENTITY not in manager.sessions and owing(store) == [IDENTITY]
        retry = asyncio.create_task(manager.release_rejected_sessions())
        try:
            while server.requests.count(("GET", "/members/me")) < 5:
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


def test_a_candidate_credential_left_by_an_interrupted_bind_is_released_too(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await resolve(manager, install)
        candidate = "candidate-member-token"
        # The bind request reached the Server, and its answer never reached the Client.
        store.start_bind(SERVER, IDENTITY, MEMBER, candidate)
        server.bound[candidate] = MEMBER

        own = (await resolve(manager, install)).binding.member_token
        manager.decide_session(IDENTITY, "rejected")

        # The candidate is released and recorded at once. The session's own
        # credential was refused, so it is kept and watched for the quiet period.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.bound == {} and server.epoch == 2 and owing(store) == [IDENTITY]
        assert store.pending_bind(SERVER, IDENTITY) is None
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["member_token"]) == ("unbound", MEMBER, own)
        clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == [] and len(server.releases) == 1

    run(scenario, tmp_path)


def test_after_the_upgrade_only_rejected_sessions_that_can_hold_a_binding_owe_a_release(tmp_path):
    path = tmp_path / "store.sqlite3"
    rows = [
        ("bound", "t1", "rejected"), ("interrupted-bind", "t2", "rejected"),
        ("enrolled-once", "t3", "rejected"), ("released", "t4", "rejected"),
        ("never-enrolled", "t5", "rejected"), ("approved", "t6", "approved"),
        ("pending", "t7", "pending"),
    ]
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            """CREATE TABLE sessions (
                harness_instance_id TEXT NOT NULL, session_key TEXT NOT NULL,
                member_token TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected')),
                harness TEXT, PRIMARY KEY (harness_instance_id, session_key)
            ) WITHOUT ROWID"""
        )
        db.executemany("INSERT INTO sessions VALUES ('codex-mac', ?, ?, ?, 'codex')", rows)
        db.commit()
    server = ReleaseServer()
    for start in range(2):  # The upgrade decides once and a restart changes nothing.
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            # What the older Client knew about each session.
            for key, token, state in (("bound", "t1", "bound"), ("released", "t4", "unbound")):
                store.save_session_member_binding(
                    SERVER, ("codex-mac", key), member_id=str(uuid4()), member_token=token,
                    scope=key, binding_epoch=2, state=state,
                )
            if store.pending_bind(SERVER, ("codex-mac", "interrupted-bind")) is None:
                store.start_bind(SERVER, ("codex-mac", "interrupted-bind"), MEMBER, "candidate")
            binding = BindingManager._session_binding(
                {"harness_instance_id": "codex-mac", "session_key": "enrolled-once",
                 "member_token": "t3", "harness": "codex"}
            )
            store.confirm_binding_member(_bindings.binding_scope(SERVER, binding), MEMBER, "owner")


            async def start_worker(store=store, first=start == 0):
                manager, _ = manager_for(store, server)
                assert not first or owing(store) == []  # Decided when the worker starts.
                worker = asyncio.create_task(manager.release_rejected_sessions())
                await asyncio.sleep(0.05)
                worker.cancel()

            asyncio.run(start_worker())
            assert owing(store) == [
                ("codex-mac", "bound"), ("codex-mac", "enrolled-once"),
                ("codex-mac", "interrupted-bind"),
            ]
    with closing(sqlite3.connect(path)) as db:
        store = NoticeStore(db)
        assert store.settle_session_release(SERVER, ("codex-mac", "bound"), "t1")
    with closing(sqlite3.connect(path)) as db:
        assert len(owing(NoticeStore(db))) == 2


@pytest.mark.parametrize("request_in_transit", ["bind", "enrollment"])
def test_a_request_that_binds_the_credential_after_it_was_refused_is_still_released(
    tmp_path, request_in_transit
):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        credential = session.binding.member_token
        if request_in_transit == "bind":
            # A released session asked to connect again; the Client gave up waiting
            # and kept its intent. The request is still on its way to the Server.
            credential = "candidate-member-token"
            store.save_session_member_binding(
                SERVER, IDENTITY, member_id=MEMBER, member_token=session.binding.member_token,
                scope=session.scope, binding_epoch=2, wake_connected=False, state="unbound",
            )
            store.start_bind(SERVER, IDENTITY, MEMBER, credential)
            server.epochs[MEMBER] = 2

        # Local records alone cannot say "nothing to release" over an unresolved bind.
        assert manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "pending",
        }
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY] and server.releases == []

        server.bound[credential] = MEMBER  # The request arrives now.

        # With a second credential on record, refused, the release stays owed.
        expected = "released" if request_in_transit == "enrollment" else "pending"
        assert await manager.release_rejected(IDENTITY) == expected
        assert server.bound == {}
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_token"]) == ("unbound", session.binding.member_token)
        assert store.pending_bind(SERVER, IDENTITY) is None
        assert owing(store) == ([] if request_in_transit == "enrollment" else [IDENTITY])

    run(scenario, tmp_path)


def test_an_attempt_waits_for_a_binding_change_already_in_flight(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        # A bind holds this lock for as long as its request is with the Server.
        await manager._binding_changes.acquire()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        for _ in range(20):
            await asyncio.sleep(0)
        assert server.requests == [] and not attempt.done()
        # The attempt itself never holds that lock: another bind is not kept waiting.
        manager._binding_changes.release()
        server.release_gate.clear()
        await server.release_started.wait()
        assert not manager._binding_changes.locked()
        server.release_gate.set()
        assert await attempt == "released"

    run(scenario, tmp_path)


def test_a_new_rejection_is_released_without_waiting_for_the_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 3600)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 3600)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        stuck = (INSTALL.harness_instance_id, "stuck-session")
        first = await manager.resolve(stuck, install, {"kind": "codex", "id": stuck[1]})
        server.bound[first.binding.member_token] = str(uuid4())
        server.unreachable.add(first.binding.member_token)
        await enrolled(manager, install, server)
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            manager.decide_session(stuck, "rejected")
            while ("GET", "/members/me") not in server.requests:
                await asyncio.sleep(0)
            await asyncio.sleep(0.05)  # The worker is in its hour-long backoff now.
            manager.decide_session(IDENTITY, "rejected")
            async with asyncio.timeout(2):
                while MEMBER in server.bound.values():
                    await asyncio.sleep(0.005)
            assert owing(store) == [stuck]
        finally:
            worker.cancel()

    run(scenario, tmp_path)


def test_one_session_that_always_fails_does_not_starve_the_sessions_behind_it(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        # Two sessions that sort before it: one hits a defect on every attempt,
        # the other gets a body that is not an object.
        broken, garbled = (INSTALL.harness_instance_id, "!a"), (INSTALL.harness_instance_id, "!b")
        for identity in (broken, garbled):
            session = await manager.resolve(identity, install, {"kind": "codex", "id": identity[1]})
            server.bound[session.binding.member_token] = str(uuid4())
        server.malformed.add(session.binding.member_token)
        real = manager.release_rejected

        async def failing(identity):
            if identity == broken:
                raise RuntimeError("a defect, with a secret-looking value in its text")
            return await real(identity)

        manager.release_rejected = failing
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            for identity in (broken, garbled, IDENTITY):
                manager.decide_session(identity, "rejected")
            async with asyncio.timeout(2):
                while MEMBER in server.bound.values():
                    await asyncio.sleep(0.005)
            assert owing(store) == [broken, garbled] and len(server.bound) == 2
            assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
            assert not worker.done()
        finally:
            worker.cancel()

    run(scenario, tmp_path)
    logged = {record.getMessage() for record in caplog.records}
    assert logged == {"Releasing rejected sessions failed (RuntimeError); retrying"}
    # Neither the message nor a traceback carries the error's own text.
    assert "secret-looking" not in caplog.text and "Traceback" not in caplog.text


def test_a_decision_and_a_bound_credential_each_restart_the_quiet_period(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)
    quiet = _bindings.REJECTED_RELEASE_QUIET_SECONDS

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        token = session.binding.member_token
        manager.decide_session(IDENTITY, "rejected")
        assert await manager.release_rejected(IDENTITY) == "pending"  # First refusal.

        # Approved and rejected again inside the period: the period starts over.
        clock.now += quiet - 10
        manager.decide_session(IDENTITY, "approved")
        manager.decide_session(IDENTITY, "rejected")
        clock.now += 20
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY]

        # The credential is seen bound, cannot be released yet, and is refused again
        # later: the earlier refusals count for nothing.
        clock.now += quiet - 10
        server.bound[token] = MEMBER
        server.fail = {"release": "binding_cooldown"}
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.bound, server.fail = {}, {}
        clock.now += 20
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY]

        clock.now += quiet
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == []

    run(scenario, tmp_path)


def test_a_flag_an_older_client_left_on_an_approved_session_has_no_effect(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        store._db.execute("UPDATE sessions SET server_release = 'pending'")
        store._db.commit()

        assert owing(store) == []
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.requests == [] and server.bound == {session.binding.member_token: MEMBER}
        # This Client's next decisions replace it.
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        assert store._db.execute("SELECT server_release FROM sessions").fetchall() == [(None,)]
        assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "pending"
        assert await manager.release_rejected(IDENTITY) == "released"

    run(scenario, tmp_path)


@pytest.mark.parametrize("seed", range(30))
def test_any_interleaving_of_decisions_ends_in_the_last_one_received(tmp_path, monkeypatch, seed):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.002)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)
    rng = random.Random(seed)

    async def scenario(store):
        server = ReleaseServer()
        server.jitter = rng
        manager, install = manager_for(store, server)
        token = (await enrolled(manager, install, server)).binding.member_token
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            for _ in range(rng.randint(2, 12)):
                # Anywhere in the worker's attempt, which runs between these decisions.
                for _ in range(rng.randint(0, 8)):
                    await asyncio.sleep(0)
                last = rng.choice(("approved", "rejected"))
                answer = manager.decide_session(IDENTITY, last)
                assert answer["state"] == last == store.session(*IDENTITY)["state"], seed
                assert (IDENTITY in manager.sessions) == (last == "approved"), seed
                assert (owing(store) == [IDENTITY]) == (answer.get("server_release") == "pending")
            if last == "rejected":
                async with asyncio.timeout(5):
                    while owing(store):
                        await asyncio.sleep(0.001)
                assert server.bound == {} and IDENTITY not in manager.sessions, seed
            else:
                await asyncio.sleep(0.05)  # Whatever the worker had in flight has ended.
                assert owing(store) == []
                # A release sent before the approval may have landed. Either way the
                # session's next call leaves the Client's record equal to the Server's.
                session = manager.sessions[IDENTITY]
                await manager.binding_status(session, not_retired)
                assert session.unbound == (token not in server.bound), seed
            assert store.session(*IDENTITY)["state"] == last, seed
        finally:
            worker.cancel()

    run(scenario, tmp_path)


@pytest.mark.parametrize("answer", ["arrives", "lost"])
def test_a_release_already_sent_is_not_recalled_and_the_approved_session_learns_of_it(
    tmp_path, answer
):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        assert (await manager.connect_binding(session, MEMBER, not_retired))["binding_epoch"] == 2
        token = session.binding.member_token
        manager.decide_session(IDENTITY, "rejected")
        server.release_gate.clear()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        await server.release_started.wait()

        # The request is with the Server. The approval is answered and applied at once.
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        approved = manager.sessions[IDENTITY]
        assert not approved.unbound and approved.member_id == MEMBER and owing(store) == []

        if answer == "lost":
            server.lose_release_answer = "applied"
        server.release_gate.set()
        # The release lands. The worker's session is no longer rejected: it records nothing.
        assert await attempt == "pending"
        assert server.bound == {} and server.epoch == 3
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["binding_epoch"]) == ("bound", 2)
        assert await manager.release_rejected(IDENTITY) == "none" and len(server.releases) == 1

        # The session's next call reads the Server's release receipt.
        status = await manager.binding_status(approved, not_retired)
        assert status["state"] == "unbound" and "server_release" not in status
        assert approved.unbound and approved.member_id is None
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["binding_epoch"]) == ("unbound", MEMBER, 3)
        assert token not in server.bound and owing(store) == []
        # It reconnects, with no conflict left over from the rejection.
        assert (await manager.connect_binding(approved, MEMBER, not_retired))["binding_epoch"] == 4

    run(scenario, tmp_path)


def test_a_release_sent_before_an_approval_cannot_release_a_binding_made_after_it(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        server.release_gate.clear()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        await server.release_started.wait()
        manager.decide_session(IDENTITY, "approved")
        # The approved session is bound again before the request reaches the Server.
        server.bound = {"fresh-token": MEMBER}
        server.epochs[MEMBER] = 3

        server.release_gate.set()
        assert await attempt == "pending"

        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
        assert server.bound == {"fresh-token": MEMBER} and server.epoch == 3
        assert owing(store) == [] and not manager.sessions[IDENTITY].unbound

    run(scenario, tmp_path)


@pytest.mark.parametrize("wait", ["credential_read", "account_check"])
def test_an_approval_during_an_attempt_stops_it_before_anything_is_sent_or_settled(
    tmp_path, monkeypatch, wait
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        token = session.binding.member_token
        if wait == "credential_read":
            server.bound[token] = MEMBER
        manager.decide_session(IDENTITY, "rejected")
        if wait == "account_check":
            assert await manager.release_rejected(IDENTITY) == "pending"  # First refusal.

        def approve():
            server.after_read = None
            manager.decide_session(IDENTITY, "approved")
            if wait == "account_check":
                manager.decide_session(IDENTITY, "rejected")
                server.bound[token] = MEMBER  # Its enrollment arrives now.

        server.after_read = approve
        assert await manager.release_rejected(IDENTITY) == "pending"

        if wait == "credential_read":
            # Approved while the Server was reading the credential: no release is sent.
            assert server.releases == [] and server.bound == {token: MEMBER}
            assert not manager.sessions[IDENTITY].unbound and owing(store) == []
        else:
            # Decided again during the attempt: its refusals settle nothing any more.
            assert owing(store) == [IDENTITY]
            assert await manager.release_rejected(IDENTITY) == "released"
            assert server.bound == {}

    run(scenario, tmp_path)


def test_an_answer_to_an_earlier_rejection_settles_nothing_for_a_later_one(tmp_path):
    """Rejected, released, approved, bound again, rejected again: then the first answer arrives."""

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        await manager.connect_binding(session, MEMBER, not_retired)
        manager.decide_session(IDENTITY, "rejected")
        server.answer_gate.clear()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        while server.bound:  # Applied on the Server; the answer is on its way.
            await asyncio.sleep(0)
        manager.decide_session(IDENTITY, "approved")
        live = manager.sessions[IDENTITY]
        assert (await manager.binding_status(live, not_retired))["state"] == "unbound"
        assert (await manager.connect_binding(live, MEMBER, not_retired))["binding_epoch"] == 4
        credential = live.binding.member_token
        assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "pending"

        server.answer_gate.set()
        # The answer belongs to the first rejection. This one still owes its release.
        assert await attempt == "pending"
        assert owing(store) == [IDENTITY] and server.bound == {credential: MEMBER}
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_token"], saved["binding_epoch"]) == (
            "bound", credential, 4,
        )

        # The next pass starts from what the Server holds now.
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.releases[-1] == (MEMBER, {"binding_epoch": 4, "owner_override": False})
        assert server.bound == {} and owing(store) == []
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_token"], saved["binding_epoch"]) == (
            "unbound", credential, 5,
        )

    run(scenario, tmp_path)


def test_settling_a_release_changes_nothing_unless_the_session_is_rejected_and_owes_it(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        await manager.connect_binding(session, MEMBER, not_retired)
        token = session.binding.member_token
        before = store.session_member_binding(SERVER, IDENTITY)
        store.start_bind(SERVER, IDENTITY, MEMBER, "candidate")
        receipt = (MEMBER, before["scope"], 9, "candidate")

        # Approved: not this decision's release to record.
        assert not store.settle_session_release(SERVER, IDENTITY, token, receipt)
        assert store.session_member_binding(SERVER, IDENTITY) == before
        assert store.pending_bind(SERVER, IDENTITY) is not None
        # Rejected with nothing owed: the same.
        manager.decide_session(IDENTITY, "rejected")
        assert not store.settle_session_release(SERVER, ("codex-mac", "another"), token, receipt)
        assert store.settle_session_release(SERVER, IDENTITY, token)
        for owed in (False, True):
            assert not store.settle_session_release(SERVER, IDENTITY, token, receipt, owed=owed)
        assert store.session_member_binding(SERVER, IDENTITY) == before
        assert store.pending_bind(SERVER, IDENTITY) is not None

    run(scenario, tmp_path)


def test_the_worker_survives_a_store_failure_while_deciding_the_upgraded_sessions(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        real, failures = store.resolve_upgraded_releases, []

        def failing_once(decide):
            if not failures:
                failures.append(1)
                raise sqlite3.OperationalError("database is locked")
            return real(decide)

        manager.decide_session(IDENTITY, "rejected")
        monkeypatch.setattr(store, "resolve_upgraded_releases", failing_once)
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            async with asyncio.timeout(2):
                while owing(store):
                    await asyncio.sleep(0.005)
            assert failures and server.bound == {} and not worker.done()
        finally:
            worker.cancel()

    run(scenario, tmp_path)
    logged = [record.getMessage() for record in caplog.records]
    assert logged == ["Releasing rejected sessions failed (OperationalError); retrying"]
    assert "database is locked" not in caplog.text and "Traceback" not in caplog.text


def test_a_release_the_server_answers_after_twelve_seconds_still_completes(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        other = (INSTALL.harness_instance_id, "another-session")
        await manager.resolve(other, install, {"kind": "codex", "id": other[1]})
        manager.decide_session(IDENTITY, "rejected")
        server.release_seconds = 12
        loop = asyncio.get_running_loop()
        began = loop.time()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        await server.release_started.wait()
        # Nothing waits for the slow release: every decision is applied meanwhile.
        for state in ("rejected", "approved"):
            assert manager.decide_session(other, state)["state"] == state
        assert loop.time() - began < 1

        # The worker has no bound of its own, so the one request is enough.
        assert await attempt == "released"
        # A timer may fire up to one clock tick early (about 16 ms on Windows), and the
        # subtraction can round just below 12.
        assert loop.time() - began > 11.9 and len(server.releases) == 1
        assert server.bound == {} and owing(store) == []

    run(scenario, tmp_path, limit=30)


def test_a_refused_credential_beside_a_released_one_is_kept_for_its_quiet_period(
    tmp_path, monkeypatch
):
    """A rebind's answer was lost: its request lands after the old binding's release."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        await manager.connect_binding(session, MEMBER, not_retired)
        token, other = session.binding.member_token, str(uuid4())
        store.start_bind(SERVER, IDENTITY, other, "candidate")  # Still on its way.
        manager.decide_session(IDENTITY, "rejected")

        assert await manager.release_rejected(IDENTITY) == "pending"
        # The bound credential is released and recorded. The candidate was refused:
        # its intent is kept and the release stays owed.
        assert server.bound == {} and owing(store) == [IDENTITY]
        assert store.session_member_binding(SERVER, IDENTITY)["state"] == "unbound"
        assert store.pending_bind(SERVER, IDENTITY) == (other, "candidate")

        clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS - 1
        server.bound["candidate"] = other  # The bind lands inside the quiet period.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.bound == {} and server.releases[-1][0] == other
        assert store.pending_bind(SERVER, IDENTITY) is None
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["member_token"]) == ("unbound", other, token)
        # The old credential is refused beside it, so the quiet period starts again:
        # the first one has ended by now, and the release is still owed.
        clock.now += 2
        assert await manager.release_rejected(IDENTITY) == "pending"
        clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS - 3
        assert await manager.release_rejected(IDENTITY) == "pending"
        clock.now += 1
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == [] and server.bound == {}

    run(scenario, tmp_path)


@pytest.mark.parametrize(
    "enrollment_lands", ["inside_the_quiet_period", "after_it", "approved_first"]
)
def test_a_lost_enrollment_beside_a_bind_whose_answer_was_lost(tmp_path, monkeypatch, enrollment_lands):
    """The reviewer's trace: reject, release; approve; an enrollment is lost in transit
    and a connect is applied with its answer lost; reject, release; the enrollment lands."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        assert await manager.release_rejected(IDENTITY) == "released"
        manager.decide_session(IDENTITY, "approved")
        late_member = str(uuid4())
        store.save_session_member_binding(
            SERVER, IDENTITY, member_id=None, member_token="enrolling", scope=session.scope,
        )
        store.start_bind(SERVER, IDENTITY, MEMBER, "candidate")
        server.bound["candidate"] = MEMBER
        server.epochs[MEMBER] = 3
        assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "pending"

        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.bound == {} and owing(store) == [IDENTITY]
        assert store.session_member_binding(SERVER, IDENTITY)["member_token"] == "enrolling"

        if enrollment_lands == "approved_first":
            # The stated gap: the approved session's record says unbound, so the Client
            # never asks about the credential it kept, and the Server keeps the binding.
            manager.decide_session(IDENTITY, "approved")
            server.bound["enrolling"] = late_member
            server.requests.clear()
            approved = manager.sessions[IDENTITY]
            assert (await manager.binding_status(approved, not_retired))["state"] == "unbound"
            assert ("GET", "/members/me") not in server.requests
            assert server.bound == {"enrolling": late_member} and owing(store) == []
            return
        if enrollment_lands == "inside_the_quiet_period":
            server.bound["enrolling"] = late_member
            assert await manager.release_rejected(IDENTITY) == "released"
            assert server.bound == {} and owing(store) == []
            # Each member keeps a local scope of its own.
            scopes = [store.canonical_member_scope(SERVER, member, "unused") for member in (MEMBER, late_member)]
            assert "unused" not in scopes and scopes[0] != scopes[1]
            return
        clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS
        assert await manager.release_rejected(IDENTITY) == "none"
        server.bound["enrolling"] = late_member
        # The stated gap (#790): the session is rejected, its member is bound on the
        # Server, and the Client owes nothing and asks nothing.
        assert owing(store) == [] and await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {"enrolling": late_member}

    run(scenario, tmp_path)


def test_an_approval_during_a_refused_read_ends_the_attempt_without_another_request(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await resolve(manager, install)
        store.start_bind(SERVER, IDENTITY, MEMBER, "candidate")
        manager.decide_session(IDENTITY, "rejected")

        def approve():
            server.after_read = None
            manager.decide_session(IDENTITY, "approved")

        server.after_read = approve
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.requests == [("GET", "/members/me")]

    run(scenario, tmp_path)


def test_an_approval_during_a_release_the_server_refuses_as_unbound_ends_the_attempt(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        server.release_gate.clear()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        await server.release_started.wait()
        manager.decide_session(IDENTITY, "approved")
        server.fail = {"release": "binding_unbound"}
        server.release_gate.set()

        assert await attempt == "pending"
        assert ("GET", "/auth/capabilities") not in server.requests

    run(scenario, tmp_path)


def test_refusals_read_under_an_earlier_rejection_do_not_start_a_later_ones_quiet_period(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await resolve(manager, install)
        manager.decide_session(IDENTITY, "rejected")

        def decide_again(path):
            if path == "/auth/capabilities":
                server.on_request = None
                manager.decide_session(IDENTITY, "approved")
                manager.decide_session(IDENTITY, "rejected")

        server.on_request = decide_again
        assert await manager.release_rejected(IDENTITY) == "pending"
        # The new rejection needs two refusals of its own.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY]
        assert await manager.release_rejected(IDENTITY) == "none"

    run(scenario, tmp_path)


def test_the_worker_makes_a_release_owed_since_before_its_installation_was_removed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)

    async def scenario(store):
        server = ReleaseServer()
        removed = ("removed-install", "session")
        store.add_session(*removed, "removed-token", "approved")
        store.decide_session(*removed, "rejected")
        server.bound["removed-token"] = MEMBER
        manager, _ = manager_for(store, server)
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            while owing(store):
                await asyncio.sleep(0.005)
            assert server.bound == {} and not worker.done()
            assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
            # Its installation is not configured, so the owner cannot decide on it.
            with pytest.raises(ClientError) as unknown:
                manager.decide_session(removed, "approved")
            assert unknown.value.code == "not_found"
        finally:
            worker.cancel()

    run(scenario, tmp_path)


def test_a_worker_started_again_makes_a_first_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 3600)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 3600)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        server.fail = {"read": "unavailable"}
        manager.decide_session(IDENTITY, "rejected")
        worker = asyncio.create_task(manager.release_rejected_sessions())
        while not server.requests:
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)  # In its backoff, with the release still owed.
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

        server.fail = {}
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            async with asyncio.timeout(2):
                while owing(store):
                    await asyncio.sleep(0.005)
            assert server.bound == {}
        finally:
            worker.cancel()

    run(scenario, tmp_path)


OLD_SESSIONS = """CREATE TABLE sessions (
    harness_instance_id TEXT NOT NULL, session_key TEXT NOT NULL,
    member_token TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected')),
    harness TEXT, PRIMARY KEY (harness_instance_id, session_key)
) WITHOUT ROWID"""


def old_store(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute(OLD_SESSIONS)
        db.execute("INSERT INTO sessions VALUES (?, ?, 'old-token', 'rejected', 'codex')", IDENTITY)
        db.commit()


def test_an_upgrade_interrupted_between_the_new_column_and_its_marks_starts_over(tmp_path):
    path = tmp_path / "store.sqlite3"
    old_store(path)

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *args):
            if "'upgrade'" in sql:
                raise KeyboardInterrupt  # The process ends here.
            return super().execute(sql, *args)

    with closing(sqlite3.connect(path, factory=Interrupted)) as db, pytest.raises(KeyboardInterrupt):
        NoticeStore(db)
    with closing(sqlite3.connect(path)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
        assert "server_release" not in columns  # The column was rolled back with its marks.
        NoticeStore(db)
        assert db.execute("SELECT server_release FROM sessions").fetchall() == [("upgrade",)]


def test_rejecting_again_a_session_the_upgrade_has_not_looked_at_yet_answers_what_it_owes(tmp_path):
    path = tmp_path / "store.sqlite3"
    old_store(path)

    async def scenario():
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            store.save_session_member_binding(
                SERVER, IDENTITY, member_id=MEMBER, member_token="old-token", scope="scope",
                binding_epoch=1,
            )
            manager, _ = manager_for(store, ReleaseServer())
            # The worker has not started: the row is still only marked.
            assert owing(store) == []
            assert manager.decide_session(IDENTITY, "rejected") == {
                "state": "rejected", "server_release": "pending",
            }
            assert owing(store) == [IDENTITY]

    asyncio.run(scenario())


def test_a_release_answer_that_is_not_an_object_leaves_the_release_owed(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        server.malformed_receipt = True

        # Nothing is concluded from it, and nothing is raised.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY] and store.session_member_binding(SERVER, IDENTITY) is None
        # The Server did release, which the following attempts find out.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert await manager.release_rejected(IDENTITY) == "none"

    run(scenario, tmp_path)


@pytest.mark.parametrize("second_decision", ["rejected_again", "approved_then_rejected"])
def test_rejecting_again_keeps_the_release_owed_for_a_credential_still_watched(
    tmp_path, monkeypatch, second_decision
):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)
    quiet = _bindings.REJECTED_RELEASE_QUIET_SECONDS

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        own = (await resolve(manager, install)).binding.member_token
        store.start_bind(SERVER, IDENTITY, MEMBER, "candidate")
        server.bound["candidate"] = MEMBER
        manager.decide_session(IDENTITY, "rejected")
        # The candidate is released; the session's own credential, refused, is kept.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert store.session_member_binding(SERVER, IDENTITY)["state"] == "unbound"
        clock.now += quiet - 1

        if second_decision == "approved_then_rejected":
            # The stated gap: an approval ends the watch, and by the Client's
            # records the session rejected after it holds nothing.
            manager.decide_session(IDENTITY, "approved")
            assert manager.decide_session(IDENTITY, "rejected")["server_release"] == "none"
            assert owing(store) == []
            return
        assert manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "pending",
        }
        assert owing(store) == [IDENTITY]
        # The quiet period starts again with the decision.
        clock.now += 2
        assert await manager.release_rejected(IDENTITY) == "pending"
        clock.now += quiet - 1
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.bound[own] = MEMBER  # The enrollment lands, and is released.
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.bound == {} and owing(store) == []

    run(scenario, tmp_path)


@pytest.mark.parametrize(
    "path", ["/members/me", f"/account/members/{MEMBER}/release", "the answer"],
    ids=["asking who it is", "the release", "the answer"],  # MEMBER is new in every run.
)
def test_rejecting_again_does_not_interrupt_a_release_that_is_under_way(tmp_path, path):
    """A repeat is no new decision (joining.md, "Removing a chat is one step", #983)."""
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        repeats = []

        def repeat():
            repeats.append(manager.decide_session(IDENTITY, "rejected"))

        if path == "the answer":  # The Server has released the member, and its answer is on the way.
            server.answer_gate.clear()
            attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
            await server.release_started.wait()
            while server.bound:
                await asyncio.sleep(0)
            repeat()
            server.answer_gate.set()
        else:
            server.on_request = lambda asked: asked == path and repeat()
            attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        assert await attempt == "released"
        assert repeats == [{"state": "rejected", "server_release": "pending"}]
        assert owing(store) == [] and len(server.releases) == 1

        asked = list(server.requests)
        assert manager.decide_session(IDENTITY, "rejected") == {"state": "rejected", "server_release": "none"}
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == [] and server.requests == asked

    run(scenario, tmp_path)


def test_rejecting_again_during_a_refused_attempt_starts_the_quiet_period_again(tmp_path, monkeypatch):
    """The attempt would have been the last one. An enrollment that lands after the repeat is still released."""
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)
    quiet = _bindings.REJECTED_RELEASE_QUIET_SECONDS

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        server.bound.clear()  # The Server has not seen the enrollment yet.
        manager.decide_session(IDENTITY, "rejected")
        assert await manager.release_rejected(IDENTITY) == "pending"
        clock.now += quiet + 1

        # The Client asks for the account last, after the refusals.
        server.on_request = lambda path: path == "/auth/capabilities" and manager.decide_session(IDENTITY, "rejected")
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.on_request = None
        clock.now += quiet - 1
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY]
        server.bound[session.binding.member_token] = MEMBER
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.bound == {} and owing(store) == []

    run(scenario, tmp_path)


def test_a_read_that_gets_no_answer_is_not_a_refusal_however_long_it_lasts(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        manager.decide_session(IDENTITY, "rejected")
        server.fail = {"read": "unavailable"}  # The account route still answers.

        for _ in range(3):
            assert await manager.release_rejected(IDENTITY) == "pending"
            clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS + 10
        assert owing(store) == [IDENTITY]
        assert server.bound == {session.binding.member_token: MEMBER}
        assert ("GET", "/auth/capabilities") not in server.requests

    run(scenario, tmp_path)
