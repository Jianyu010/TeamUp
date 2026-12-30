"""Owner release of an interrupted Codex mention batch (#951).

Contract: docs/modules/harness-delivery.md and mcp-client-v1.md at 7b7f604f11cf8e00c2e9635c41441dee6d28097c
(pull request 964), plus the Lab lead's addition of ``inspect_queue``. The tests drive the
delivery manager with the existing ``Rig``: a fake Server that records completions and refuses
unknown routes, the real Codex adapter over a fake app-server, and a ``NoticeStore`` on disk.
Nothing here talks to GitHub, Codex Desktop or a real Server.

Names the contract leaves open are the ones proposed on #951; they live in the block below.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import pytest
from teamup_client._ipc_operations import MCP_TOOL_NAMES
from teamup_client._notices import NoticeStore
from teamup_client.ipc import ClientError
from test_delivery import (
    IDENTITY,
    MEMBER,
    READY,
    ROOM,
    Rig,
    Server,
    codex_turn,
    notice,
)
from test_delivery import wake_history as _wake_history  # noqa: F401  (registered as a fixture below)


@pytest.fixture
def harness(_wake_history):  # noqa: F811
    """The fake Codex app-server, driver and binding view of ``test_delivery``."""
    return _wake_history


# --- names proposed on #951 (change here when the builder agrees otherwise) ------------------
SETTING = "codex_owner_release"  # Client setting, off by default
OWNER = "owner"  # the local Workspace owner the setting belongs to
REVIEW, RELEASE = "review_release", "release_chat"  # DeliveryManager methods; the Console routes forward to them
TABLE = "codex_owner_releases"  # local release record
# --- text fixed by the contract ------------------------------------------------------------------
DISABLED = "Owner release is disabled, so contact support if the chat remains blocked."
GUIDANCE = {
    "earlier_binding": "This chat is blocked by an earlier binding. Use the current chat and contact support.",
    "queue_pending": "Codex still has queued work. Ask the owner to inspect the queue in the original chat and wait for intended work to finish.",
    "queue_unknown": "The queue could not be verified. Ask the owner to check the Codex connection and refresh status.",
    "revision_uncertain": "TeamUp cannot bound the affected mentions. Keep the chat blocked and contact support.",
    "handling_pending": "Mention completion is unconfirmed. Ask the owner to check room access and review outstanding work.",
    "turn_uncertain": "TeamUp cannot tell whether the turn ended. Ask the owner to check all copies of the chat.",
}

OTHER_MEMBER = str(UUID(int=9))


class ReleaseServer(Server):
    """The fake Server with the existing completion read; any other route is a failure.
    ``after_completion`` runs after each completion the Client posts, so a test can change
    the world while the mentions are being completed."""

    def __init__(self):
        super().__init__()
        self.handled: set[int] = set()
        self.reads: list[str] = []
        self.after_completion = None

    async def request(self, method, path, token, *, query=None, body=None):
        if path.endswith("/completion"):
            event = int(path.split("/")[2])
            self.reads.append(path)
            return {"event_id": event, "handled": event in self.handled}
        answer = await super().request(method, path, token, query=query, body=body)
        if path.endswith("/complete"):
            self.handled.add(int(path.split("/")[2]))
            if self.after_completion is not None:
                self.after_completion()
        return answer


def digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


async def block(rig: Rig, harness, events=(30, 31), text="Original batch\n\n", damage=None,
               turn_status="interrupted", turn_text=None):
    """Leave ``events`` in an interrupted, unproven dispatch on the thread. ``damage`` runs
    after the slot exists and before the one observation, to build a damaged state."""
    for event in events:
        rig.store.record("scope", notice(event), "", epoch=rig.view.target.binding_epoch)
    slot = rig.store.begin_dispatch_slot(
        harness.thread, "scope", rig.view.target.binding_epoch, "mention-batch", events[0], True,
        ((events[0],), digest(text)),
    )
    slot = rig.store.confirm_batch(harness.thread, slot, "queued", "saved-receipt")
    for count in range(2, len(events) + 1):  # one acknowledged update per further mention
        candidate = rig.store.stage_batch(
            harness.thread, slot, tuple(events[:count]), digest(text),
        )
        rig.store.mark_batch_writing(harness.thread, candidate)
        slot = rig.store.confirm_batch(harness.thread, candidate, "queued")
    slot = rig.store.confirm_batch(harness.thread, slot, "in_flight")  # the input left the Client
    marker = slot.marker
    if damage is not None:
        damage(rig)
    harness.turns.append({**codex_turn(turn_text or text, client_id=f"teamup-wake-{marker}", status=turn_status), "itemsView": "full"})
    await rig.manager._settle_in_flight(rig.session)  # the turn does not prove the input
    assert rig.store.dispatch_slot(harness.thread) is not None
    assert rig.manager.wake_delivery(IDENTITY, READY)["state"] == "ambiguous"
    assert (await rig.hand_off(events[-1] + 1))[0] == "busy"
    return marker


def enabled(rig: Rig) -> Rig:
    """The Workspace owner has switched the setting on for this profile."""
    rig.store.codex_owner_release(OWNER, True)
    return rig


async def review(rig: Rig):
    return await getattr(rig.manager, REVIEW)(rig.session, OWNER)


async def release(rig: Rig, token: str, **flags):
    """``release_chat`` at the delivery boundary: a blocked answer, or the ClientError the
    Coordinator would turn into the blocked HTTP response for an upstream failure."""
    flags = {"no_turn_running": True, "responsibility": True, **flags}
    try:
        return await getattr(rig.manager, RELEASE)(rig.session, OWNER, token=token, **flags)
    except ClientError as error:
        return {"state": "blocked", "error": error.code}


def reason(rig: Rig) -> str:
    """The diagnosis lives in wake_delivery, not in a blocked answer."""
    return rig.manager.wake_delivery(IDENTITY, READY, release_enabled=True)["reason"]


def slot_gone(rig: Rig, harness) -> bool:
    return rig.store.dispatch_slot(harness.thread) is None


# --- the release itself --------------------------------------------------------------------------


def test_release_completes_outstanding_mentions_then_frees_the_chat_without_resending(
    tmp_path, harness,
):
    """U1, U2: A was answered, B is outstanding. The owner takes responsibility for B; the Client
    completes B as the member, frees the chat, and C is delivered once, never A or B again."""
    path = tmp_path / "notices"
    text = "Original batch\n\n"

    async def run():
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            rig.server.handled = {30}
            await block(rig, harness, text=text)
            listed = await review(rig)
            assert [m["event_id"] for m in listed["mentions"] if not m["handled"]] == ["31"]
            assert listed["eligible"] is True and listed["queue"] == "empty"
            done = await release(rig, listed["token"])
            assert done .get("released") is True
            # B completed as the bound member through the existing route; A untouched.
            assert (31, "complete") in rig.server.actions
            completed = [action[0] for action in rig.server.actions if action[1] == "complete"]
            assert completed == [31]  # only the outstanding mention, never the answered one
            assert slot_gone(rig, harness)
            assert rig.store.mention_handled("scope", 31)
            # Nothing was sent to Codex: no add, no interrupt, no resume.
            assert harness.adds == []
            # C waits no longer and is delivered exactly once.
            state, _ = await rig.hand_off(32)
            assert state in ("queued", "in_flight", "submitted")
            assert any(action[0] == 32 for action in rig.server.actions)
            assert len(harness.adds) == 1

    asyncio.run(run())


def test_release_is_blocked_while_a_completion_fails_and_only_the_owner_retries(
    tmp_path, harness,
):
    """U3: a completion that fails or is uncertain keeps the slot; the owner retries with a fresh
    confirmation; earlier completions stand."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            listed = await review(rig)
            rig.server.fail_completion = True
            done = await release(rig, listed["token"])
            assert done["state"] == "blocked" and "released" not in done
            assert not slot_gone(rig, harness)
            assert reason(rig) == "handling_pending"
            assert harness.adds == []
            rig.server.fail_completion = False
            again = await release(rig, listed["token"])  # the spent token: blocked again, nothing done
            assert again["state"] == "blocked"
            fresh = await review(rig)
            assert [m["event_id"] for m in fresh["mentions"] if not m["handled"]] == ["30", "31"]
            assert (await release(rig, fresh["token"])).get("released") is True

    asyncio.run(run())


