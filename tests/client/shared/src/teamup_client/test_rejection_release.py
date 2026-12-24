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

    @property
    def epoch(self):
        return self.epochs.get(MEMBER, 1)

    async def request(self, method, path, token, *, body=None, query=None, **kwargs):
        self.requests.append((method, path))
        await self.answering.wait()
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
            if code := self.fail.get("release"):
                raise ClientError(code, code)
            if not self.account_enabled:
                raise ClientError("unauthorized", "account disabled")
            if self.lose_release_answer == "dropped":
                raise ClientError("unavailable", "the request is still in transit")
            receipt = self.land(member_id, body["binding_epoch"])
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
            return {"members": []}
        if path == "/invitations":
            return {"invitations": []}
        raise AssertionError((method, path))

    def land(self, member_id, binding_epoch):
        """Apply a release request as the Server does, whenever it arrives."""
        if member_id not in self.bound.values():
            raise ClientError("binding_unbound", "unbound")
        if binding_epoch != self.epochs.get(member_id, 1):
            raise ClientError("binding_changed", "epoch")
        self.bound = {t: m for t, m in self.bound.items() if m != member_id}
        self.epochs[member_id] = self.epochs.get(member_id, 1) + 1
        return {
            "member_id": member_id, "released": True,
            "binding_epoch": self.epochs[member_id],
        }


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
        assert await manager.decide_session(IDENTITY, "approved") == {
            "state": "approved", "binding": "unbound",
        }
        assert manager.sessions[IDENTITY].unbound and manager.sessions[IDENTITY].member_id is None
        assert server.bound == {}
        # A session that holds no binding owes nothing when it is rejected again.
        assert await manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "none",
        }
        assert owing(store) == [] and len(server.releases) == 1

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

        result = await manager.decide_session(IDENTITY, "rejected")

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
        assert await manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        assert owing(store) == []
        resumed = manager.sessions[IDENTITY]
        assert not resumed.unbound and resumed.binding.member_token == token
        server.fail, server.account_enabled = {}, True
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {token: MEMBER}

    run(scenario, tmp_path)


def test_a_session_that_never_enrolled_owes_nothing_after_the_quiet_period(
    tmp_path, monkeypatch
):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server, auto_approve=False)
        with pytest.raises(ClientError) as pending:
            await resolve(manager, install)
        assert pending.value.code == "session_pending"

        await manager.decide_session(IDENTITY, "rejected")

        # One refusal settles nothing: an enrollment could still be on its way.
        clock.now = 100.0
        assert await manager.release_rejected(IDENTITY) == "pending"
        clock.now += _bindings.REJECTED_RELEASE_QUIET_SECONDS - 1
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY]
        clock.now += 1
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == [] and server.releases == []
        assert store.session_member_binding(SERVER, IDENTITY) is None
        assert await manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        session = await resolve(manager, install)
        assert not session.unbound  # It may still enroll its first member.
        assert manager._release_locks == {}

    run(scenario, tmp_path)


