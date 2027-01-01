"""A room control whose turn failed, before and after the chat was bound again (#1128, F15).

Contract: docs/modules/harness-delivery.md, "Codex submission and turn correlation". A control of an earlier
binding waits again, also if the old chat has read it: nobody else brings it back, as the recovery from the
Server only knows mentions. The rig is the one of test_delivery.py.
"""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from teamup_client._notices import NoticeStore
from test_delivery import ROOM, SENDER, Rig

CHECK = {"event_id": 20, "kind": "liveness_check", "room_id": ROOM,
         "text": "TeamUp check-in · msg-5 from Sender is still waiting for you.", "message_id": 5}


def waiting(rig):
    return [notice["event_id"] for notice in rig.store.pending_room_notices("scope")]


def sent(rig):
    return ["-".join(marker.split("-")[:2]) for marker, _ in rig.queue.sent]


async def failed_control(db, *, read):
    """A check-in went out to the chat, which has read it or not, and then its turn failed."""
    rig = Rig(NoticeStore(db))
    rig.manager.enqueue_room_notice(rig.session, CHECK)
    await rig.manager._deliver_room_notices("token", rig.session)
    assert sent(rig) == ["control-20"]
    if read:
        rig.manager.read_notifications(rig.session, 0, 50, codex_thread="thread")
    assert bool(rig.store.dispatch_slot("thread").notice_read) is read
    rig.queue.status = "failed_turn"
    return rig


def bind_again(rig, **change):
    rig.view.target = replace(rig.view.target, **change)


@pytest.mark.parametrize("read", [False, True], ids=["unread", "read"])
def test_a_failed_control_of_an_earlier_binding_goes_out_again_and_blocks_nothing(tmp_path, read):
    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = await failed_control(db, read=read)
            bind_again(rig, binding_epoch=2)
            assert not await rig.manager._settle_in_flight(rig.session), "the old turn still holds the chat"
            assert rig.store.dispatch_slot("thread") is None
            assert waiting(rig) == [20], "nobody tells the new binding"
            assert rig.store.unread_room_notices("scope") == (0 if read else 1), "the read receipt changed"

            rig.queue.status = "queued"
            await rig.manager._deliver_room_notices("token", rig.session)
            assert sent(rig) == ["control-20", "control-20"]
            assert rig.store.dispatch_slot("thread").epoch == 2
            rig.queue.status = "completed"
            assert not await rig.manager._settle_in_flight(rig.session)
            assert waiting(rig) == [], "it would go out a third time"
            assert (await rig.hand_off(31))[0] == "in_flight", "the next mention is held"
            assert len(rig.queue.sent) == 3

    asyncio.run(run())


@pytest.mark.parametrize("read", [False, True], ids=["unread", "read"])
def test_a_failed_control_of_another_member_waits_for_that_member(tmp_path, read):
    """The chat is someone else now. The check-in is not theirs, but it must not hold their mentions."""
    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = await failed_control(db, read=read)
            bind_again(rig, scope="other")
            rig.store.remember_room("other", ROOM, "Release room")
            rig.store.remember_members("other", [{"member_id": SENDER, "role_description": "Sender"}])
            assert not await rig.manager._settle_in_flight(rig.session), "the old turn still holds the chat"
            assert waiting(rig) == [20]
            assert rig.store.pending_room_notices("other") == []
            assert (await rig.hand_off(31))[0] == "in_flight", "the next mention is held"

    asyncio.run(run())


@pytest.mark.parametrize("read", [False, True], ids=["unread", "read"])
def test_a_failed_control_of_the_current_binding_does_not_go_out_again(tmp_path, read):
    """Once it was read it is over. Unread, it keeps its place, as nothing proves what the turn did."""
    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = await failed_control(db, read=read)
            assert await rig.manager._settle_in_flight(rig.session) is not read
            assert (rig.store.dispatch_slot("thread") is None) is read
            assert waiting(rig) == []
            if not read:
                assert (await rig.hand_off(31))[0] == "busy"
            assert sent(rig) == ["control-20"]

    asyncio.run(run())