def test_release_requires_a_fresh_confirmation_after_a_restart(tmp_path, harness):
    """U4 (a), (b): the journal holds the decision before the first write; a restart before the
    commit invalidates the confirmation, earlier completions stand, nothing is sent."""
    path = tmp_path / "notices"
    clock = [100.0]

    async def run():
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer(), clock=lambda: clock[0]))
            rig.server.handled = {30}
            await block(rig, harness)
            listed = await review(rig)
        # (a) restart before any completion: the token is invalid, nothing was completed.
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer(), clock=lambda: clock[0] + 1))
            rig.server.handled = {30}
            done = await release(rig, listed["token"])
            assert done["state"] == "blocked"
            assert not slot_gone(rig, harness)
            fresh = await review(rig)
            rig.server.fail_completion = True
            assert (await release(rig, fresh["token"]))["state"] == "blocked"
        # (b) restart after the failed attempt: the state is as recorded, a fresh review works.
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer(), clock=lambda: clock[0] + 2))
            rig.server.handled = {30}
            again = await review(rig)
            assert [m["event_id"] for m in again["mentions"] if not m["handled"]] == ["31"]
            assert (await release(rig, again["token"])).get("released") is True
            assert harness.adds == []

    asyncio.run(run())


def test_release_committed_before_a_restart_is_only_cleaned_up_afterwards(tmp_path, harness):
    """U4 (c), (d): once the local commit is made, a restart resumes cleanup only; the old input
    is never sent and the next mention is delivered once."""
    path = tmp_path / "notices"

    async def run():
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            assert (await release(rig, (await review(rig))["token"])).get("released") is True
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            assert slot_gone(rig, harness)
            assert rig.manager.wake_delivery(IDENTITY, READY)["state"] == "idle"
            state, _ = await rig.hand_off(32)
            assert state in ("queued", "in_flight", "submitted")
            assert len(harness.adds) == 1

    asyncio.run(run())


