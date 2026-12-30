"""Release guards of #951 that need the real code paths: the strict turn read, the number of
queue reads while the setting is off, and the Coordinator's owner and member checks.

Contract: issue 951 comments 8211325115 (strict turn read) and 8211275050 (decisions on the
review of pull request 971). The delivery tests reuse the ``Rig`` and the fake Codex app-server
of ``test_owner_release``; the Coordinator tests build the real ``Coordinator`` over that rig
with stand-ins only for the Server's member check and the signed-in account, so its own
``_release_actor``, ``_release_owner``, ``_release_enabled`` and ``_console_actor`` checks run.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace

import pytest
from teamup_client import _coordinator as coordinator_module
from teamup_client._coordinator import Coordinator
from teamup_client._notices import NoticeStore
from teamup_client.ipc import ClientError
from teamup_harnesses import codex as codex_adapter
from test_delivery import IDENTITY, MEMBER, Rig, codex_turn
from test_delivery import wake_history as _wake_history  # noqa: F401  (fixtures registered for this module)
from test_owner_release import (
    OTHER_MEMBER,
    OWNER,
    ReleaseServer,
    block,
    enabled,
    release,
    review,
    slot_gone,
)
from test_owner_release import harness as _harness  # noqa: F401

TOKEN = "e" * 64


@pytest.fixture
def harness(_harness):  # noqa: F811
    return _harness


def rpc_for(monkeypatch, *, queue=None, turns=None, fail_turns=False):
    """A fake app-server that answers the reads the release makes; ``turns`` defaults to the
    fixture's own turn list, ``queue`` to an empty queue."""
    calls: list[str] = []

    @asynccontextmanager
    async def rpc(command, *, home=None):
        async def request(method, params):
            calls.append(method)
            if method == "thread/read":
                return {"thread": {"id": params["threadId"]}}
            if method == "thread/queue/list":
                if queue is None:
                    return {"data": []}
                return queue(params) if callable(queue) else {"data": list(queue)}
            if method == "thread/turns/list":
                if fail_turns:
                    raise ConnectionError("turn list unreadable")
                data = turns if turns is not None else []
                return {"data": list(data)}
            raise AssertionError(method)
        yield request

    monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc)
    return calls


