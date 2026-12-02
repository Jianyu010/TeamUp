import asyncio
import sqlite3
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest
from teamup_client._binding_types import BindingTransition, Lease, WakeTarget
from teamup_client._delivery import DeliveryManager
from teamup_client._notices import NoticeStore
from teamup_client.ipc import ClientError

ROOM, MEMBER, SENDER = (str(UUID(int=n)) for n in (1, 2, 3))
IDENTITY = ("harness", "session")


def notice(event):
    return {
        "event_id": event,
        "room_id": ROOM,
        "sender_member_id": SENDER,
        "message_id": event,
    }


class BindingView:
    def __init__(self):
        self.target = WakeTarget(
            IDENTITY,
            MEMBER,
            "token",
            "scope",
            1,
            1,
            True,
            Lease("codex", "thread"),
            "codex",
        )

    def wake_target(self, identity):
        return self.target

    def require_session_binding(self, identity, revision=None):
        if revision is not None and revision != self.target.revision:
            raise ClientError("binding_changed", "Session changed")

    async def verify_session_member(self, identity):
        return {"member_id": MEMBER, "binding_epoch": self.target.binding_epoch}

    def wake_allowed(self, identity, value):
        return self.target.wake_connected

    def record_wake_outcome(self, identity, state):
        pass


class Server:
    def __init__(self):
        self.actions = []
        self.events = []
        self.fail_completion = False

    async def request(self, method, path, token, *, query=None, body=None):
        if path.endswith("/messages"):
            event = query["after"] + 1
            return {
                "messages": [{"message_id": event, "text": "ping"}],
                "delivery_board": {
                    "version": 1,
                    "rules": "rules",
                    "protocol": "protocol",
                },
            }
        if path.endswith("/wake-attempt"):
            event = int(path.split("/")[2])
            self.actions.append((event, body["action"], body["binding_epoch"]))
            return {"event_id": event}
        if path.endswith("/complete"):
            event = int(path.split("/")[2])
            self.actions.append((event, "complete"))
            if self.fail_completion:
                raise ClientError("unavailable", "Connection lost")
            return {"event_id": event}
        if path == "/inbox":
            assert query["unprocessed"] == "true"
            return {
                "events": [e for e in self.events if e["event_id"] > query["after"]][
                    : query["limit"]
                ]
            }
        if path == f"/rooms/{ROOM}":
            return {"room_id": ROOM, "name": "Release room"}
        raise AssertionError(path)


class Queue:
    delivery_mode = "queue"

    def __init__(self):
        self.sent = []
        self.status = "queued"
        self.submit_result = "in_flight"

    async def submit_tracked(self, address, event, text):
        self.sent.append((event, text))
        return {"status": self.submit_result, "submission_id": "codex-item"}

    async def inspect_in_flight(self, address, event, submission, *, retract=False):
        if retract and self.status == "queued":
            return "retracted"
        return self.status


class Rig:
    def __init__(self, store, *, view=None, server=None, queue=None):
        self.view = view or BindingView()
        self.store = store
        self.server = server or Server()
        self.queue = queue or Queue()
        self.session = SimpleNamespace(
            identity=IDENTITY,
            member_id=MEMBER,
            binding=SimpleNamespace(member_token="token"),
            binding_epoch=self.view.target.binding_epoch,
            scope="scope",
            revision=self.view.target.revision,
            harness_changed=asyncio.Event(),
            notices_changed=asyncio.Event(),
            turn_settled=asyncio.Event(),
            identity_ready=asyncio.Event(),
            contact=SimpleNamespace(pending=None),
        )
        self.session.identity_ready.set()
        store.remember_room("scope", ROOM, "Release room")
        store.remember_members(
            "scope", [{"member_id": SENDER, "role_description": "Sender"}]
        )
        self.manager = DeliveryManager(
            self.view,
            self.server,
            store,
            SimpleNamespace(emit=lambda n: None),
            None,
            {"codex": self.queue},
            rebind_hold_seconds=0,
        )

    async def hand_off(self, event):
        return await self.manager._hand_off("token", self.session, notice(event))


