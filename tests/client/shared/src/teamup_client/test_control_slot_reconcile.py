"""A control slot of an earlier binding whose turn failed goes back to waiting (#1128, F15).

harness-delivery.md: a control notice that an earlier binding of the session took over and whose
turn failed releases its slot and waits again, so that a later mention can go out. It does so
whether the notice was read or not. A control slot of the current binding keeps today's rules.
"""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from teamup_client._notices import NoticeStore
from teamup_client._room_control_notices import wake_text
from test_delivery import (  # noqa: F401 - wake_history is the fixture of the harness
    ROOM,
    SENDER,
    DistinctServer,
    Rig,
    codex_turn,
    notice,
    originals,
    run_delivery,
    wake_history,
)

CONTROL = {
    "event_id": 30, "kind": "liveness_check", "room_id": ROOM,
    "text": "TeamUp check-in · msg-27 from Sender is still waiting for you.",
    "message_id": 27, "sender_member_id": SENDER,
}


def attempted(db):
    """Whether the control notice counts as attempted by the harness."""
    (value,) = db.execute(
        "SELECT harness_attempted FROM room_control_notices WHERE binding_scope = 'scope' AND event_id = 30"
    ).fetchone()
    return bool(value)


def stage(store, harness, *, earlier):
    """A read or unread control notice of event 30 whose turn failed, and a later mention."""
    store.record_room_notice("scope", CONTROL)
    slot = store.begin_dispatch_slot(harness.thread, "scope", 1, "control", 30, False)
    store.update_dispatch_slot(harness.thread, slot, "in_flight")
    store.record("scope", notice(31), "", epoch=1)
    harness.turns.append(codex_turn(wake_text(CONTROL, None), status="failed"))
    if earlier:
        harness.view.target = replace(harness.view.target, binding_epoch=2)
    return Rig(store, view=harness.view, server=DistinctServer(), queue=harness.driver)


@pytest.mark.parametrize("read", [False, True], ids=["not read", "read"])
def test_a_control_slot_of_an_earlier_binding_whose_turn_failed_goes_back_to_waiting(tmp_path, wake_history, read):  # noqa: F811
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            rig = stage(store, harness, earlier=True)
            if read:
                rig.manager.read_notifications(rig.session, 0, 50, codex_thread=harness.thread)
                assert store.dispatch_slot(harness.thread).notice_read
            assert not await rig.manager._settle_in_flight(rig.session), "the slot is still held"
            assert store.dispatch_slot(harness.thread) is None, "the slot is still held"
            assert not attempted(db), "the notice counts as attempted"
            await run_delivery(rig, harness, [31])
            assert originals(harness) == [31], "the later mention did not go out"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("read", "outstanding", "was_attempted"),
    [(False, True, False), (True, False, True)],
    ids=["not read", "read"],
)
def test_a_control_slot_of_the_current_binding_keeps_todays_rules(tmp_path, wake_history, read, outstanding, was_attempted):  # noqa: F811
    """The guard: a failed turn nobody read keeps the slot; a read one is submitted."""
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            rig = stage(store, harness, earlier=False)
            if read:
                rig.manager.read_notifications(rig.session, 0, 50, codex_thread=harness.thread)
            assert await rig.manager._settle_in_flight(rig.session) is outstanding
            assert (store.dispatch_slot(harness.thread) is not None) is outstanding
            assert attempted(db) is was_attempted

    asyncio.run(run())