class WithoutInspectTurn:
    """A Driver that offers everything the fixture's does except the strict turn read."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        if name == "inspect_turn":
            raise AttributeError(name)
        return getattr(self._inner, name)


# --- the strict turn read at the release -------------------------------------------------------------------


def test_a_failed_turn_read_with_an_empty_queue_refuses_the_review(monkeypatch, harness):
    """The Lab lead's first special case: a failed read must never look like an interrupted turn."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rpc_for(monkeypatch, fail_turns=True)
            listed = await review(rig)
            assert listed == {"state": "blocked", "eligible": False}  # no queue field: the queue itself is fine
            assert reason_is(rig, "turn_uncertain")
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_another_turn_in_progress_refuses_the_review(monkeypatch, harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rpc_for(monkeypatch, turns=[{**codex_turn("someone else's work", client_id="other", status="inProgress"), "itemsView": "full"}, *harness.turns])
            listed = await review(rig)
            assert listed == {"state": "blocked", "eligible": False}
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_a_turn_that_starts_between_review_and_release_refuses_the_release(monkeypatch, harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            turns = list(harness.turns)
            rpc_for(monkeypatch, turns=turns)
            token = (await review(rig))["token"]
            turns.insert(0, {**codex_turn("started after the review", client_id="other", status="inProgress"), "itemsView": "full"})
            done = await release(rig, token)
            assert done["state"] == "blocked" and not done.get("released")
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_a_driver_without_the_turn_read_cannot_release(tmp_path, harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=WithoutInspectTurn(harness.driver), server=ReleaseServer()))
            await block(rig, harness)
            listed = await review(rig)
            assert listed == {"state": "blocked", "eligible": False}
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def reason_is(rig, expected: str) -> bool:
    return rig.manager.wake_delivery(IDENTITY, {"state": "ready", "poll": None, "rooms": None}, release_enabled=True)["reason"] == expected


# --- queue reads while the setting is off (finding 2) -------------------------------------------------------


def test_without_a_stuck_slot_the_queue_is_not_read(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer())  # setting off
            reads = []
            original = harness.driver.inspect_queue

            async def counting(address):
                reads.append(address)
                return await original(address)

            harness.driver.inspect_queue = counting
            await rig.manager._settle_in_flight(rig.session)  # one pass, nothing stuck
            assert reads == []

    asyncio.run(run())


def test_one_settle_pass_reads_the_queue_at_most_once_for_the_diagnostics(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer())  # setting off
            await block(rig, harness)
            reads = []
            original = harness.driver.inspect_queue

            async def counting(address):
                reads.append(address)
                return await original(address)

            harness.driver.inspect_queue = counting
            await rig.manager._settle_in_flight(rig.session)  # one pass over the stuck slot
            assert len(reads) <= 1, reads
            assert harness.adds == []

    asyncio.run(run())


# --- the Coordinator's own checks -------------------------------------------------------------------------


class Bindings:
    """What the Coordinator asks of the bindings for a release: the Console session, the
    signed-in state and the binding requirement."""

    secure_private = True

    def __init__(self, session):
        self.sessions = (session,) if session else ()
        self.leases = None
        self.signed_in_console = True
        self.account = OWNER
        self._session = session
        self.reads = 0
        self.switch_to = None
        self.switch_after = None

    def console_session(self, session_id):
        self.reads += 1
        if self.switch_to is not None and self.reads >= self.switch_after:
            return self.switch_to
        if self._session is not None and self._session.id == session_id:
            return self._session
        return None

    def require_binding(self, session):
        return None

    async def verify_console_account(self, *, include_session_status=False):
        """The signed-in account as the bindings see it; None when it cannot be verified."""
        return self.account


def console_session(rig, *, owner=OWNER, member=MEMBER):
    """The Console's view of the rig's session, with the fields the Coordinator checks."""
    return SimpleNamespace(**{
        **vars(rig.session),
        "id": "c" * 64,
        "member_id": member,
        "owner_id": owner,
        "binding": SimpleNamespace(member_token="token"),
    })


def coordinator(rig, session, *, signed_in=True, account=OWNER):
    """The real Coordinator over the rig; only the Server's member check and the signed-in
    account are stand-ins, because they are not the checks under test."""
    bindings = Bindings(session)
    bindings.signed_in_console = signed_in
    bindings.account = account if signed_in else None
    inbox = lifecycle = upstream = object()
    real = Coordinator(
        bindings, rig.manager, inbox, lifecycle, upstream, rig.store,
        sender=None, watcher=None, inbox_reader=None,
    )

    async def server_knows_the_member(session):
        return None

    real._verify_member = server_knows_the_member  # the Server's member check, not the guards
    return real, bindings


async def refused(coro, code):
    with pytest.raises(ClientError) as caught:
        await coro
    assert caught.value.code == code
    return caught.value


def test_the_owner_releases_their_own_chat_through_the_coordinator(harness):
    """The checks must let the real owner through, or the refusals below prove nothing."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig)
            real, _ = coordinator(rig, session)
            listed = await real.console_release_review(session.id)
            assert listed["state"] == "ready" and listed["eligible"] is True
            done = await real.console_release_chat(session.id, listed["token"], True, True)
            assert done.get("released") is True and slot_gone(rig, harness)

    asyncio.run(run())


def test_a_session_of_another_account_is_refused_at_review_and_release(harness):
    """Two accounts on one Client: signed in as A, a chat whose owner is B. Nothing is completed."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rig.store.codex_owner_release("owner-B", True)  # B has the setting on
            session = console_session(rig, owner="owner-B")
            real, _ = coordinator(rig, session, account="owner-A")
            await refused(real.console_release_review(session.id), "forbidden")
            await refused(real.console_release_chat(session.id, TOKEN, True, True), "forbidden")
            assert rig.server.actions == [] and not slot_gone(rig, harness)
            assert rig.server.reads == []  # B's mentions were not even queried

    asyncio.run(run())


def test_a_session_without_an_owner_is_refused(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig, owner=None)
            real, _ = coordinator(rig, session)
            await refused(real.console_release_review(session.id), "forbidden")
            await refused(real.console_release_chat(session.id, TOKEN, True, True), "forbidden")
            assert rig.server.actions == []

    asyncio.run(run())


def test_the_setting_off_for_the_owner_refuses_both_routes(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer())
            await block(rig, harness)
            session = console_session(rig)
            real, _ = coordinator(rig, session)
            await refused(real.console_release_review(session.id), "forbidden")
            await refused(real.console_release_chat(session.id, TOKEN, True, True), "forbidden")
            assert rig.server.actions == []

    asyncio.run(run())


def test_without_a_signed_in_account_nothing_is_reviewed_or_released(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig)
            real, _ = coordinator(rig, session, signed_in=False)
            await refused(real.console_release_review(session.id), "forbidden")
            await refused(real.console_release_chat(session.id, TOKEN, True, True), "forbidden")
            assert await real.console_codex_owner_release() == {"state": "unavailable"}
            assert rig.server.actions == []

    asyncio.run(run())


def test_a_member_change_during_the_release_check_is_refused_before_any_write(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig)
            real, bindings = coordinator(rig, session)
            # The second read of the Console session within one call, after the first check,
            # sees another member: the release is refused before any write.
            bindings.switch_to = console_session(rig, member=OTHER_MEMBER)
            for call in (
                lambda: real.console_release_review(session.id),
                lambda: real.console_release_chat(session.id, TOKEN, True, True),
            ):
                bindings.reads, bindings.switch_after = 0, 2  # the change happens inside this call
                await refused(call(), "member_identity_changed")
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_another_expected_member_is_refused_at_the_coordinator(harness):
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig)
            real, _ = coordinator(rig, session)
            token = coordinator_module.expected_actor.set((session.id, OTHER_MEMBER, session.revision, "token"))
            try:
                await refused(real.console_release_review(session.id), "member_identity_changed")
                await refused(real.console_release_chat(session.id, TOKEN, True, True), "member_identity_changed")
            finally:
                coordinator_module.expected_actor.reset(token)
            assert rig.server.actions == []

    asyncio.run(run())


