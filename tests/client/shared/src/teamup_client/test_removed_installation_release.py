"""Removing an installation from the configuration releases its sessions' members (#778)."""

import asyncio
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from teamup_client import _bindings
from teamup_client._config import Binding, Install
from teamup_client._notices import NoticeStore
from teamup_client._session_lifecycle import SessionLifecycle
from teamup_client.ipc import ClientError

from tests.client.shared.src.teamup_client.test_rejection_release import (
    IDENTITY,
    INSTALL,
    MEMBER,
    SERVER,
    SESSION,
    ReleaseServer,
    enrolled,
    manager_for,
    not_retired,
    owing,
    resolve,
    run,
)

OTHER = Install("other-installer", "claude-mac", auto_approve=True)
OTHER_IDENTITY = (OTHER.harness_instance_id, str(uuid4()))
OTHER_MEMBER = str(uuid4())


def state(store, identity=IDENTITY):
    return store.session(*identity)["state"]


async def worker_settles(manager, store):
    """Run the release worker until no release is owed."""
    worker = asyncio.create_task(manager.release_rejected_sessions())
    try:
        while owing(store):
            await asyncio.sleep(0.005)
    finally:
        worker.cancel()


def test_removing_an_installation_releases_the_members_its_sessions_hold(tmp_path):
    server = ReleaseServer()

    async def configured(store):
        manager, install = manager_for(store, server, installs=(INSTALL, OTHER))
        await enrolled(manager, install, server)
        other = await manager.resolve(
            OTHER_IDENTITY, OTHER, {"kind": "codex", "id": OTHER_IDENTITY[1]}
        )
        server.bound[other.binding.member_token] = OTHER_MEMBER

    async def removed(store):
        assert state(store) == "approved" and owing(store) == []
        manager, _ = manager_for(store, server, installs=(OTHER,))
        # The start records it, durably and before any Server request.
        assert state(store) == "rejected" and owing(store) == [IDENTITY]
        assert server.requests == [] and IDENTITY not in manager.sessions

        await worker_settles(manager, store)

        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
        saved = store.session_member_binding(SERVER, IDENTITY)
        assert (saved["state"], saved["member_id"], saved["binding_epoch"]) == ("unbound", MEMBER, 2)
        # The installation that is still configured keeps its session and its member.
        assert state(store, OTHER_IDENTITY) == "approved"
        assert OTHER_IDENTITY in manager.sessions
        assert list(server.bound.values()) == [OTHER_MEMBER]

    run(configured, tmp_path)
    run(removed, tmp_path)