def test_confirmation_is_bound_to_the_slot_binding_and_handling_state(tmp_path, harness):
    """U5 (a), (c), (d): a receipt that arrives, a binding change or a settled slot invalidates
    the confirmation; nothing with a receipt is completed again."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            # (a) the outstanding mention gets its receipt after the review
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            listed = await review(rig)
            rig.server.handled = {31}
            done = await release(rig, listed["token"])
            assert done["state"] == "blocked"  # the snapshot changed: fresh confirmation needed
            assert (31, "complete") not in rig.server.actions
        with closing(sqlite3.connect(":memory:")) as db:
            # (c) the binding epoch changes after the review
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            listed = await review(rig)
            rig.view.target = replace(rig.view.target, binding_epoch=2)
            rig.session.binding_epoch = 2
            assert (await release(rig, listed["token"]))["state"] == "blocked"
            assert rig.manager.wake_delivery(IDENTITY, READY)["reason"] == "earlier_binding"

    asyncio.run(run())


def test_a_later_mention_outside_the_slot_does_not_invalidate_the_confirmation(tmp_path, harness):
    """U5 (b) as agreed: a mention that arrives after the interrupted batch is not part of the
    reviewed set; the confirmation stays valid and that mention is delivered after the release."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            listed = await review(rig)
            rig.store.record("scope", notice(32), "", epoch=1)  # arrives while the window is open
            assert (await release(rig, listed["token"])).get("released") is True
            assert [action[0] for action in rig.server.actions if action[1] == "complete"] == [30, 31]
            state, _ = await rig.hand_off(32)
            assert state in ("queued", "in_flight", "submitted")

    asyncio.run(run())