# --- the three guards the review found untested (pull request 971, 06:59 UTC) ----------------------------


def test_a_local_sign_in_whose_account_cannot_be_verified_is_refused(harness):
    """The setting is on, so the refusal can only come from the verification of the account."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig)
            real, bindings = coordinator(rig, session)
            bindings.account = None  # signed in locally, but the account cannot be verified
            await refused(real.console_release_review(session.id), "forbidden")
            await refused(real.console_release_chat(session.id, TOKEN, True, True), "forbidden")
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_a_member_change_during_the_delivery_call_is_caught_by_the_check_after_it(harness):
    """The member is the same at every check before the call and changes while the release
    runs; only the check after the delivery call can notice it."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            session = console_session(rig)
            real, bindings = coordinator(rig, session)
            real_release = rig.manager.release_chat

            async def release_then_switch(*args, **kwargs):
                result = await real_release(*args, **kwargs)
                bindings.switch_to = console_session(rig, member=OTHER_MEMBER)
                bindings.switch_after = 0  # every later read sees the other member
                return result

            rig.manager.release_chat = release_then_switch
            await refused(real.console_release_chat(session.id, TOKEN, True, True), "member_identity_changed")

    asyncio.run(run())


def test_something_entering_the_queue_while_the_mentions_are_completed_keeps_the_slot(harness):
    """The queue was empty at the review and at the first check; a Codex item appears while the
    mentions are being completed. The completions stand, the final read of the queue sees the
    item, and the slot stays, as the contract says."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            token = (await review(rig))["token"]

            def enqueue():
                rig.server.after_completion = None  # only once
                harness.queued.append({"id": "late-item", "input": "typed while completing"})

            rig.server.after_completion = enqueue
            done = await release(rig, token)
            assert done["state"] == "blocked" and not done.get("released")
            assert rig.store.mention_handled("scope", 30) and rig.store.mention_handled("scope", 31)  # completions stand
            assert not slot_gone(rig, harness)  # the slot stays
            assert harness.adds == []

    asyncio.run(run())