def test_an_approval_waits_for_a_release_in_flight_for_its_own_session_only(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        other = (INSTALL.harness_instance_id, "another-session")
        await manager.resolve(other, install, {"kind": "codex", "id": other[1]})
        await manager.decide_session(other, "rejected")
        assert await manager.release_rejected(other) == "pending"
        server.release_gate.clear()

        await manager.decide_session(IDENTITY, "rejected")
        releasing = asyncio.create_task(manager.release_rejected(IDENTITY))
        await server.release_started.wait()
        # Another session's decisions never wait for this session's release.
        assert await asyncio.wait_for(manager.decide_session(other, "approved"), 1) == {
            "state": "approved"
        }
        assert (await asyncio.wait_for(manager.decide_session(other, "rejected"), 1))[
            "state"
        ] == "rejected"
        approving = asyncio.create_task(manager.decide_session(IDENTITY, "approved"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not approving.done() and store.session(*IDENTITY)["state"] == "rejected"

        server.release_gate.set()
        assert await releasing == "released"
        assert await approving == {"state": "approved", "binding": "unbound"}
        # The approved session is what the Server left: unbound, never bound by a stale record.
        assert manager.sessions[IDENTITY].unbound and server.bound == {}
        assert owing(store) == [other]

    run(scenario, tmp_path)


def test_a_server_that_never_answers_delays_no_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)
    prompt = 1  # Seconds. Nothing below waits for the Server, which answers nothing.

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
                answer = await asyncio.wait_for(manager.decide_session(identity, "rejected"), prompt)
                assert answer == {"state": "rejected", "server_release": "pending"}
                assert identity not in manager.sessions
                while len(server.requests) < 1:  # The worker is stuck in its first request.
                    await asyncio.sleep(0)
                assert len(owing(store)) == count
            # An unrelated session is decided at once, both ways, behind three owed releases.
            for state in ("rejected", "approved"):
                answer = await asyncio.wait_for(manager.decide_session(bystander, state), prompt)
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


def test_an_attempt_is_bounded_so_an_approval_of_that_session_is_too(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_ATTEMPT_SECONDS", 0.05)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.answering.clear()
        attempt = asyncio.create_task(manager.release_rejected(IDENTITY))
        while not server.requests:
            await asyncio.sleep(0)
        approving = asyncio.create_task(manager.decide_session(IDENTITY, "approved"))
        assert await asyncio.wait_for(attempt, 1) == "pending"
        assert await asyncio.wait_for(approving, 1) == {"state": "approved"}
        # The abandoned attempt released nothing, so the session resumes its member.
        assert server.bound == {session.binding.member_token: MEMBER} and owing(store) == []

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
        await manager.decide_session(IDENTITY, "rejected")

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
        await manager.decide_session(IDENTITY, "rejected")

        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
        assert server.bound == {"successor-token": MEMBER} and server.epoch == 2
        # The next attempts ask again: the credential holds nothing now.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {"successor-token": MEMBER} and len(server.releases) == 1
        assert token not in server.bound and owing(store) == []

    run(scenario, tmp_path)


def test_an_account_disabled_during_the_attempt_leaves_the_release_owed(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        await manager.decide_session(IDENTITY, "rejected")
        # The account is disabled just before the credential is read, so the Server
        # refuses the credential although its member is still bound.
        server.account_enabled = False

        assert await manager.release_rejected(IDENTITY) == "pending"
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
        assert (await manager.decide_session(IDENTITY, "rejected"))["server_release"] == "pending"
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


def test_a_candidate_credential_left_by_an_interrupted_bind_is_released_too(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await resolve(manager, install)
        candidate = "candidate-member-token"
        # The bind request reached the Server, and its answer never reached the Client.
        store.start_bind(SERVER, IDENTITY, MEMBER, candidate)
        server.bound[candidate] = MEMBER

        await manager.decide_session(IDENTITY, "rejected")

        assert await manager.release_rejected(IDENTITY) == "released"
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
        assert await manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "pending",
        }
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert owing(store) == [IDENTITY] and server.releases == []

        server.bound[credential] = MEMBER  # The request arrives now.

        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.bound == {} and owing(store) == []
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_token"]) == ("unbound", credential)
        assert store.pending_bind(SERVER, IDENTITY) is None

    run(scenario, tmp_path)


def unanswered_release(server, how):
    """Arrange that the Client's release request ends without the Server's answer."""
    if how == "attempt_abandoned":
        server.release_gate.clear()  # Held past the attempt's bound; never applied.
    else:
        server.lose_release_answer = how


@pytest.mark.parametrize("how", ["attempt_abandoned", "dropped", "applied"])
@pytest.mark.parametrize("late_request", ["never_arrives", "arrives_after_approval"])
def test_an_approval_after_a_release_of_unknown_outcome_is_unbound_and_says_so(
    tmp_path, monkeypatch, how, late_request
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_ATTEMPT_SECONDS", 0.05)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        await manager.decide_session(IDENTITY, "rejected")
        unanswered_release(server, how)

        assert await manager.release_rejected(IDENTITY) == "pending"
        assert store.sessions_owing_release()[0]["sent"] == (MEMBER, 1)

        # The owner is told at once that the approved session holds no binding.
        assert await manager.decide_session(IDENTITY, "approved") == {
            "state": "approved", "binding": "unbound",
        }
        approved = manager.sessions[IDENTITY]
        assert approved.unbound and approved.member_id is None
        assert owing(store) == [IDENTITY]  # Still reported as pending.

        server.release_gate.set()
        server.lose_release_answer = None
        if late_request == "arrives_after_approval" and how != "applied":
            server.land(MEMBER, 1)
        # The worker repeats the same request until the Server answers it.
        answer = await manager.release_rejected(IDENTITY)
        # It releases the binding itself only when the first request never did.
        first_request_landed = how == "applied" or late_request == "arrives_after_approval"
        assert answer == ("none" if first_request_landed else "released")
        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})] * 2
        # Client and Server agree: unbound, nothing owed, and the old credential is dead.
        assert server.bound == {} and server.epoch == 2 and token not in server.bound
        assert owing(store) == [] and manager.sessions[IDENTITY].unbound
        assert manager._release_locks == {}

    run(scenario, tmp_path)


def test_the_repeated_release_cannot_touch_a_binding_made_after_the_approval(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = "applied"
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.lose_release_answer = None
        await manager.decide_session(IDENTITY, "approved")
        # The approved session connects to its member again before the worker's next pass.
        server.bound["fresh-token"] = MEMBER
        server.epochs[MEMBER] = 3

        assert await manager.release_rejected(IDENTITY) == "none"

        assert server.releases[-1] == (MEMBER, {"binding_epoch": 1, "owner_override": False})
        assert server.bound == {"fresh-token": MEMBER} and server.epoch == 3
        assert owing(store) == []

    run(scenario, tmp_path)


def test_a_release_of_unknown_outcome_survives_a_second_rejection_and_a_cooldown(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        token = session.binding.member_token
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = "dropped"
        assert await manager.release_rejected(IDENTITY) == "pending"
        await manager.decide_session(IDENTITY, "approved")

        # The local record says unbound, yet the Server may still hold the binding.
        assert await manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "pending",
        }
        assert store.sessions_owing_release()[0]["sent"] == (MEMBER, 1)
        # A refusal that the late request could outlast keeps it recorded.
        server.lose_release_answer, server.fail = None, {"release": "binding_cooldown"}
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert store.sessions_owing_release()[0]["sent"] == (MEMBER, 1)
        assert server.bound == {token: MEMBER}

        server.fail = {}
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.bound == {} and owing(store) == []

    run(scenario, tmp_path)


def test_an_attempt_waits_for_a_binding_change_already_in_flight(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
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
            await manager.decide_session(stuck, "rejected")
            while ("GET", "/members/me") not in server.requests:
                await asyncio.sleep(0)
            await asyncio.sleep(0.05)  # The worker is in its hour-long backoff now.
            await manager.decide_session(IDENTITY, "rejected")
            async with asyncio.timeout(2):
                while MEMBER in server.bound.values():
                    await asyncio.sleep(0.005)
            assert owing(store) == [stuck]
        finally:
            worker.cancel()

    run(scenario, tmp_path)


def test_the_worker_survives_an_unexpected_failure_of_one_pass(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        real, failures = manager.release_rejected, []

        async def failing_once(identity):
            if not failures:
                failures.append(identity)
                raise RuntimeError("a defect, with a secret-looking value in its text")
            return await real(identity)

        manager.release_rejected = failing_once
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            await manager.decide_session(IDENTITY, "rejected")
            async with asyncio.timeout(2):
                while owing(store):
                    await asyncio.sleep(0.005)
            assert failures == [IDENTITY] and server.bound == {} and not worker.done()
        finally:
            worker.cancel()

    run(scenario, tmp_path)
    logged = [record.getMessage() for record in caplog.records]
    assert logged == ["Releasing rejected sessions failed (RuntimeError); retrying"]


def test_a_lost_answer_found_by_the_repeat_makes_a_later_approval_unbound(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = "applied"
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.lose_release_answer = None

        # The repeat learns that the first request had released the member.
        assert await manager.release_rejected(IDENTITY) == "none"
        assert server.bound == {} and owing(store) == []
        assert store.session_member_binding(SERVER, IDENTITY)["state"] == "unbound"
        assert await manager.decide_session(IDENTITY, "approved") == {
            "state": "approved", "binding": "unbound",
        }

    run(scenario, tmp_path)


async def not_retired(session):
    return False


def test_a_stale_request_record_never_settles_a_binding_the_session_made_since(tmp_path):
    """The reviewer's sequence: both answers lost, the session reconnects, then is rejected."""

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = "applied"  # The release lands at epoch 2, unanswered.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert (await manager.decide_session(IDENTITY, "approved"))["binding"] == "unbound"
        server.lose_release_answer = "dropped"  # The repeat's answer is lost too.
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.lose_release_answer = None
        assert store.sessions_owing_release()[0]["sent"] == (MEMBER, 1)

        # The approved session connects to its member again: bound at epoch 3.
        session = manager.sessions[IDENTITY]
        bound = await manager.connect_binding(session, MEMBER, not_retired)
        assert bound["binding_epoch"] == 3 and server.epoch == 3
        fresh = session.binding.member_token
        assert server.bound == {fresh: MEMBER}
        # The Server's confirmation of the newer binding ended the old request's record.
        assert owing(store) == [] and not manager.pending_release(IDENTITY)

        assert await manager.decide_session(IDENTITY, "rejected") == {
            "state": "rejected", "server_release": "pending",
        }
        assert await manager.release_rejected(IDENTITY) == "released"
        # What is released is what the Server holds now, at its own epoch.
        assert server.releases[-1] == (MEMBER, {"binding_epoch": 3, "owner_override": False})
        assert server.bound == {} and server.epoch == 4 and owing(store) == []
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["binding_epoch"]) == ("unbound", 4)

    run(scenario, tmp_path)


@pytest.mark.parametrize("decision", ["worker_repeat", "second_approval"])
@pytest.mark.parametrize("newer", ["later_epoch", "another_member"])
def test_a_record_left_beside_a_newer_binding_is_cleared_not_acted_on(tmp_path, decision, newer):
    """A Client that stopped between the Server's bind and its own confirmation."""

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = "applied"
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.lose_release_answer = None
        # The session bound again; the record of the old request was never cleared.
        member = MEMBER if newer == "later_epoch" else str(uuid4())
        server.bound = {"fresh-token": member}
        server.epochs[member] = 3
        store.save_session_member_binding(
            SERVER, IDENTITY, member_id=member, member_token="fresh-token",
            scope=session.scope, binding_epoch=3,
        )
        assert store.sessions_owing_release()[0]["sent"] == (MEMBER, 1)

        if decision == "second_approval":
            # The approval must not overwrite the newer binding as unbound.
            assert await manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
            saved = store.session_member_binding(SERVER, IDENTITY)
            assert (saved["state"], saved["member_id"], saved["binding_epoch"]) == ("bound", member, 3)
            assert not manager.sessions[IDENTITY].unbound and owing(store) == []
            assert server.bound == {"fresh-token": member}
            return
        # Still rejected: the worker drops the record without asking about it and
        # releases what the session's current credential holds.
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.releases[-1] == (member, {"binding_epoch": 3, "owner_override": False})
        assert len(server.releases) == 2
        assert server.bound == {} and owing(store) == []

    run(scenario, tmp_path)


@pytest.mark.parametrize("first_request", ["applied", "dropped"])
def test_the_repeat_is_still_made_beside_a_fresh_unconfirmed_credential(
    tmp_path, monkeypatch, first_request
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_QUIET_SECONDS", 0)

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = first_request
        assert await manager.release_rejected(IDENTITY) == "pending"
        server.lose_release_answer = None
        # The session had prepared a fresh credential to enroll with, not yet confirmed.
        # That proves nothing about the old binding, which the Server may still hold.
        store.save_session_member_binding(
            SERVER, IDENTITY, member_id=None, member_token="fresh-token", scope=session.scope,
        )

        # The repeat is made and answered. The answer is about the old request only.
        assert await manager.release_rejected(IDENTITY) == "pending"
        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})] * 2
        assert server.bound == {} and server.epoch == 2
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_token"]) == ("bound", "fresh-token")
        assert store.sessions_owing_release()[0]["sent"] is None
        # Its enrollment arrives late, and the worker finds and releases it.
        server.bound["fresh-token"] = MEMBER
        assert await manager.release_rejected(IDENTITY) == "released"
        assert server.bound == {} and owing(store) == []

    run(scenario, tmp_path)


def test_a_waiting_session_is_told_why_the_server_refuses_it(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        server.lose_release_answer = "dropped"
        assert await manager.release_rejected(IDENTITY) == "pending"
        await manager.decide_session(IDENTITY, "approved")
        session = manager.sessions[IDENTITY]

        assert (await manager.binding_status(session, not_retired))["server_release"] == "pending"
        with pytest.raises(ClientError) as refused:
            await manager.connect_binding(session, MEMBER, not_retired)
        assert refused.value.code == "conflict"
        explained = manager.explain_conflict(session, refused.value)
        assert explained.code == "conflict" and "still pending" in explained.message
        # Any other error, and a conflict with nothing pending, pass through unchanged.
        other = ClientError("binding_in_use", "held")
        assert manager.explain_conflict(session, other) is other

        server.lose_release_answer = None
        assert await manager.release_rejected(IDENTITY) == "released"
        assert (await manager.binding_status(session, not_retired))["server_release"] is None
        assert manager.explain_conflict(session, refused.value) is refused.value
        assert (await manager.connect_binding(session, MEMBER, not_retired))["binding_epoch"] == 3

    run(scenario, tmp_path)


def test_a_decision_and_a_bound_credential_each_restart_the_quiet_period(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)
    quiet = _bindings.REJECTED_RELEASE_QUIET_SECONDS

    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        session = await resolve(manager, install)
        token = session.binding.member_token
        await manager.decide_session(IDENTITY, "rejected")
        assert await manager.release_rejected(IDENTITY) == "pending"  # First refusal.

        # Approved and rejected again inside the period: the period starts over.
        clock.now += quiet - 10
        await manager.decide_session(IDENTITY, "approved")
        await manager.decide_session(IDENTITY, "rejected")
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


def test_unreadable_and_leftover_values_of_the_release_column(tmp_path):
    async def scenario(store):
        server = ReleaseServer()
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        await manager.decide_session(IDENTITY, "rejected")
        for value in ("sent:", "sent:only-a-member", f"sent:{MEMBER}:x", f"sent:{MEMBER}:1:2", "else"):
            store._db.execute("UPDATE sessions SET server_release = ?", (value,))
            store._db.commit()
            # Not a request record: a plain owed release.
            assert [row["sent"] for row in store.sessions_owing_release()] == [None]
        assert await manager.release_rejected(IDENTITY) == "released"

        # An older Client approved a session and left the owed release on its row.
        store._db.execute("UPDATE sessions SET state = 'approved', server_release = 'pending'")
        store._db.commit()
        assert owing(store) == [IDENTITY]
        assert await manager.release_rejected(IDENTITY) == "none"
        assert owing(store) == [] and len(server.releases) == 1

    run(scenario, tmp_path)