def test_release_is_refused_while_the_queue_has_items_or_cannot_be_read(monkeypatch, tmp_path, harness):
    """The queue rows: items pending, and a queue that cannot be read, both refuse release; the
    Client never retracts or resumes anything in Codex."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            token = (await review(rig))["token"]  # eligible while the queue is empty
            harness.queued.append({"id": "item-1", "input": "later work"})
            await rig.manager._settle_in_flight(rig.session)
            listed = await review(rig)
            assert listed["state"] == "blocked" and listed["eligible"] is False and listed["queue"] == "pending"
            assert "token" not in listed  # a refused review issues no token
            done = await release(rig, token)  # the queue is read again under the dispatch lock
            assert done["state"] == "blocked" and reason(rig) == "queue_pending"
            assert not slot_gone(rig, harness)
            harness.queued.clear()
            # The app-server stops answering: the queue is unknown, so release is refused.
            from contextlib import asynccontextmanager

            from teamup_harnesses import codex as codex_adapter

            @asynccontextmanager
            async def failing_rpc(command, *, home=None):
                async def request(method, params):
                    raise ConnectionError("app-server gone")
                yield request

            monkeypatch.setattr(codex_adapter, "_codex_rpc", failing_rpc)
            listed = await review(rig)
            assert listed["state"] == "blocked" and listed["queue"] == "unknown"
            done = await release(rig, token)
            assert done["state"] == "blocked" and reason(rig) == "queue_unknown"
            assert not slot_gone(rig, harness)
            assert harness.adds == []

    asyncio.run(run())


def test_release_is_refused_for_an_unbounded_mention_set(tmp_path, harness):
    """U11: without a manifest the set cannot be bounded; the owner sees the cause and the step."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            def lose_manifests(rig):
                # The manifests are lost (an interrupted upgrade, a damaged row): the set of
                # mentions that may have been in the input can no longer be bounded. The test
                # damages the row directly; no product path does.
                rig.store._db.execute(
                    "UPDATE codex_dispatch_slots SET confirmed = NULL, earlier = '[]', candidate = NULL"
                )

            await block(rig, harness, damage=lose_manifests)
            listed = await review(rig)
            assert listed["state"] == "blocked" and listed["eligible"] is False and "token" not in listed
            assert reason(rig) == "revision_uncertain"

    asyncio.run(run())


def test_a_later_mention_for_a_chat_that_is_not_attached_waits_and_nothing_is_sent(tmp_path, harness):
    """The other half of finding 3 (Lab lead, 05:46 UTC): the permission is there but the chat
    is not attached, so the next mention waits. Nothing is sent to Codex either way."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rig.view.target = replace(rig.view.target, wake_connected=False)
            assert (await release(rig, (await review(rig))["token"])).get("released") is True
            state, _ = await rig.hand_off(32)
            assert state == "waiting"
            assert harness.adds == []

    asyncio.run(run())


def test_release_stays_available_when_wake_permission_is_withdrawn(tmp_path, harness):
    """U7 as agreed: release delivers nothing, so it needs no wake permission; no wake is sent
    afterwards either."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rig.view.wake_allowed = lambda identity, notice: False  # wake permission withdrawn
            assert (await review(rig))["eligible"] is True
            assert (await release(rig, (await review(rig))["token"])).get("released") is True
            state, _ = await rig.hand_off(32)
            assert state == "not_allowed"
            assert harness.adds == []

    asyncio.run(run())


def test_a_second_interruption_needs_the_full_procedure_again(tmp_path, harness):
    """U12: after one release, a new interrupted batch blocks again and needs a fresh review and
    confirmation; the spent token is refused."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            first = (await review(rig))["token"]
            assert (await release(rig, first)).get("released") is True
            await block(rig, harness, events=(40, 41), text="Second batch\n\n")
            assert (await release(rig, first))["state"] == "blocked"
            second = await review(rig)
            assert [m["event_id"] for m in second["mentions"] if not m["handled"]] == ["40", "41"]
            assert (await release(rig, second["token"])).get("released") is True

    asyncio.run(run())


def test_a_single_tracked_mention_releases_the_same_way(tmp_path, harness):
    """U13 as agreed: a single tracked mention counts as a batch of one; the original attempt is
    settled and nothing is resent."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness, events=(30,))  # a tracked single mention is a batch of one
            listed = await review(rig)
            assert [m["event_id"] for m in listed["mentions"] if not m["handled"]] == ["30"]
            assert (await release(rig, listed["token"])).get("released") is True
            assert slot_gone(rig, harness)
            assert harness.adds == []

    asyncio.run(run())


# --- moving the member -----------------------------------------------------------------------------


