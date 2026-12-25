"""Removing an installation from the configuration releases its sessions' members (#778)."""

import asyncio
from uuid import uuid4

import pytest
from teamup_client import _bindings
from teamup_client._config import Binding, Install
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