def test_a_removed_installations_release_is_owed_across_restarts_until_the_server_takes_it(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_LIMIT_SECONDS", 0.02)
    server = ReleaseServer()

    async def configured(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)

    async def removed_while_the_server_is_away(store):
        server.fail = {"read": "unavailable"}
        manager, _ = manager_for(store, server, installs=())
        worker = asyncio.create_task(manager.release_rejected_sessions())
        try:
            while server.requests.count(("GET", "/members/me")) < 3:
                await asyncio.sleep(0.005)
        finally:
            worker.cancel()
        assert owing(store) == [IDENTITY] and server.releases == []

    async def restarted(store):
        server.fail = {}
        manager, _ = manager_for(store, server, installs=())
        assert owing(store) == [IDENTITY]
        await worker_settles(manager, store)
        assert server.bound == {} and server.epoch == 2
        assert len(server.releases) == 1

    async def restarted_again(store):
        requests = len(server.requests)
        manager, _ = manager_for(store, server, installs=())
        worker = asyncio.create_task(manager.release_rejected_sessions())
        await asyncio.sleep(0.1)
        worker.cancel()
        # Settled once, it is not asked about again.
        assert len(server.requests) == requests and state(store) == "rejected"

    for step in (configured, removed_while_the_server_is_away, restarted, restarted_again):
        run(step, tmp_path)


def test_an_installation_configured_again_finds_its_sessions_rejected_and_released(tmp_path):
    server = ReleaseServer()

    async def configured(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)

    async def removed(store):
        manager, _ = manager_for(store, server, installs=())
        await worker_settles(manager, store)

    async def configured_again(store):
        manager, install = manager_for(store, server)
        assert IDENTITY not in manager.sessions and state(store) == "rejected"
        with pytest.raises(ClientError) as declined:
            await resolve(manager, install)
        assert declined.value.code == "unauthorized"
        # The owner approves it like any rejected session; the member was released.
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        approved = manager.sessions[IDENTITY]
        assert approved.unbound and server.bound == {}
        assert (await manager.connect_binding(approved, MEMBER, not_retired))["binding_epoch"] == 3

    for step in (configured, removed, configured_again):
        run(step, tmp_path)


def test_approving_after_the_installation_returns_cancels_a_release_not_yet_made(tmp_path):
    server = ReleaseServer()

    async def configured(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)

    async def removed_while_the_server_is_away(store):
        server.fail = {"read": "unavailable"}
        manager, _ = manager_for(store, server, installs=())
        assert await manager.release_rejected(IDENTITY) == "pending"

    async def configured_again(store):
        server.fail = {}
        manager, install = manager_for(store, server)
        assert owing(store) == [IDENTITY]
        assert manager.decide_session(IDENTITY, "approved") == {"state": "approved"}
        assert owing(store) == [] and await manager.release_rejected(IDENTITY) == "none"
        session = await resolve(manager, install)
        # It resumes the member it still holds: nothing was sent.
        assert not session.unbound and server.releases == []
        assert list(server.bound.values()) == [MEMBER]

    for step in (configured, removed_while_the_server_is_away, configured_again):
        run(step, tmp_path)


def test_a_removed_installations_release_never_takes_a_binding_made_after_it_was_read(tmp_path):
    server = ReleaseServer()

    async def configured(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)

    async def removed(store):
        manager, _ = manager_for(store, server, installs=())

        def taken_by_another_session():
            # Between the read and the release the member is bound somewhere else.
            server.after_read = None
            server.bound = {"successor-token": MEMBER}
            server.epochs[MEMBER] = 2

        server.after_read = taken_by_another_session
        assert await manager.release_rejected(IDENTITY) == "pending"
        # The release named the epoch the Server reported, and the Server refused it.
        assert server.releases == [(MEMBER, {"binding_epoch": 1, "owner_override": False})]
        assert server.bound == {"successor-token": MEMBER} and server.epoch == 2
        assert owing(store) == [IDENTITY]

    run(configured, tmp_path)
    run(removed, tmp_path)


def test_sessions_of_a_removed_installation_that_hold_nothing_owe_nothing(tmp_path):
    server = ReleaseServer()
    pending = (IDENTITY[0], "never-approved")
    retired = (IDENTITY[0], "retired")

    async def configured(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        # Released by an earlier rejection, then approved again: approved and unbound.
        manager.decide_session(IDENTITY, "rejected")
        assert await manager.release_rejected(IDENTITY) == "released"
        manager.decide_session(IDENTITY, "approved")
        store.add_session(*pending, "pending-token", "pending")
        store.add_session(*retired, "retired-token", "approved")
        store.retire_session(
            SERVER, retired, "retired-scope", "codex",
            {"member_id": str(uuid4()), "role_description": "Retired."},
        )
        server.requests.clear()

    async def removed(store):
        manager, _ = manager_for(store, server, installs=())
        # Its own records show the released session unbound: rejected, nothing owed.
        assert state(store) == "rejected" and owing(store) == []
        # A session that was never approved never reached the Server; a retired
        # member has no binding. Neither record is changed.
        assert state(store, pending) == "pending" and state(store, retired) == "approved"
        worker = asyncio.create_task(manager.release_rejected_sessions())
        await asyncio.sleep(0.1)
        worker.cancel()
        assert server.requests == []

    run(configured, tmp_path)
    run(removed, tmp_path)


def test_a_session_row_that_a_static_binding_now_names_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(_bindings, "REJECTED_RELEASE_RETRY_SECONDS", 0.01)
    server = ReleaseServer()
    static = Binding("static-key", "static-token", IDENTITY[0], SESSION, harness="codex")
    owed = (IDENTITY[0], "rejected-earlier")
    owed_static = Binding("static-key-2", "static-token-2", *owed, harness="codex")

    async def configured(store):
        manager, install = manager_for(store, server)
        await enrolled(manager, install, server)
        store.add_session(*owed, "owed-token", "approved")
        server.fail = {"read": "unavailable"}
        assert manager.decide_session(owed, "rejected")["server_release"] == "pending"
        server.fail = {}

    async def replaced_by_static_bindings(store):
        server.bound["static-token"] = OTHER_MEMBER
        manager, _ = manager_for(store, server, installs=(), bindings=(static, owed_static))
        # The records kept under this identity are the static binding's now, so a
        # release worked out from them could hit the static binding's member.
        assert state(store) == "approved" and owing(store) == [owed]
        worker = asyncio.create_task(manager.release_rejected_sessions())
        await asyncio.sleep(0.1)
        worker.cancel()
        assert server.releases == [] and ("GET", "/members/me") not in server.requests
        assert server.bound["static-token"] == OTHER_MEMBER
        assert IDENTITY in manager.sessions  # The static session itself is loaded.

    run(configured, tmp_path)
    run(replaced_by_static_bindings, tmp_path)


def warnings(caplog):
    """The owner-facing warnings written since the last call."""
    found = [
        record.getMessage() for record in caplog.records if record.name == _bindings.__name__
    ]
    caplog.clear()
    return found


def notice(installation, count):
    return (
        f"Installation '{installation}' is not in the Client configuration, so {count} approved "
        "session(s) lost approval. If you add it back, approve each session again with "
        "teamup-client sessions."
    )


async def two_enrolled(manager, install, server):
    """Two approved sessions of one installation, each with its own member."""
    await enrolled(manager, install, server)
    second = (IDENTITY[0], str(uuid4()))
    session = await manager.resolve(second, install, {"kind": "codex", "id": second[1]})
    server.bound[session.binding.member_token] = OTHER_MEMBER
    return second


def test_every_session_of_a_removed_installation_is_released(tmp_path):
    server = ReleaseServer()
    seen = {}

    async def configured(store):
        seen["second"] = await two_enrolled(*manager_for(store, server), server)

    async def removed(store):
        manager, _ = manager_for(store, server, installs=())
        both = sorted([IDENTITY, seen["second"]])
        assert [state(store, identity) for identity in both] == ["rejected", "rejected"]
        assert owing(store) == both
        await worker_settles(manager, store)
        assert server.bound == {}
        assert sorted(member for member, _ in server.releases) == sorted([MEMBER, OTHER_MEMBER])

    run(configured, tmp_path)
    run(removed, tmp_path)


def test_the_owner_is_told_once_which_installation_lost_how_many_approvals(tmp_path, caplog):
    server = ReleaseServer()
    secrets = set()

    async def configured(store):
        manager, install = manager_for(store, server, installs=(INSTALL, OTHER))
        await two_enrolled(manager, install, server)
        await manager.resolve(OTHER_IDENTITY, OTHER, {"kind": "codex", "id": OTHER_IDENTITY[1]})
        # Neither of these had an approval to lose.
        store.add_session(IDENTITY[0], "never-approved", "pending-token", "pending")
        store.add_session("only-pending", "never-approved", "other-token", "pending")
        for row in store.sessions():
            secrets.update((row["member_token"], row["session_key"]))
        assert warnings(caplog) == []

    async def removed(store):
        manager_for(store, server, installs=())
        found = warnings(caplog)
        assert found == [notice(OTHER_IDENTITY[0], 1), notice(IDENTITY[0], 2)]
        assert not any(secret in text for text in found for secret in secrets)
        assert MEMBER not in "".join(found)

    async def nothing_more_to_end(store):
        manager_for(store, server, installs=())
        manager_for(store, server, installs=(INSTALL, OTHER))
        assert warnings(caplog) == []

    async def removed_again(store):
        # Approved again and removed again: that approval is lost now.
        manager, _ = manager_for(store, server)
        manager.decide_session(IDENTITY, "approved")
        manager_for(store, server, installs=())
        assert warnings(caplog) == [notice(IDENTITY[0], 1)]

    for step in (configured, removed, nothing_more_to_end, removed_again):
        run(step, tmp_path)


def test_an_installation_id_cannot_break_out_of_its_line_in_the_notice(tmp_path, caplog):
    async def scenario(store):
        store.add_session("codex\n\x1b[31mmac", "session", "token", "approved")
        manager_for(store, ReleaseServer(), installs=())
        assert warnings(caplog) == [notice(r"codex\n\x1b[31mmac", 1)]

    run(scenario, tmp_path)


@pytest.mark.parametrize("failing", ["decide_session", "delete_session_lease"])
def test_a_start_that_fails_partway_still_tells_the_owner_what_it_ended(
    tmp_path, monkeypatch, caplog, failing
):
    server = ReleaseServer()

    async def configured(store):
        await two_enrolled(*manager_for(store, server), server)

    async def fails_at_the_second_session(store):
        real, calls = getattr(NoticeStore, failing), []

        def busy(self, *args):
            calls.append(args)
            if len(calls) == 2:
                raise sqlite3.OperationalError("database is locked")
            return real(self, *args)

        with monkeypatch.context() as patch:
            patch.setattr(NoticeStore, failing, busy)
            with pytest.raises(sqlite3.OperationalError):
                manager_for(store, server, installs=())
        ended = len(owing(store))
        assert ended == (1 if failing == "decide_session" else 2)
        assert warnings(caplog) == [notice(IDENTITY[0], ended)]
        manager_for(store, server, installs=())
        assert len(owing(store)) == 2
        assert warnings(caplog) == [notice(IDENTITY[0], 1)] * (2 - ended)

    run(configured, tmp_path)
    run(fails_at_the_second_session, tmp_path)


def test_the_rejection_and_the_release_it_owes_are_recorded_in_one_transaction(tmp_path):
    server = ReleaseServer()

    async def configured(store):
        await enrolled(*manager_for(store, server), server)

    async def removed(store):
        path = store._db.execute("PRAGMA database_list").fetchone()[2]
        recorded = []

        def committed(_statement):
            # What a Client started after a crash at this point would find.
            with closing(sqlite3.connect(path)) as reader:
                recorded.append(
                    reader.execute("SELECT state, server_release FROM sessions").fetchone()
                )

        store._db.set_trace_callback(committed)
        manager_for(store, server, installs=())
        store._db.set_trace_callback(None)
        assert set(recorded) == {("approved", None), ("rejected", "pending")}

    run(configured, tmp_path)
    run(removed, tmp_path)


def test_a_start_does_not_scan_every_owed_release_for_each_session_it_rejects(
    tmp_path, monkeypatch
):
    server = ReleaseServer()
    real, scans = NoticeStore.sessions_owing_release, []

    def counted(self):
        scans.append(None)
        return real(self)

    async def scenario(store):
        monkeypatch.setattr(NoticeStore, "sessions_owing_release", counted)
        grown = []
        for sessions in (1, 20):
            for number in range(sessions):
                store.add_session(
                    f"removed-{sessions}", f"s{number}", f"t{sessions}-{number}", "approved"
                )
            scans.clear()
            manager_for(store, server, installs=())
            grown.append(len(scans))
        assert grown[0] == grown[1]
        assert len(owing(store)) == 21

    run(scenario, tmp_path)


class RetirementServer(ReleaseServer):
    """Also answers the member's own retirement routes."""

    generation = "generation-1"
    retirement = None
    reachable = False

    async def request(self, method, path, token, **kwargs):
        if path == "/sync/capabilities":
            return {"version": 1, "server_generation": self.generation}
        if path not in {"/members/me/retirement", "/members/me/retire"}:
            return await super().request(method, path, token, **kwargs)
        self.requests.append((method, path))
        if not self.reachable:
            raise ClientError("unavailable", "no answer")
        if method == "POST":
            self.retire(token)
        if self.retirement is None:
            raise ClientError("not_found", "not retired")
        return self.retirement

    def retire(self, token):
        self.retirement = {
            "member_id": self.bound.pop(token), "role_description": "Retires.",
            "retired": True, "server_generation": self.generation,
        }


@pytest.mark.parametrize(
    ("reached_the_server", "taken_over"), [(False, False), (True, False), (False, True)]
)
def test_a_pending_retirement_survives_the_removal_and_completes(
    tmp_path, caplog, reached_the_server, taken_over
):
    server = RetirementServer()
    seen = {}

    def lifecycle(manager, store):
        return SessionLifecycle(manager, server, store)

    async def configured(store):
        manager, install = manager_for(store, server)
        if taken_over:
            # The member was another session's first, so its records, and with them the
            # retirement, are kept under that session's scope and a later credential.
            earlier = (IDENTITY[0], str(uuid4()))
            first = await manager.resolve(earlier, install, {"kind": "codex", "id": earlier[1]})
            server.bound[first.binding.member_token] = MEMBER
            server.listed = [{
                "member_id": MEMBER, "binding_epoch": 1,
                "bound_harness": earlier[0], "bound_session_key": earlier[1],
            }]
            await manager.release_binding(first, not_retired, owner=True)
            await manager.connect_binding(await resolve(manager, install), MEMBER, not_retired)
            second = seen["second"] = (IDENTITY[0], str(uuid4()))
            other = await manager.resolve(second, install, {"kind": "codex", "id": second[1]})
            server.bound[other.binding.member_token] = OTHER_MEMBER
            server.releases.clear()
        else:
            seen["second"] = await two_enrolled(manager, install, server)
        session = manager.sessions[IDENTITY]
        await manager.confirm_member(session, {"member_id": MEMBER}, "owner")
        manager.begin_retirement(session, server.generation)
        if reached_the_server:
            server.retire(session.binding.member_token)  # Only its answer was lost.

    async def removed(store):
        manager, _ = manager_for(store, server, installs=())
        # As after a refused owner rejection, nothing about this session changed.
        assert state(store) == "approved" and IDENTITY not in manager.sessions
        assert owing(store) == [seen["second"]]
        # The session the member was taken over from lost its approval too.
        assert warnings(caplog) == [notice(IDENTITY[0], 2 if taken_over else 1)]
        await worker_settles(manager, store)
        assert server.releases == [(OTHER_MEMBER, {"binding_epoch": 1, "owner_override": False})]
        assert (MEMBER in server.bound.values()) is not reached_the_server
        # Nothing asks about the retirement while the installation is absent.
        assert not any("retire" in path for _, path in server.requests)

    async def configured_again(store):
        manager, _ = manager_for(store, server)
        session, sessions = manager.sessions[IDENTITY], lifecycle(manager, store)
        assert manager.suspended(session) and not session.unbound
        assert next(
            row["state"] for row in sessions.session_report() if row["session_key"] == SESSION
        ) == "retirement_pending"
        server.reachable = True
        if reached_the_server:
            assert await sessions.sync_retirement(session)
        else:
            # Asking the Server is not enough: the request has to be made again.
            assert not await sessions.sync_retirement(session)
            assert (await sessions.retire(session))["retired"] is True
        assert IDENTITY in manager.retired and MEMBER not in server.bound.values()

    async def removed_after_it_completed(store):
        manager_for(store, server, installs=())
        assert owing(store) == [] and warnings(caplog) == []

    for step in (configured, removed, configured_again, removed_after_it_completed):
        run(step, tmp_path)