def test_an_earlier_binding_slot_cannot_be_released_by_the_new_epoch(tmp_path, harness):
    """Move A to B and back to A: the slot of epoch 1 belongs to the earlier binding; the new
    epoch sees the generic row and cannot release it."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rig.view.target = replace(rig.view.target, binding_epoch=2)
            rig.session.binding_epoch = 2
            listed = await review(rig)
            assert listed["state"] == "blocked" and listed["eligible"] is False and "token" not in listed
            assert reason(rig) == "earlier_binding"
            assert not slot_gone(rig, harness)
            assert rig.server.actions == []  # nothing was read or completed for the old binding

    asyncio.run(run())


def test_a_different_member_bound_to_the_chat_sees_only_a_generic_block(tmp_path, harness):
    """Bind another member to the chat: a generic block only, no former member's details, and
    none of their mentions is read or completed."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            rig.view.target = replace(rig.view.target, member_id=OTHER_MEMBER, binding_epoch=2)
            rig.session.member_id = OTHER_MEMBER
            rig.session.binding_epoch = 2
            listed = await review(rig)
            assert listed["state"] == "blocked" and listed["eligible"] is False and "token" not in listed
            assert listed.get("mentions") in (None, [])  # never the former member's mentions
            assert "member_id" not in str(listed)
            assert reason(rig) == "earlier_binding"
            assert rig.server.reads == []  # the former member's completions were not queried

    asyncio.run(run())


def test_moving_after_partial_completion_keeps_receipts_and_fences_the_old_slot(tmp_path, harness):
    """Move after partial completion: confirmed receipts stand, the open confirmation is
    invalid, the old slot stays fenced, and only unhandled mentions remain for recovery."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            rig.server.handled = {30}
            await block(rig, harness)
            listed = await review(rig)
            rig.view.target = replace(rig.view.target, binding_epoch=2)
            rig.session.binding_epoch = 2
            assert (await release(rig, listed["token"]))["state"] == "blocked"
            assert not slot_gone(rig, harness)
            assert reason(rig) == "earlier_binding"

    asyncio.run(run())


# --- the record, the diagnostics and compatibility ---------------------------------------------------


def test_the_release_record_holds_no_prompt_text_or_secrets(tmp_path, harness):
    """U15: the journal records time, owner, binding, revision or attempt, event references and
    outcomes, and nothing else that could carry the input."""
    path = tmp_path / "notices"
    secret_text = "Original batch with a secret token sk-abc123\n\n"

    async def run():
        with closing(sqlite3.connect(path)) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness, text=secret_text)
            assert (await release(rig, (await review(rig))["token"])).get("released") is True

    asyncio.run(run())
    with closing(sqlite3.connect(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert TABLE in tables
        dump = "\n".join(str(row) for row in db.execute(f"SELECT * FROM {TABLE}"))
        assert "secret token" not in dump and "sk-abc123" not in dump and "token" not in dump.replace("codex_owner_releases", "")
        assert "30" in dump and "31" in dump


def test_no_mcp_tool_exposes_the_release() -> None:
    """Never expose release to an Agent, MCP or a Driver: the tool catalog gains nothing."""
    assert REVIEW not in MCP_TOOL_NAMES and RELEASE not in MCP_TOOL_NAMES
    assert not [name for name in MCP_TOOL_NAMES if "resend" in name]


def test_wake_delivery_names_each_reason_row_with_its_guidance(tmp_path, harness):
    """One case per ``reason`` row; the first applicable row wins and the guidance is the
    contract's text. No counts, event keys, content or identities are exposed."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer())
            await block(rig, harness)
            delivery = rig.manager.wake_delivery(IDENTITY, READY, release_enabled=True)
            assert delivery["state"] == "ambiguous"
            assert delivery["reason"] == "turn_uncertain" and delivery["action"] == GUIDANCE["turn_uncertain"]
            harness.queued.append({"id": "item-1", "input": "x"})
            await rig.manager._settle_in_flight(rig.session)  # the queue is read during observation
            delivery = rig.manager.wake_delivery(IDENTITY, READY, release_enabled=True)
            assert delivery["reason"] == "queue_pending" and delivery["action"] == GUIDANCE["queue_pending"]
            rig.view.target = replace(rig.view.target, binding_epoch=2)
            rig.session.binding_epoch = 2
            delivery = rig.manager.wake_delivery(IDENTITY, READY, release_enabled=True)
            assert delivery["reason"] == "earlier_binding" and delivery["action"] == GUIDANCE["earlier_binding"]
            for shown in (delivery,):
                assert set(shown) <= {"state", "unconfirmed", "poll", "reason", "action"}
                assert MEMBER not in str(shown) and ROOM not in str(shown) and "30" not in str(shown)

    asyncio.run(run())