def test_read_stop_and_completed_turn_do_not_handle_a_mention(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        for event in (4, 5):
            rig.manager.enqueue_mention(rig.session, notice(event), "")
        await rig.hand_off(4)
        assert rig.manager.read_notifications(rig.session, 0, 100)["notifications"] == [
            notice(4),
            notice(5),
        ]
        rig.manager.note_session_activity(
            rig.session, "turn_settled", {"outcome": "completed"}
        )
        assert await rig.manager._settle_in_flight(rig.session)
        assert (await rig.hand_off(5))[0] in ("busy", "waiting")
        assert [int(marker.split("-")[0]) for marker, _ in rig.queue.sent] == [4]
        rig.queue.status = "completed"
        assert not await rig.manager._settle_in_flight(rig.session)
        assert rig.server.actions == [(4, "reserve", 1), (4, "settle", 1)]
        await rig.hand_off(5)
        assert [int(marker.split("-")[0]) for marker, _ in rig.queue.sent] == [4, 5]
        rig.server.fail_completion = True
        with pytest.raises(ClientError, match="Connection lost"):
            await rig.manager.complete_mentions(rig.session, [4])
        rig.server.fail_completion = False
        await rig.manager.complete_mentions(rig.session, [4])
        assert rig.server.actions[-2:] == [(4, "complete"), (4, "complete")]

    asyncio.run(run())


def test_restart_with_unknown_submission_holds_one_slot(tmp_path):
    async def run():
        path = tmp_path / "notices"
        db = sqlite3.connect(path)
        rig = Rig(NoticeStore(db))
        rig.queue.submit_result = "unknown"
        rig.queue.status = "unsupported"
        for event in (4, 5):
            rig.manager.enqueue_mention(rig.session, notice(event), "")
        await rig.hand_off(4)
        db.close()
        after = Rig(
            NoticeStore(sqlite3.connect(path)), server=rig.server, queue=rig.queue
        )
        assert await after.manager._settle_in_flight(after.session)
        await after.hand_off(5)
        assert [int(marker.split("-")[0]) for marker, _ in rig.queue.sent] == [4]
        await after.manager.complete_mentions(after.session, [4])
        assert not await after.manager._settle_in_flight(after.session)
        await after.hand_off(5)
        assert [int(marker.split("-")[0]) for marker, _ in rig.queue.sent] == [4, 5]

    asyncio.run(run())


def test_handoff_recovers_seen_ping_and_marks_only_ambiguous_input(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        old = rig.view.target
        for event in (7, 8):
            rig.manager.enqueue_mention(rig.session, notice(event), "")
        rig.manager.read_notifications(rig.session, 0, 100)
        await rig.hand_off(7)
        rig.queue.status = "failed_turn"
        rig.manager.on_binding_transition(
            BindingTransition("hold", MEMBER, "scope", 1, IDENTITY)
        )
        await rig.manager.prepare_unbind(old)
        assert (await rig.hand_off(8))[0] in ("busy", "waiting")
        new = replace(
            old,
            identity=("next", "session"),
            binding_epoch=2,
            revision=2,
            lease=Lease("codex", "next-thread"),
        )
        rig.view.target = new
        rig.session.identity, rig.session.binding_epoch, rig.session.revision = (
            new.identity,
            2,
            2,
        )
        rig.server.events = [
            {
                "event_id": i,
                "kind": "mention",
                "wake_ambiguous": i == 7,
                "message": {**notice(i), "text": "ping"},
            }
            for i in (7, 8)
        ]
        rig.manager.on_binding_transition(
            BindingTransition("verified", MEMBER, "scope", 2, new.identity)
        )
        await rig.manager.sync_notifications(rig.session)
        assert [
            (n["event_id"], bool(n["redeliver_count"]))
            for n in rig.store.undecided("scope", epoch=2)
        ] == [(7, True), (8, False)]
        assert [
            v["event_id"]
            for v in rig.manager.read_notifications(rig.session, 8, 10)["notifications"]
        ] == [7, 8]

    asyncio.run(run())


def test_fallback_control_and_mentions_share_one_slot(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.queue.status = "unsupported"
        control_id = 30
        control = {"event_id": control_id, "kind": "idle_check", "room_id": ROOM}
        rig.manager.enqueue_room_notice(rig.session, control)
        # Reading before submission cannot release a later queue attempt.
        rig.manager.read_notifications(rig.session, 0, 50)
        state = await rig.manager._submit(
            rig.view.target,
            rig.queue,
            "control",
            control_id,
            "Control notice",
            permitted=lambda: True,
        )
        assert state == "in_flight"
        rig.manager.enqueue_mention(rig.session, notice(31), "")
        assert (await rig.hand_off(31))[0] == "busy"
        assert await rig.manager._settle_in_flight(rig.session)
        rig.manager.read_notifications(rig.session, control_id, 50)
        assert await rig.manager._settle_in_flight(rig.session)
        rig.manager.read_notifications(rig.session, 0, 50)
        assert not await rig.manager._settle_in_flight(rig.session)
        assert (await rig.hand_off(31))[0] == "in_flight"
        assert rig.queue.sent[0][0].startswith("control-30-")
        assert rig.queue.sent[1][0].startswith("31-")

    asyncio.run(run())


def test_hold_during_reservation_fences_submission_and_rollback_retries(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.manager.enqueue_mention(rig.session, notice(4), "")
        arrived, resume = asyncio.Event(), asyncio.Event()
        original = rig.server.request

        async def pause_request(method, path, token, **kwargs):
            receipt = await original(method, path, token, **kwargs)
            if path.endswith("/wake-attempt") and kwargs["body"]["action"] == "reserve":
                arrived.set()
                await resume.wait()
            return receipt

        rig.server.request = pause_request
        attempt = asyncio.create_task(rig.hand_off(4))
        await asyncio.wait_for(arrived.wait(), 2)
        rig.manager.on_binding_transition(
            BindingTransition("hold", MEMBER, "scope", 1, IDENTITY)
        )
        prepare = asyncio.create_task(rig.manager.prepare_unbind(rig.view.target))
        await asyncio.sleep(0)
        assert not prepare.done()
        resume.set()
        assert (await attempt)[0] == "waiting"
        await prepare
        assert rig.queue.sent == []
        assert rig.server.actions == [(4, "reserve", 1), (4, "retract", 1)]
        rig.manager.on_binding_transition(
            BindingTransition("verified", MEMBER, "scope", 1, IDENTITY)
        )
        assert (await rig.hand_off(4))[0] == "in_flight"

    asyncio.run(run())


def test_uncertain_turn_reply_for_other_room_cannot_free_fallback_slot(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.queue.status = "unsupported"
        rig.manager.enqueue_mention(rig.session, notice(9), "")
        await rig.hand_off(9)
        for room, busy in ((str(UUID(int=99)), True), (ROOM, False)):
            message = {"client_message_id": "wake-9", "room_id": room}
            rig.manager.note_session_activity(
                rig.session, "send_message", message, message
            )
            assert await rig.manager._settle_in_flight(rig.session) is busy

    asyncio.run(run())


def test_recovered_denied_ping_is_rechecked_only_if_readable_and_unhandled(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.view.target = replace(rig.view.target, binding_epoch=3, revision=2)

        def recovered(event):
            return {
                "event_id": event,
                "kind": "mention",
                "message": {**notice(event), "text": "ping"},
            }

        rig.server.events = [recovered(i) for i in (4, 5, 6)]
        await rig.manager.sync_notifications(rig.session)
        for event in (4, 5, 6):
            rig.store.set_harness_state("scope", event, "not_allowed", epoch=3)
        await rig.manager.complete_mentions(rig.session, [6])
        # 5 became inaccessible, and 6 is already handled. 4 is still recoverable.
        rig.server.events = [recovered(4)]
        rig.manager.wake_policy_changed(rig.session)
        await rig.manager.sync_notifications(rig.session)
        assert [row["event_id"] for row in rig.store.undecided("scope", epoch=3)] == [4]

    asyncio.run(run())


def test_retry_after_lost_retract_response_keeps_attempt_numbers_across_restart(
    tmp_path,
):
    async def run():
        path = tmp_path / "notices"
        db = sqlite3.connect(path)
        rig = Rig(NoticeStore(db))
        rig.manager.enqueue_mention(rig.session, notice(4), "")
        sent_actions = []
        request = rig.server.request

        async def lose_first_response(method, route, token, **kwargs):
            receipt = await request(method, route, token, **kwargs)
            if route.endswith("/wake-attempt"):
                body = kwargs["body"]
                sent_actions.append((body["action"], body["attempt"]))
                if sent_actions == [("reserve", 1), ("retract", 1)]:
                    raise ClientError(
                        "unavailable", "Lost receipt for a committed retract"
                    )
            return receipt

        rig.server.request = lose_first_response
        rig.queue.submit_result = "busy"
        with pytest.raises(ClientError, match="Lost receipt"):
            await rig.hand_off(4)
        db.close()
        after = Rig(
            NoticeStore(sqlite3.connect(path)), server=rig.server, queue=rig.queue
        )
        assert not await after.manager._settle_in_flight(after.session)
        rig.queue.submit_result = "in_flight"
        await after.hand_off(4)
        assert sent_actions == [
            ("reserve", 1),
            ("retract", 1),
            ("retract", 1),
            ("reserve", 2),
        ]
        assert rig.queue.sent[0][0] != rig.queue.sent[1][0]

    asyncio.run(run())


def test_owner_departure_cannot_submit_behind_an_occupied_codex_slot(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.manager.enqueue_mention(rig.session, notice(4), "")
        await rig.hand_off(4)
        rig.store.record_departure("scope", 5, ROOM)
        await rig.manager.deliver_departure(rig.session, ROOM, 5)
        assert len(rig.queue.sent) == 1
        assert {
            "kind": "room_left",
            "room_id": ROOM,
            "event_id": 5,
        } in rig.manager.read_notifications(rig.session, 0, 100)["notifications"]

    asyncio.run(run())


def test_returning_to_original_fallback_thread_needs_positive_server_handling(tmp_path):
    async def run():
        machine_a = Rig(NoticeStore(sqlite3.connect(tmp_path / "a")))
        machine_a.queue.status = "unsupported"
        machine_a.manager.enqueue_mention(machine_a.session, notice(40), "")
        await machine_a.hand_off(40)
        machine_b = Rig(
            NoticeStore(sqlite3.connect(tmp_path / "b")), server=machine_a.server
        )
        original_request = machine_a.server.request
        readable = True
        seen = []

        async def request(method, path, token, **kwargs):
            if path.endswith("/completion"):
                seen.append((path, token))
                if not readable:
                    raise ClientError("not_found", "No current room access")
                return {
                    "event_id": 40,
                    "handled": (40, "complete") in machine_a.server.actions,
                }
            return await original_request(method, path, token, **kwargs)

        machine_a.server.request = request
        machine_a.view.target = replace(
            machine_a.view.target, binding_epoch=3, revision=3, member_token="new-token"
        )
        assert await machine_a.manager._settle_in_flight(machine_a.session)
        await machine_b.manager.complete_mentions(machine_b.session, [40])
        readable = False
        assert await machine_a.manager._settle_in_flight(machine_a.session)
        readable = True
        machine_a.view.target = replace(machine_a.view.target, scope="another-member")
        assert await machine_a.manager._settle_in_flight(machine_a.session)
        assert seen == [("/inbox/40/completion", "new-token")] * 2
        machine_a.view.target = replace(machine_a.view.target, scope="scope")
        assert not await machine_a.manager._settle_in_flight(machine_a.session)
        machine_a.manager.enqueue_mention(machine_a.session, notice(41), "")
        result = await machine_a.manager._hand_off(
            "new-token", machine_a.session, notice(41)
        )
        assert result[0] == "in_flight"

    asyncio.run(run())


def test_explicit_handling_frees_matched_failed_turn_but_not_ambiguous_observation(
    tmp_path,
):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.manager.enqueue_mention(rig.session, notice(4), "")
        await rig.hand_off(4)
        rig.queue.status = "failed_turn"
        assert await rig.manager._settle_in_flight(rig.session)
        await rig.manager.complete_mentions(rig.session, [4])
        rig.queue.status = "ambiguous"
        assert await rig.manager._settle_in_flight(rig.session)
        rig.queue.status = "failed_turn"
        assert not await rig.manager._settle_in_flight(rig.session)

    asyncio.run(run())


def test_returned_thread_can_read_its_old_fallback_control_slot(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.queue.status = "unsupported"
        original = rig.view.target
        notice = {"event_id": 20, "kind": "idle_check", "room_id": ROOM}
        rig.manager.enqueue_room_notice(rig.session, notice)
        await rig.manager._submit(
            original, rig.queue, "control", 20, "Control status", permitted=lambda: True
        )
        rig.view.target = replace(
            original, binding_epoch=2, lease=Lease("codex", "other-thread")
        )
        rig.manager.read_notifications(rig.session, 0, 50)
        rig.view.target = replace(original, binding_epoch=3)
        assert await rig.manager._settle_in_flight(rig.session)
        rig.manager.read_notifications(rig.session, 0, 50)
        assert not await rig.manager._settle_in_flight(rig.session)

    asyncio.run(run())