def test_wake_delivery_appends_the_disabled_sentence_while_release_is_off(tmp_path, harness):
    """While the setting is off the row's guidance stays and exactly one sentence is appended."""

    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer())
            await block(rig, harness)
            delivery = rig.manager.wake_delivery(IDENTITY, READY)  # the setting is off by default
            assert delivery["action"] == f"{GUIDANCE['turn_uncertain']} {DISABLED}"

    asyncio.run(run())


def test_an_older_client_opens_a_store_with_a_release_record(tmp_path):
    """U8: a store with the new release record opens without error and reads work as before.
    This must already hold on the starting commit."""
    path = tmp_path / "notices"
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE} (scope TEXT, binding_epoch INTEGER, thread TEXT, "
            "events TEXT, outcome TEXT, at REAL, owner TEXT)"
        )
        db.execute(f"INSERT INTO {TABLE} VALUES ('scope', 1, 'thread', '[30, 31]', 'released', 1.0, 'owner')")
        db.commit()
    with closing(sqlite3.connect(path)) as db:
        store = NoticeStore(db)
        assert store.dispatch_slot("thread") is None
        assert not store.mention_handled("scope", 30)


def test_release_is_refused_while_the_setting_is_off(tmp_path, harness):
    """U9: with the setting off (the default) the review names the cause and nothing is completed."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer())
            await block(rig, harness)
            try:
                listed = await review(rig)
            except ClientError as error:  # the Coordinator answers the disabled refusal
                listed = {"state": "blocked", "code": error.code}
            assert listed.get("state") == "blocked"
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_an_edited_completed_input_with_a_bounded_set_can_be_released(tmp_path, harness):
    """Review finding 1 on pull request 971: a turn that completed with an edited input matches
    no saved manifest, so the slot stays unresolved. The contract calls such a slot eligible
    when its set is bounded and the queue is empty: the owner can release it."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness, turn_status="completed", turn_text="Edited batch\n\n")
            listed = await review(rig)
            assert listed["state"] == "ready" and listed["eligible"] is True and listed["queue"] == "empty"
            assert reason(rig) == "turn_uncertain"  # the card offers the review, not a queue problem
            assert (await release(rig, listed["token"])).get("released") is True
            assert slot_gone(rig, harness) and harness.adds == []

    asyncio.run(run())


def test_a_confirmation_does_not_cross_member_scopes_or_binding_epochs(tmp_path, harness):
    """Review of pull request 971: the contract binds a confirmation to the owner, the member
    scope, the binding epoch, the lease and the thread. Presented for another scope or epoch
    it is a stale confirmation and nothing is released."""
    async def run():
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(NoticeStore(db), view=harness.view, queue=harness.driver, server=ReleaseServer()))
            await block(rig, harness)
            token = (await review(rig))["token"]
            # Another session of the same Client: another identity with its own binding target.
            other = SimpleNamespace(**{**vars(rig.session), "identity": ("harness", "other-session")})
            other_target = replace(rig.view.target, scope="another-member-scope", binding_epoch=2)
            wake_target = rig.view.wake_target
            rig.view.wake_target = lambda identity: other_target if identity == other.identity else wake_target(identity)
            try:
                done = await getattr(rig.manager, RELEASE)(
                    other, OWNER, token=token, no_turn_running=True, responsibility=True,
                )
            except ClientError as error:  # refused at the boundary
                done = {"state": "blocked", "error": error.code}
            assert done["state"] == "blocked" and not done.get("released")
            assert not slot_gone(rig, harness)
            assert rig.server.actions == []  # no completion under the other identity

    asyncio.run(run())
