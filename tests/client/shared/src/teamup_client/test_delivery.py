import asyncio
import json
import sqlite3
import sys
import time
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import pytest
from teamup_client._binding_types import (
    BindingTransition,
    DisplacedNotice,
    Lease,
    WakeTarget,
)
from teamup_client._delivery import DeliveryManager
from teamup_client._notices import NoticeStore
from teamup_client._room_control_notices import wake_text
from teamup_client._wake_prompt import wake_prompt
from teamup_client.ipc import ClientError
from teamup_client.wake_driver import WakeObservation, wake_input_digest
from teamup_harnesses import codex as codex_adapter
from teamup_harnesses import drivers

ROOM, MEMBER, SENDER = (str(UUID(int=n)) for n in (1, 2, 3))
IDENTITY = ("harness", "session")
CODEX_ASSIGNED_ID = "018fac78-993a-7f74-8e8f-9bdcd9d98111"


def notice(event):
    return {
        "event_id": event,
        "room_id": ROOM,
        "sender_member_id": SENDER,
        "message_id": event,
    }


class BindingView:
    secure_private = True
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
        if path == "/inbox/wake-batch":
            return {key: body[key] for key in ("batch_number", "revision")}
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


class DistinctServer(Server):
    """Gives every mention a text of its own, so that a wake shows whose original it carries."""

    def __init__(self, *handled):
        super().__init__()
        self.handled = set(handled)

    async def request(self, method, path, token, *, query=None, body=None):
        if method == "GET" and path.endswith("/completion"):
            event = int(path.split("/")[2])
            return {"event_id": event, "handled": event in self.handled}
        answer = await super().request(method, path, token, query=query, body=body)
        if path.endswith("/messages"):
            [message] = answer["messages"]
            message["text"] = original(message["message_id"])
        return answer


def original(event):
    return f"Please do task-{event}-only"


class Queue:
    delivery_mode = "queue"

    def __init__(self):
        self.sent = []
        self.status = "queued"
        self.submit_result = "in_flight"

    async def submit_tracked(self, address, event, text):
        self.sent.append((event, text))
        if self.submit_result == "unknown" or self.status in ("unsupported", "untracked_empty"):
            return {"status": self.submit_result, "submission_id": None}
        return {"status": self.submit_result, "submission_id": "codex-item"}

    async def inspect_in_flight(self, address, event, submission, *, retract=False, control_digest=None):
        if retract and self.status == "queued":
            return "retracted"
        return self.status


@pytest.mark.parametrize("safe_notice", [True, False], ids=["codex", "local-only"])
def test_queue_displacement_only_uses_non_resuming_transport(tmp_path, safe_notice):
    address = str(UUID(int=4))
    capture = tmp_path / "queue.json"

    class QueueWithoutNotice(Queue):
        async def __call__(self, address, token, text):
            capture.write_text(text)
            return True

    if safe_notice:
        script = (
            "import json\n"
            "import sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[2:]\n"
            "if args == ['queue', '--help']:\n"
            "    print('--resume')\n"
            "else:\n"
            "    Path(sys.argv[1]).write_text(json.dumps(args))\n"
        )
        wake_drivers = drivers((sys.executable, "-c", script, str(capture)))
        lease = Lease("codex", address)
    else:
        wake_drivers = {"example": QueueWithoutNotice()}
        lease = Lease("example", address)

    async def run():
        emitted = []
        with closing(sqlite3.connect(":memory:")) as db:
            manager = DeliveryManager(
                BindingView(), Server(), NoticeStore(db),
                SimpleNamespace(emit=emitted.append), None, wake_drivers,
            )
            manager.on_binding_transition(
                BindingTransition(
                    "displaced", MEMBER, "scope", 2, IDENTITY,
                    displaced=DisplacedNotice(
                        IDENTITY, "scope", MEMBER, "Reviewer", "replacement", "new-session", lease,
                    ),
                )
            )
            await asyncio.gather(*manager._background_tasks)
        assert emitted == [{
            "kind": "binding_displaced",
            "member_id": MEMBER,
            "displaced_by_harness": "replacement",
            "displaced_by_session_key": "new-session",
        }]

    asyncio.run(run())
    if safe_notice:
        *arguments, prompt = json.loads(capture.read_text())
        assert arguments == ["queue", "--disable", "daemon_auto_start", "--thread", address, "--message"]
        assert "DO NOT RECONNECT" in prompt
        assert "replacement/new-session" in prompt
    else:
        assert not capture.exists()


class Rig:
    def __init__(self, store, *, view=None, server=None, queue=None, clock=time.time, monotonic=None):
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
            clock=clock,
            monotonic=monotonic or clock,
            rebind_hold_seconds=0,
        )

    async def hand_off(self, event):
        return await self.manager._hand_off("token", self.session, notice(event))


READY = {"state": "ready", "poll": None, "rooms": None}


@pytest.mark.parametrize("phase", [
    "reserving", "submitting", "unknown", "queued", "in_flight", "submitted", "waiting", "failed",
])
def test_codex_delivery_phase_projection_is_read_only(phase):
    with closing(sqlite3.connect(":memory:")) as db:
        store = NoticeStore(db)
        rig = Rig(store)
        slot = store.begin_dispatch_slot("thread", "scope", 1, "dm", 10, False)
        store.update_dispatch_slot("thread", slot, phase, "private-receipt")
        writes = db.total_changes
        state = {
            "submitted": "idle", "waiting": "idle", "failed": "idle",
            "queued": "queued", "in_flight": "in_flight",
        }.get(phase, "ambiguous")
        assert rig.manager.wake_delivery(IDENTITY, READY) == {
            "state": state, "unconfirmed": False, "poll": None,
        }
        assert not rig.manager.wake_unconfirmed(IDENTITY)
        assert not rig.server.actions and not rig.queue.sent
        assert db.total_changes == writes


def test_codex_delivery_warning_window_and_handoff():
    now = 159.99
    with closing(sqlite3.connect(":memory:")) as db:
        store = NoticeStore(db)
        rig = Rig(store, clock=lambda: now)
        manager = rig.manager
        target = rig.view.target
        idle = {"state": "idle", "unconfirmed": False, "poll": None}
        assert manager.wake_delivery(IDENTITY, READY) == idle
        slot = store.begin_dispatch_slot("thread", "scope", 1, "mention", 40, True)
        store.update_dispatch_slot("thread", slot, "queued", "sensitive-submission")
        store.note_dispatch_wait("thread", slot, 100)
        writes = db.total_changes
        assert manager.wake_delivery(IDENTITY, READY) == {
            "state": "ambiguous", "unconfirmed": False, "poll": None,
        }
        now = 160
        assert manager.wake_unconfirmed(IDENTITY)
        result = manager.wake_delivery(IDENTITY, READY)
        poll = result["poll"]
        assert result == {"state": "ambiguous", "unconfirmed": True, "poll": poll}
        assert set(poll) == {"instruction", "interval_seconds", "until"}
        assert poll["interval_seconds"] == 60
        assert poll["until"] == "1970-01-01T00:11:40Z"
        assert "teamup_binding_status" in poll["instruction"]
        assert "sensitive-submission" not in str(result)
        for override in ({"rooms": [ROOM]}, {"state": "restricted"}, {"state": "disabled"},
                         {"poll": {"interval_seconds": 60}}):
            assert manager.wake_delivery(IDENTITY, READY | override)["poll"] is None
        now = 699.9
        assert manager.wake_delivery(IDENTITY, READY) == result
        now = 700
        assert manager.wake_delivery(IDENTITY, READY) == {**result, "poll": None}
        rig.view.target = replace(target, lease=Lease("codex", "other"))
        assert manager.wake_delivery(IDENTITY, READY) == idle
        assert not manager.wake_unconfirmed(IDENTITY)
        for lease in (None, Lease("claude-code", "thread")):
            rig.view.target = replace(target, lease=lease)
            assert manager.wake_delivery(IDENTITY, READY) is None
        assert db.total_changes == writes
        rig.view.target = target
        slot = store.dispatch_slot("thread")
        manager._keep_dispatch_slot("thread", slot, "queued")
        assert manager.wake_delivery(IDENTITY, READY)["state"] == "queued"
        assert not manager.wake_unconfirmed(IDENTITY)


@pytest.fixture
def wake_history(monkeypatch, tmp_path):
    thread = str(UUID(int=4))
    turns, queued, adds = [], [], []

    @asynccontextmanager
    async def rpc(command, *, home=None):
        async def request(method, params):
            assert params["threadId"] == thread
            if method == "thread/read":
                return {"thread": {"id": thread}}
            if method == "thread/queue/list":
                return {"data": queued[:]}
            if method == "thread/turns/list":
                return {"data": turns[:]}
            assert method == "thread/queue/add"
            entry = {
                "id": f"submission-{len(adds) + 1}",
                "clientUserMessageId": params["clientUserMessageId"],
                "input": params["input"],
            }
            adds.append(entry)
            queued.append(entry)
            return {"queuedSubmission": entry}

        yield request

    monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc)
    view = BindingView()
    view.target = replace(view.target, lease=Lease("codex", thread))
    driver = codex_adapter.CodexDriver(("codex",), queue_tracking=True, homes=(tmp_path,))
    return SimpleNamespace(
        thread=thread, turns=turns, queued=queued, adds=adds, driver=driver, view=view,
    )


def codex_turn(text, *, client_id=None, status="completed"):
    return {
        "status": status,
        "items": [{
            "type": "userMessage",
            "clientId": client_id,
            "content": [{"type": "text", "text": text}],
        }],
    }


@pytest.mark.parametrize(
    "kind, client_id",
    [("control", None), ("control", CODEX_ASSIGNED_ID), ("mention-batch", None)],
)
def test_restart_settles_completed_wake_and_dispatches_next_mention(
    tmp_path, wake_history, kind, client_id,
):
    harness = wake_history
    path = tmp_path / "notices"
    control = {
        "event_id": 30, "kind": "liveness_check", "room_id": ROOM,
        "text": "TeamUp check-in · msg-27 from Sender is still waiting for you.",
        "message_id": 27, "sender_member_id": SENDER,
    }
    text = wake_text(control, None) if kind == "control" else "Saved batch\n\n"
    with closing(sqlite3.connect(path)) as db:
        store = NoticeStore(db)
        if kind == "control":
            store.record_room_notice("scope", control)
            store.mark_room_notice_attempted("scope", 30)
            slot = store.begin_dispatch_slot(harness.thread, "scope", 1, kind, 30, False)
            store.update_dispatch_slot(harness.thread, slot, "in_flight")
            turn = codex_turn(text, client_id=client_id, status="inProgress")
        else:
            store.record("scope", notice(30), "", epoch=1)
            slot = store.begin_dispatch_slot(
                harness.thread, "scope", 1, kind, 30, True,
                ((30,), sha256(text.encode()).hexdigest()),
            )
            store.confirm_batch(harness.thread, slot, "in_flight", "saved-receipt")
            turn = codex_turn(
                text + "\n", status="inProgress", client_id=f"teamup-wake-{slot.marker}",
            )
        store.record("scope", notice(31), "", epoch=1)
        harness.turns.append(turn)

    async def run():
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            rig = Rig(store, view=harness.view, queue=harness.driver)
            assert await rig.manager._settle_in_flight(rig.session)
            assert (await rig.hand_off(31))[0] == "busy"
            assert not harness.adds
            turn["status"] = "completed"
            assert not await rig.manager._settle_in_flight(rig.session)
            assert store.dispatch_slot(harness.thread) is None
            assert [row["event_id"] for row in store.undecided("scope", epoch=1)] == [31]
            if kind == "control":
                assert store.unread_room_notices("scope") == 1
            else:
                assert not store.mention_handled("scope", 30)
                assert store.state("scope", 30)["harness_state"] == "submitted"
            assert (await rig.hand_off(31))[0] == "in_flight"
            assert (await rig.hand_off(31))[0] == "busy"
            [entry] = harness.adds
            next_slot = store.dispatch_slot(harness.thread)
            assert entry["clientUserMessageId"] == f"teamup-wake-{next_slot.marker}"
            assert "wake-31" in entry["input"][0]["text"]
            assert next_slot.epoch == 1

    asyncio.run(run())


@pytest.mark.parametrize("history", ["empty", "unrelated", "duplicate-notice", "different-client-id"])
def test_legacy_control_needs_its_own_input_in_the_bound_thread(tmp_path, wake_history, history):
    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            harness = wake_history
            rig = Rig(store, view=harness.view, queue=harness.driver)
            control = {
                "event_id": 30, "kind": "liveness_check", "room_id": ROOM,
                "text": "TeamUp check-in · msg-27 from Sender is still waiting for you.",
                "message_id": 27,
            }
            store.record_room_notice("scope", control)
            slot = store.begin_dispatch_slot(harness.thread, "scope", 1, "control", 30, False)
            store.update_dispatch_slot(harness.thread, slot, "in_flight")
            if history == "unrelated":
                harness.turns.append(codex_turn(wake_text({**control, "text": "Something else"}, None)))
            elif history == "duplicate-notice":
                store.record_room_notice("scope", {**control, "event_id": 20})
                harness.turns.append(codex_turn(wake_text(control, None)))
            elif history == "different-client-id":
                harness.turns.append(codex_turn(wake_text(control, None), client_id="unrelated"))
            assert await rig.manager._settle_in_flight(rig.session)
            assert not store.dispatch_slot(harness.thread).notice_read

    asyncio.run(run())


def test_read_control_notice_preserves_a_running_control_turn(tmp_path, wake_history, monkeypatch):
    async def run():
        harness = wake_history
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            rig = Rig(store, view=harness.view, queue=harness.driver)
            control = {"event_id": 30, "kind": "idle_check", "room_id": ROOM, "text": "Check."}
            store.record_room_notice("scope", control)

            async def submit_cli(address, marker, text):
                slot = store.dispatch_slot(address)
                assert slot.phase == "submitting" and slot.marker == marker
                assert slot.control_digest == sha256(text.encode()).hexdigest()
                harness.turns.append(codex_turn(text, client_id=CODEX_ASSIGNED_ID, status="inProgress"))
                return {"status": "in_flight", "submission_id": None}

            monkeypatch.setattr(rig.queue, "submit_tracked", submit_cli)
            assert await rig.manager._submit(
                rig.view.target, rig.queue, "control", 30, wake_text(control, None),
                permitted=lambda: True,
            ) == "in_flight"
            rig.manager.read_notifications(rig.session, 0, 50, codex_thread=harness.thread)
            assert store.dispatch_slot(harness.thread).notice_read
            assert await rig.manager._settle_in_flight(rig.session)

    asyncio.run(run())


def test_upgrade_discards_legacy_read_flag_and_preserves_control_notice(tmp_path):
    path = tmp_path / "notices"
    with closing(sqlite3.connect(path)) as db:
        store = NoticeStore(db)
        control = {"event_id": 30, "kind": "idle_check", "room_id": ROOM, "text": "Check."}
        store.record_room_notice("scope", control)
        slot = store.begin_dispatch_slot("thread", "scope", 1, "control", 30, False)
        store.update_dispatch_slot("thread", slot, "in_flight")
        store.mark_delivered("scope", [30], 0)
        db.execute("UPDATE codex_dispatch_slots SET notice_read = 1")
        db.execute("ALTER TABLE codex_dispatch_slots DROP COLUMN control_digest")
        db.commit()
    with closing(sqlite3.connect(path)) as db:
        store = NoticeStore(db)
        migrated = store.dispatch_slot("thread")
        assert migrated.marker == slot.marker and migrated.phase == "in_flight"
        assert not migrated.notice_read
        assert store.page("scope", 0, 50) == [control]
        assert store.unread_room_notices("scope") == 0


@pytest.mark.parametrize("change", ["edit", "two-newlines", "conflicting-revisions"])
def test_unproven_batch_stays_fenced_and_visible_after_restart(tmp_path, wake_history, change):
    harness = wake_history
    path = tmp_path / "notices"
    clock = 100.0
    text = "Original batch\n\n"

    async def run():
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: clock)
            for event in (30, 31):
                store.record("scope", notice(event), "", epoch=1)
            slot = store.begin_dispatch_slot(
                harness.thread, "scope", 1, "mention-batch", 30, True,
                ((30,), sha256(text.encode()).hexdigest()),
            )
            slot = store.confirm_batch(harness.thread, slot, "in_flight", "saved-receipt")
            changed = {"edit": "Edited batch\n\n", "two-newlines": text + "\n\n"}
            if change == "conflicting-revisions":
                observed = text + "\n"
                candidate = store.stage_batch(
                    harness.thread, slot, (30, 31), sha256(observed.encode()).hexdigest(),
                )
                store.mark_batch_writing(harness.thread, candidate)
            else:
                observed = changed[change]
            harness.turns.append(codex_turn(observed, client_id=f"teamup-wake-{slot.marker}"))
            assert await rig.manager._settle_in_flight(rig.session)
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: clock + 61)
            assert rig.manager.wake_unconfirmed(rig.session.identity)
            delivery = rig.manager.wake_delivery(IDENTITY, READY)
            assert delivery["state"] == "ambiguous"
            assert delivery["poll"]["until"] == "1970-01-01T00:11:40Z"
            assert await rig.manager._settle_in_flight(rig.session)
            assert (await rig.hand_off(31))[0] == "busy"
            assert not harness.adds
            assert not store.mention_handled("scope", 30)
            assert store.dispatch_slot(harness.thread).marker == slot.marker

    asyncio.run(run())


def digest(text):
    return sha256(text.encode()).hexdigest()


def grown_batch(store, thread, *texts):
    """Confirm one queued batch, then one acknowledged update per further text."""
    for event in range(30, 30 + len(texts)):
        store.record("scope", notice(event), "", epoch=1)
    slot = store.begin_dispatch_slot(
        thread, "scope", 1, "mention-batch", 30, True, ((30,), digest(texts[0])),
    )
    slot = store.confirm_batch(thread, slot, "queued", "saved-receipt")
    for count, text in enumerate(texts[1:], 2):
        candidate = store.stage_batch(thread, slot, tuple(range(30, 30 + count)), digest(text))
        store.mark_batch_writing(thread, candidate)
        slot = store.confirm_batch(thread, candidate, "queued")
    return slot


async def settle_twice(rig, now):
    """An earlier revision needs a second matching observation five seconds later."""
    assert await rig.manager._settle_in_flight(rig.session)
    now[0] += 4.9
    assert await rig.manager._settle_in_flight(rig.session)
    now[0] += 0.1
    return await rig.manager._settle_in_flight(rig.session)


@pytest.mark.parametrize("handled", [(), (30,), (30, 31)], ids=["none", "prefix", "all"])
@pytest.mark.parametrize("ending", ["", "\n"], ids=["exact", "final-lf"])
def test_turn_that_took_an_earlier_revision_frees_the_slot(tmp_path, wake_history, handled, ending):
    harness = wake_history
    path = tmp_path / "notices"

    async def run():
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            for event in handled:
                store.mark_handled("scope", event)
        harness.turns.append(
            codex_turn("Only A" + ending, client_id=f"teamup-wake-{slot.marker}")
        )
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: now[0])
            assert not await settle_twice(rig, now)
            assert store.dispatch_slot(harness.thread) is None
            assert store.state("scope", 30)["harness_state"] == "submitted"
            # The turn never contained B, so B must not be recorded as delivered.
            assert store.state("scope", 31)["harness_state"] == "waiting"
            pending = [row["event_id"] for row in store.undecided("scope", epoch=1)]
            assert pending == ([] if 31 in handled else [31])
            store.record("scope", notice(32), "", epoch=1)
            assert (await rig.hand_off(32))[0] == "in_flight"
            assert len(harness.adds) == 1

    asyncio.run(run())


def test_earlier_revision_settlement_survives_a_restart_before_cleanup(
    tmp_path, wake_history, monkeypatch
):
    harness = wake_history
    path = tmp_path / "notices"

    async def run():
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            harness.turns.append(codex_turn("Only A", client_id=f"teamup-wake-{slot.marker}"))

            async def lost(*args, **kwargs):
                raise ClientError("unavailable", "Connection lost")

            monkeypatch.setattr(rig.manager, "_wake_batch_attempt", lost)
            with pytest.raises(ClientError):
                await settle_twice(rig, now)
        harness.turns.clear()
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            rig = Rig(store, view=harness.view, queue=harness.driver)
            finished = []

            async def finish(target, slot, action):
                finished.append((slot.attempt, slot.batch_revision, action))

            monkeypatch.setattr(rig.manager, "_wake_batch_attempt", finish)
            assert not await rig.manager._settle_in_flight(rig.session)
            assert finished == [(slot.attempt, slot.batch_revision, "finish")]
            assert store.state("scope", 30)["harness_state"] == "submitted"
            assert store.state("scope", 31)["harness_state"] == "waiting"

    asyncio.run(run())


async def end_turn(rig, harness):
    """The app takes the queued wake, its turn completes and the slot closes."""
    [entry] = harness.queued
    harness.queued.clear()
    [content] = entry["input"]
    harness.turns.append(codex_turn(content["text"], client_id=entry["clientUserMessageId"]))
    assert not await rig.manager._settle_in_flight(rig.session)


async def run_delivery(rig, harness, expected):
    """Run the delivery loop until nothing more is sent, completing every wake it sends."""
    rig.view.wake_policy_key = lambda identity: ("all",)
    worker = asyncio.create_task(rig.manager.deliver_loop(None, rig.session))
    quiet = 0
    try:
        async with asyncio.timeout(10):
            while quiet < 20 or not set(expected) <= set(originals(harness)):
                await asyncio.sleep(0.005)
                assert not worker.done(), worker.exception()
                quiet += 1
                if harness.queued:
                    await end_turn(rig, harness)
                    quiet = 0
                rig.session.harness_changed.set()
    except TimeoutError:
        pytest.fail(f"Sent the originals of {originals(harness)}, not of {expected}")
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def originals(harness):
    """The mentions whose original text went to the app, in the order of the wakes."""
    return [
        event for entry in harness.adds for event in range(30, 40)
        if original(event) in entry["input"][0]["text"]
    ]


@pytest.mark.parametrize("case", [
    "unknown-text", "wrong-client-id", "running", "interrupted", "still-queued",
    "repeated-digest", "repeated-confirmed-digest", "previous-batch",
])
def test_earlier_revision_without_exact_evidence_stays_fenced(tmp_path, wake_history, case):
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: now[0])
            if case == "previous-batch":
                old = grown_batch(store, harness.thread, "Only A", "A and B")
                store.clear_dispatch_slot(harness.thread, old, "waiting")
                texts = ("Other A", "Other A and B")
            elif case == "repeated-digest":
                texts = ("Only A", "Only A", "A and B")
            elif case == "repeated-confirmed-digest":
                texts = ("Only A", "Only A")
            else:
                texts = ("Only A", "A and B")
            slot = grown_batch(store, harness.thread, *texts)
            client_id = f"teamup-wake-{slot.marker}"
            if case == "still-queued":
                harness.queued.append({
                    "id": "saved-receipt", "clientUserMessageId": client_id,
                    "input": [{"type": "text", "text": "Only A"}],
                })
            else:
                harness.turns.append(codex_turn(
                    "Something else" if case == "unknown-text" else "Only A",
                    client_id="unrelated" if case == "wrong-client-id" else client_id,
                    status={"running": "inProgress",
                            "interrupted": "interrupted"}.get(case, "completed"),
                ))
            assert await settle_twice(rig, now)
            assert store.dispatch_slot(harness.thread).marker == slot.marker
            assert store.state("scope", 31)["harness_state"] == "in_flight"
            assert store.dispatch_slot(harness.thread).phase == "in_flight"
            assert (await rig.hand_off(31))[0] == "busy"
            assert not harness.adds

    asyncio.run(run())


def test_failed_turn_with_an_earlier_revision_releases_the_slot(tmp_path, wake_history):
    """The exact failed turn proves the end: it took 30, and it never contained 31 (#1026)."""
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, server=DistinctServer(), queue=harness.driver,
                      clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            harness.turns.append(
                codex_turn("Only A", client_id=f"teamup-wake-{slot.marker}", status="failed")
            )
            assert not await settle_twice(rig, now)
            assert store.dispatch_slot(harness.thread) is None
            assert store.state("scope", 31)["harness_state"] == "waiting"
            await run_delivery(rig, harness, [31])
            assert originals(harness) == [31]
            assert not store.mention_handled("scope", 30)

    asyncio.run(run())


def test_update_that_surfaces_late_is_not_released_or_sent_twice(tmp_path, wake_history):
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            client_id = f"teamup-wake-{slot.marker}"
            harness.turns.append(codex_turn("Only A", client_id=client_id))
            assert await rig.manager._settle_in_flight(rig.session)
            # The updated item had left the queue before its turn became visible.
            harness.turns.insert(0, codex_turn("A and B", client_id=client_id, status="inProgress"))
            now[0] += 5
            assert await rig.manager._settle_in_flight(rig.session)
            harness.turns.pop(0)
            # An interrupted run of matches starts the wait again.
            now[0] += 5
            assert await rig.manager._settle_in_flight(rig.session)
            assert store.state("scope", 31)["harness_state"] == "in_flight"
            harness.turns.insert(0, codex_turn("A and B", client_id=client_id))
            assert not await rig.manager._settle_in_flight(rig.session)
            assert store.state("scope", 31)["harness_state"] == "submitted"
            assert not harness.adds

    asyncio.run(run())


@pytest.mark.parametrize("pause", ["wall-clock-jump", "sleep", "client-restart", "displacement"])
def test_wait_for_an_earlier_revision_counts_only_observed_running_time(
    tmp_path, wake_history, pause
):
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            wall, running = [100.0], [100.0]

            def rig():
                return Rig(
                    store, view=harness.view, queue=harness.driver,
                    clock=lambda: wall[0], monotonic=lambda: running[0],
                )

            current = rig()
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            harness.turns.append(codex_turn("Only A", client_id=f"teamup-wake-{slot.marker}"))
            assert await current.manager._settle_in_flight(current.session)
            wall[0] += 3600
            if pause == "sleep":
                running[0] += 3600
            elif pause == "client-restart":
                running[0] += 6
                current = rig()
            elif pause == "displacement":
                running[0] += 6
                await current.manager._retract_displaced_batch(
                    harness.driver, current.view.target.lease, store.dispatch_slot(harness.thread)
                )
            assert await current.manager._settle_in_flight(current.session)
            assert store.state("scope", 31)["harness_state"] == "in_flight"
            running[0] += 5
            assert not await current.manager._settle_in_flight(current.session)
            assert store.state("scope", 31)["harness_state"] == "waiting"

    asyncio.run(run())


@pytest.mark.parametrize("taken, submitted", [("Only A", [30]), ("A and B", [30, 31])])
def test_earlier_revision_returns_every_later_event(tmp_path, wake_history, taken, submitted):
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B", "A, B and C")
            store.record("scope", notice(33), "", epoch=1)
            candidate = store.stage_batch(
                harness.thread, slot, (30, 31, 32, 33), digest("A, B, C and D"),
            )
            store.mark_batch_writing(harness.thread, candidate)
            harness.turns.append(codex_turn(taken, client_id=f"teamup-wake-{slot.marker}"))
            assert not await settle_twice(rig, now)
            states = {event: store.state("scope", event)["harness_state"] for event in range(30, 34)}
            assert states == {
                event: "submitted" if event in submitted else "waiting" for event in range(30, 34)
            }

    asyncio.run(run())


@pytest.mark.parametrize(
    "handled", [(), (31,), (30,), (30, 31)], ids=["none", "only-later", "taken", "all"],
)
@pytest.mark.parametrize("candidate", ["none", "staged", "writing"])
def test_failed_turn_with_an_earlier_revision_returns_only_open_later_events(
    tmp_path, wake_history, handled, candidate
):
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, server=DistinctServer(*handled),
                      queue=harness.driver, clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            later = [31]
            if candidate != "none":
                store.record("scope", notice(32), "", epoch=1)
                staged = store.stage_batch(harness.thread, slot, (30, 31, 32), digest("All three"))
                later.append(32)
                if candidate == "writing":
                    store.mark_batch_writing(harness.thread, staged)
            for event in handled:
                store.mark_handled("scope", event)
            harness.turns.append(
                codex_turn("Only A", client_id=f"teamup-wake-{slot.marker}", status="failed")
            )
            assert not await settle_twice(rig, now)
            assert store.dispatch_slot(harness.thread) is None
            # The failed turn never contained the later events.
            assert {store.state("scope", e)["harness_state"] for e in later} == {"waiting"}
            returned = [event for event in later if event not in handled]
            if 30 in handled:
                assert store.state("scope", 30)["harness_state"] == "submitted"
                pending = [row["event_id"] for row in store.undecided("scope", epoch=1)]
                assert pending == returned
            await run_delivery(rig, harness, returned)
            assert originals(harness) == returned

    asyncio.run(run())


@pytest.mark.parametrize(
    "marks, sent", [((True, False), [31]), ((None, None), [])], ids=["proven", "unknown"],
)
def test_first_lookup_after_a_move_decides_over_a_failed_turn_seen_here(
    tmp_path, wake_history, marks, sent
):
    """After a move only the Server's mark counts, not what this Client saw of the turn (#1026)."""
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, server=DistinctServer(), queue=harness.driver,
                      clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            harness.turns.append(
                codex_turn("Only A", client_id=f"teamup-wake-{slot.marker}", status="failed")
            )
            rig.view.target = replace(rig.view.target, binding_epoch=2)
            rig.server.events = [
                {"kind": "mention", "event_id": event, "wake_taken": mark,
                 "message": {**notice(event), "text": original(event)}}
                for event, mark in zip((30, 31), marks, strict=True)
            ]
            await rig.manager.sync_notifications(rig.session)
            assert not await settle_twice(rig, now)
            assert store.dispatch_slot(harness.thread) is None
            await run_delivery(rig, harness, sent)
            assert originals(harness) == sent

    asyncio.run(run())


def test_displacement_leaves_an_earlier_revision_for_the_next_binding(
    tmp_path, wake_history, monkeypatch
):
    harness = wake_history

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            store = NoticeStore(db)
            now = [100.0]
            rig = Rig(store, view=harness.view, queue=harness.driver, clock=lambda: now[0])
            slot = grown_batch(store, harness.thread, "Only A", "A and B")
            harness.turns.append(codex_turn("Only A", client_id=f"teamup-wake-{slot.marker}"))
            lease = rig.view.target.lease
            await rig.manager._retract_displaced_batch(harness.driver, lease, slot)
            assert store.dispatch_slot(harness.thread) == slot
            assert store.state("scope", 31)["harness_state"] == "in_flight"

            async def no_finish(*args, **kwargs):
                raise AssertionError("A former binding must not finish a Server batch")

            monkeypatch.setattr(rig.manager, "_wake_batch_attempt", no_finish)
            rig.view.target = replace(rig.view.target, binding_epoch=2)
            assert not await settle_twice(rig, now)
            assert store.dispatch_slot(harness.thread) is None
            assert store.state("scope", 30)["harness_state"] == "submitted"
            assert store.state("scope", 31)["harness_state"] == "waiting"

    asyncio.run(run())


@pytest.mark.parametrize("changed", [{"binding_epoch": 2}, {"scope": "successor"}])
def test_dispatch_left_by_an_earlier_binding_is_not_reported_idle(changed):
    with closing(sqlite3.connect(":memory:")) as db:
        store = NoticeStore(db)
        rig = Rig(store, clock=lambda: 200)
        slot = store.begin_dispatch_slot("thread", "scope", 1, "mention", 40, True)
        store.update_dispatch_slot("thread", slot, "in_flight", "sensitive-submission")
        store.note_dispatch_wait("thread", slot, 100)
        rig.view.target = replace(rig.view.target, **changed)
        delivery = rig.manager.wake_delivery(IDENTITY, READY)
        assert delivery["state"] == "ambiguous" and delivery["unconfirmed"]
        assert rig.manager.wake_unconfirmed(IDENTITY)
        assert "sensitive-submission" not in str(delivery)
        rig.view.target = replace(rig.view.target, lease=Lease("codex", "other"))
        assert rig.manager.wake_delivery(IDENTITY, READY)["state"] == "idle"
        assert not rig.manager.wake_unconfirmed(IDENTITY)


def test_batch_capability_uses_shared_policy_and_a_harness_scoped_slot(tmp_path):
    class BatchBindingView(BindingView):
        async def verify_session_member(self, identity):
            return {**await super().verify_session_member(identity), "wake_batches": True}

    class BatchServer(Server):
        async def request(self, method, path, token, *, query=None, body=None):
            if path == "/inbox/wake-batch":
                self.actions.append((body["action"], body.get("event_ids")))
                return {key: body[key] for key in ("batch_number", "revision")}
            return await super().request(method, path, token, query=query, body=body)

    class BatchQueue(Queue):
        batch_tracking_available = True

        async def submit_batch(self, address, marker, text, *, permitted):
            assert address == "thread" and permitted()
            self.sent.append(text)
            return {"status": "in_flight", "submission_id": "new-item"}

        async def inspect_batch(self, address, marker, submission_id, *, retract=False):
            assert address == "thread" and submission_id == "new-item"
            return WakeObservation("completed", wake_input_digest(self.sent[-1]), submission_id)

    async def run():
        store = NoticeStore(sqlite3.connect(tmp_path / "notices"))
        legacy = store.begin_dispatch_slot("example:thread", "legacy", 1, "mention", 1, False)
        view = BatchBindingView()
        view.target = replace(view.target, lease=Lease("example", "thread"), session_kind="example")
        queue = BatchQueue()
        rig = Rig(store, view=view, server=BatchServer(), queue=queue)
        rig.manager._drivers = {"example": queue}
        for event in (4, 5):
            rig.manager.enqueue_mention(rig.session, notice(event), "")
        state, _ = await rig.manager._hand_off(
            "token", rig.session, notice(4), following=[notice(5)]
        )
        assert state == "in_flight"
        assert rig.server.actions == [("reserve", [4, 5])]
        assert len(queue.sent) == 1 and "mention_count: 2" in queue.sent[0]
        dispatch_key = view.target.lease.dispatch_key
        assert store.dispatch_slot(dispatch_key).confirmed[0] == (4, 5)
        assert not await rig.manager._settle_in_flight(rig.session)
        assert rig.server.actions == [("reserve", [4, 5]), ("finish", None)]
        assert store.dispatch_slot(dispatch_key) is None
        assert store.dispatch_slot("example:thread") == legacy

    asyncio.run(run())


def test_handoff_prompt_preserves_reply_key_and_explains_no_reply_receipt():
    notice = {
        "event_id": 23,
        "message_id": 87,
        "room_id": ROOM,
        "sender_member_id": ROOM,
    }
    message = {"text": "Please review."}
    board = {"version": 1, "rules": "", "protocol": ""}
    prompt = wake_prompt(
        notice, "QA", "Standup", message, board, redelivered=True
    )
    banner = next(
        line for line in prompt.splitlines() if "Re-delivered after binding switch" in line
    )
    assert 'client_message_id "wake-23"' in banner
    assert "wake_event_id 23" in banner
    initial = wake_prompt(
        notice, "QA", "Standup", message, board, handling_supported=True
    )
    assert "wake_event_id 23" in initial
    legacy = wake_prompt(notice, "QA", "Standup", message, board)
    assert "wake_event_id" not in legacy
    assert "complete_event_ids" not in legacy
    assert (
        "teamup_notifications" in prompt
        and "complete_event_ids" in prompt
        and "[23]" in prompt
    )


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


@pytest.mark.parametrize("inspected", ["unsupported", "untracked_empty"])
def test_restart_with_unknown_submission_holds_one_slot(tmp_path, inspected):
    async def run():
        path = tmp_path / "notices"
        db = sqlite3.connect(path)
        rig = Rig(NoticeStore(db))
        rig.queue.submit_result = "unknown"
        rig.queue.status = inspected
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


def test_unsupported_observation_keeps_a_slot_with_a_tracked_receipt(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.manager.enqueue_mention(rig.session, notice(4), "")
        await rig.hand_off(4)
        await rig.manager.complete_mentions(rig.session, [4])
        rig.queue.status = "unsupported"
        assert await rig.manager._settle_in_flight(rig.session)
        rig.queue.status = "completed"
        assert not await rig.manager._settle_in_flight(rig.session)

    asyncio.run(run())


def test_handoff_recovers_seen_ping_and_marks_only_ambiguous_input(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")), server=DistinctServer())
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
                "wake_taken": None if i == 7 else False,
                "message": {**notice(i), "text": "ping"},
            }
            for i in (7, 8)
        ]
        rig.manager.on_binding_transition(
            BindingTransition("verified", MEMBER, "scope", 2, new.identity)
        )
        await rig.manager.sync_notifications(rig.session)
        pending = rig.store.undecided("scope", epoch=2)
        assert [n["redeliver_count"] for n in pending if n["event_id"] == 8] == [0]
        # The old session already read through 8. On handoff, the recovered
        # entries cross that cursor exactly once under the late-notice contract.
        assert [
            v["event_id"]
            for v in rig.manager.read_notifications(rig.session, 8, 10)["notifications"]
        ] == [7, 8]
        assert rig.manager.read_notifications(rig.session, 8, 10)["notifications"] == []

        rig.queue.sent.clear()
        rig.queue.status = "completed"
        for row in pending:
            assert (await rig.manager._hand_off("token", rig.session, row))[0] == "in_flight"
            assert not await rig.manager._settle_in_flight(rig.session)
        texts = [text for _, text in rig.queue.sent]
        # Nobody knows whether a turn took 7, so its text is not sent again as a new instruction.
        assert not [text for text in texts if original(7) in text]
        assert len([text for text in texts if original(8) in text]) == 1

    asyncio.run(run())


def test_fallback_control_and_mentions_share_one_slot(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.queue.status = "unsupported"
        control_id = 30
        control = {"event_id": control_id, "kind": "idle_check", "room_id": ROOM}
        rig.manager.enqueue_room_notice(rig.session, control)
        # Reading before submission cannot release a later queue attempt.
        rig.manager.read_notifications(rig.session, 0, 50, codex_thread="thread")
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
        rig.manager.read_notifications(rig.session, control_id, 50, codex_thread="thread")
        assert await rig.manager._settle_in_flight(rig.session)
        rig.manager.read_notifications(rig.session, 0, 50, codex_thread="thread")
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


def test_only_a_later_reply_in_the_original_room_frees_the_fallback_slot(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.queue.status = "unsupported"
        mention = {**notice(190), "message_id": 17}
        rig.manager.enqueue_mention(rig.session, mention, "")
        await rig.manager._hand_off("token", rig.session, mention)

        # An old ordinary post with the same wake key can produce an exact
        # retry receipt without handling the later mention.
        for room, receipt_id, busy in (
            (str(UUID(int=99)), 20, True),
            (ROOM, 16, True),
            (ROOM, 17, True),
            (ROOM, None, True),
            (ROOM, 18, False),
        ):
            params = {"client_message_id": "wake-190", "room_id": room, "text": "done"}
            receipt = {**params, "message_id": receipt_id}
            rig.manager.note_session_activity(
                rig.session, "send_message", params, receipt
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
                "wake_taken": False,
                "message": {**notice(event), "text": "ping"},
            }

        rig.server.events = [recovered(i) for i in (4, 5, 6)]
        await rig.manager.sync_notifications(rig.session)
        for event in (4, 5, 6):
            rig.store.set_harness_state("scope", event, "not_allowed", epoch=3)
        await rig.manager.complete_mentions(rig.session, [6])
        # 5 became inaccessible, and 6 is already handled. 4 is still recoverable.
        rig.server.events = [recovered(4)]
        allowed = False
        rig.view.wake_allowed = lambda *args: allowed
        rig.manager.wake_policy_changed(rig.session)
        await rig.manager.sync_notifications(rig.session)
        assert rig.store.undecided("scope", epoch=3) == []

        allowed = True
        rig.manager.wake_policy_changed(rig.session)
        # A manual read can refresh the recovery page after the worker has gone idle.
        rig.session.harness_changed.clear()
        await rig.manager.sync_notifications(rig.session)
        assert rig.session.harness_changed.is_set()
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


@pytest.mark.parametrize("inspectable_queue", [False, True])
def test_returning_to_original_fallback_thread_needs_positive_server_handling(
    tmp_path, inspectable_queue
):
    async def run():
        machine_a = Rig(NoticeStore(sqlite3.connect(tmp_path / "a")))
        machine_a.queue.status = "unsupported"
        machine_a.manager.enqueue_mention(machine_a.session, notice(40), "")
        await machine_a.hand_off(40)
        if inspectable_queue:
            async def empty_queue(address):
                return True

            machine_a.queue.untracked_queue_empty = empty_queue
            machine_a.queue.status = "ambiguous"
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
        now = [100.0]
        store = NoticeStore(sqlite3.connect(tmp_path / "notices"))
        rig = Rig(store, clock=lambda: now[0])
        rig.manager.enqueue_mention(rig.session, notice(4), "")
        await rig.hand_off(4)

        async def held(at, status):
            now[0], rig.queue.status = at, status
            return await rig.manager._settle_in_flight(rig.session)

        assert await held(100.0, "failed_turn")
        await rig.manager.complete_mentions(rig.session, [4])
        assert await held(104.0, "ambiguous")
        # The ambiguous answer starts the wait again, so the failure seen at 100 no longer counts.
        assert await held(106.0, "failed_turn")
        assert await held(110.9, "failed_turn")
        assert not await held(111.0, "failed_turn")
        assert store.dispatch_slot("thread") is None
        assert store.undecided("scope") == []
        assert len(rig.queue.sent) == 1

    asyncio.run(run())


@pytest.mark.parametrize("other_epoch", [1, 2])
def test_returned_thread_can_read_its_old_fallback_control_slot(tmp_path, other_epoch):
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
            original, binding_epoch=other_epoch, lease=Lease("codex", "other-thread")
        )
        rig.manager.read_notifications(rig.session, 0, 50, codex_thread="other-thread")
        rig.view.target = replace(original, binding_epoch=3)
        assert await rig.manager._settle_in_flight(rig.session)
        rig.manager.read_notifications(rig.session, 0, 50, codex_thread="thread")
        assert not await rig.manager._settle_in_flight(rig.session)

    asyncio.run(run())


@pytest.mark.parametrize("during", ["verification", "room_read"])
def test_room_notice_survives_credential_rotation(tmp_path, during):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        control = {
            "event_id": 20,
            "kind": "idle_check",
            "room_id": ROOM,
            "text": "Please check in.",
        }
        rig.manager.enqueue_room_notice(rig.session, control)
        entered, resume = asyncio.Event(), asyncio.Event()
        original_verify = rig.view.verify_session_member
        original_request = rig.server.request
        room_reads = []

        async def verify(identity):
            if during == "verification" and not resume.is_set():
                entered.set()
                await resume.wait()
            return await original_verify(identity)

        async def request(method, path, token, **kwargs):
            if path == f"/rooms/{ROOM}":
                room_reads.append(token)
                if during == "room_read" and not resume.is_set():
                    entered.set()
                    await resume.wait()
                if token != rig.view.target.member_token:
                    raise ClientError("unauthorized", "Old credential")
            return await original_request(method, path, token, **kwargs)

        rig.view.verify_session_member = verify
        rig.server.request = request
        attempt = asyncio.create_task(
            rig.manager._deliver_room_notices("token", rig.session)
        )
        await asyncio.wait_for(entered.wait(), 2)
        rig.view.target = replace(
            rig.view.target, member_token="next", binding_epoch=2, revision=2
        )
        resume.set()
        assert await attempt
        assert rig.store.pending_room_notices("scope") == [control]
        assert room_reads == ([] if during == "verification" else ["token"])
        assert not await rig.manager._deliver_room_notices("next", rig.session)
        assert len(rig.queue.sent) == 1

    asyncio.run(run())


def test_session_cleanup_preserves_live_locks_and_newer_binding_fences(tmp_path):
    async def run():
        import gc
        import weakref

        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        manager = rig.manager
        manager.enqueue_mention(rig.session, notice(99), "")
        manager.contact_for("scope")
        manager.on_binding_transition(
            BindingTransition("hold", MEMBER, "scope", 1, IDENTITY)
        )
        held = manager._dispatch_locks.setdefault("thread", asyncio.Lock())
        ref = weakref.ref(held)
        async with held:
            old = rig.view.target
            rig.view.target = None
            manager.forget_session(IDENTITY, "scope", 1)
            assert not manager._can_submit(old)
            assert "scope" not in manager._contacts
            assert "scope" not in manager._held_scopes
            competing = manager._dispatch_locks.setdefault("thread", asyncio.Lock())
            assert competing is held
            assert competing.locked()
            del competing
        del held
        gc.collect()
        assert ref() is None and "thread" not in manager._dispatch_locks

        new_id = ("new", "session")
        manager.on_binding_transition(
            BindingTransition("hold", MEMBER, "scope", 2, new_id)
        )
        manager.forget_session(IDENTITY, "scope", 2)
        assert manager._held("scope")
        manager.on_binding_transition(
            BindingTransition("verified", MEMBER, "scope", 2, new_id)
        )
        assert not manager._held("scope")
        manager.on_binding_transition(
            BindingTransition("hold", MEMBER, "scope", 1, IDENTITY)
        )
        assert not manager._held("scope")

    asyncio.run(run())


@pytest.mark.parametrize("during", ["names", "messages", "board"])
def test_mention_read_rotation_preserves_the_pending_wake(tmp_path, during):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        ping = notice(12)
        rig.manager.enqueue_mention(rig.session, ping, "")
        entered, resume = asyncio.Event(), asyncio.Event()
        original_names = rig.manager._names
        original_request = rig.server.request
        inputs = []

        async def names(*args):
            result = await original_names(*args)
            if during == "names":
                entered.set()
                await resume.wait()
            return result

        async def request(method, path, token, **kwargs):
            inputs.append(path)
            if path.endswith("/messages") and during == "board":
                return {"messages": [{"message_id": 12, "text": "ping"}]}
            if path.endswith("/" + during):
                entered.set()
                await resume.wait()
                raise ClientError("not_registered", "Revoked credential")
            if token != rig.view.target.member_token:
                raise ClientError("not_registered", "Revoked credential")
            return await original_request(method, path, token, **kwargs)

        rig.manager._names = names
        rig.server.request = request
        attempt = asyncio.create_task(rig.hand_off(12))
        await asyncio.wait_for(entered.wait(), 2)
        rig.view.target = replace(
            rig.view.target, revision=2, binding_epoch=2, member_token="successor"
        )
        resume.set()
        assert (await attempt)[0] == "waiting"
        if during == "names":
            assert inputs == []
        assert not rig.queue.sent
        assert not rig.store.mention_handled("scope", 12)

    asyncio.run(run())


@pytest.mark.parametrize("already_cached", [True, False])
def test_handling_during_recovery_beats_an_older_server_page(tmp_path, already_cached):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        snap = {
            "kind": "mention",
            "wake_taken": False,
            "event_id": 21,
            "message": {**notice(21), "text": "ping"},
        }
        if already_cached:
            rig.manager.enqueue_mention(rig.session, notice(21), "")
        rig.view.target = replace(rig.view.target, binding_epoch=3, revision=3)
        entered, resume = asyncio.Event(), asyncio.Event()
        original_request = rig.server.request

        async def request(method, path, token, **kwargs):
            if path == "/inbox":
                entered.set()
                await resume.wait()
                return {"events": [snap]}
            return await original_request(method, path, token, **kwargs)

        rig.server.request = request
        scan = asyncio.create_task(rig.manager.sync_notifications(rig.session))
        await entered.wait()
        await rig.manager.complete_mentions(rig.session, [21])
        resume.set()
        await scan
        assert rig.store.undecided("scope", epoch=3) == []

    asyncio.run(run())


def test_fresh_server_recovery_supersedes_an_older_local_handled_projection(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.manager.enqueue_mention(rig.session, notice(18), "")
        rig.store.mark_handled("scope", 18)
        # A restored Server is authoritative for the new epoch; its fresh
        # readable unprocessed record supersedes an older local projection.
        rig.view.target = replace(rig.view.target, binding_epoch=3, revision=3)
        rig.server.events = [
            {
                "kind": "mention",
                "wake_taken": False,
                "event_id": 18,
                "message": {**notice(18), "text": "ping"},
            }
        ]
        await rig.manager.sync_notifications(rig.session)
        assert [v["event_id"] for v in rig.store.undecided("scope", epoch=3)] == [18]

    asyncio.run(run())


def test_handled_during_message_read_does_not_dispatch_another_prompt(tmp_path):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.manager.enqueue_mention(rig.session, notice(17), "")
        entered, resume = asyncio.Event(), asyncio.Event()
        original = rig.server.request

        async def pause(method, path, token, **kwargs):
            if path.endswith("/messages"):
                entered.set()
                await resume.wait()
            return await original(method, path, token, **kwargs)

        rig.server.request = pause
        send = asyncio.create_task(rig.hand_off(17))
        await entered.wait()
        await rig.manager.complete_mentions(rig.session, [17])
        resume.set()
        await send
        assert rig.queue.sent == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "reply_room,reply_id,available",
    [
        (ROOM, 11, True),
        (str(UUID(int=99)), 14, True),
        (ROOM, 14, False),
    ],
)
def test_reply_during_uncached_recovery_still_requires_room_and_chronology(
    tmp_path, reply_room, reply_id, available
):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        rig.view.target = replace(rig.view.target, binding_epoch=3, revision=3)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def page(method, path, token, **kwargs):
            assert method == "GET" and path == "/inbox"
            entered.set()
            await resume.wait()
            return {
                "events": [
                    {
                        "kind": "mention",
                        "wake_taken": False,
                        "event_id": 47,
                        "message": {
                            **notice(47),
                            "message_id": 12,
                            "text": "ping",
                        },
                    }
                ]
            }

        rig.server.request = page
        scan = asyncio.create_task(rig.manager.sync_notifications(rig.session))
        await entered.wait()
        params = {"room_id": reply_room, "client_message_id": "wake-47", "text": "done"}
        rig.manager.note_session_activity(
            rig.session, "send_message", params, {**params, "message_id": reply_id}
        )
        resume.set()
        await scan
        assert bool(rig.store.undecided("scope", epoch=3)) is available

    asyncio.run(run())


class OneShotView(BindingView):
    def wake_policy_key(self, identity): return 'test-policy'

    async def verify_session_member(self, identity):
        return {**await super().verify_session_member(identity), 'wake_batches': True}


class OneShotDriver:
    one_shot_batch_available = True

    def __init__(self, outcome=True):
        self.outcome = outcome
        self.sent = []
        self.received = asyncio.Event()

    def batch_fits(self, address, text): return True

    async def __call__(self, address, token, text, *, permitted=None):
        if permitted is not None:
            assert permitted() and permitted()
        self.sent.append(text)
        self.received.set()
        if self.outcome == 'crash': raise asyncio.CancelledError
        return self.outcome


def test_one_shot_batches_mentions_arriving_during_window(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0.2)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'one-shot')) as db:
            store, driver = NoticeStore(db), OneShotDriver()
            rig = Rig(store, view=OneShotView(), queue=driver)
            rig.manager.enqueue_mention(rig.session, notice(1), '')
            task = asyncio.create_task(rig.manager.deliver_loop(None, rig.session))
            try:
                await asyncio.sleep(0.05)
                rig.manager.enqueue_mention(rig.session, notice(2), '')
                signal = asyncio.create_task(driver.received.wait())
                done, _ = await asyncio.wait((task, signal), timeout=5, return_when=asyncio.FIRST_COMPLETED)
                if task in done: task.result()
                assert signal in done
                for _ in range(100):
                    if store.state('scope', 2)['harness_state'] == 'submitted': break
                    await asyncio.sleep(0.01)
                assert len(driver.sent) == 1
                assert driver.sent[0].index('Event: 1,') < driver.sent[0].index('Event: 2,')
                assert store.state('scope', 1)['harness_state'] == 'submitted'
                assert store.state('scope', 2)['harness_state'] == 'submitted'
                assert store.dispatch_slot(rig.view.target.lease.dispatch_key) is None
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


@pytest.mark.parametrize('outcome', [None, 'crash'])
def test_one_shot_unknown_does_not_resend_and_recovers_slot(monkeypatch, tmp_path, outcome):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'one-shot')) as db:
            store, driver = NoticeStore(db), OneShotDriver(outcome)
            rig = Rig(store, view=OneShotView(), queue=driver)
            for event in (1, 2): rig.manager.enqueue_mention(rig.session, notice(event), '')
            if outcome == 'crash':
                with pytest.raises(asyncio.CancelledError):
                    await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)])
                assert store.dispatch_slot(rig.view.target.lease.dispatch_key).phase == 'unknown'
                assert not await rig.manager._settle_in_flight(rig.session)
            else:
                state, selected = await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)])
                assert state == 'unknown' and selected == (1, 2)
            assert len(driver.sent) == 1
            assert store.dispatch_slot(rig.view.target.lease.dispatch_key) is None
            assert [store.state('scope', event)['harness_state'] for event in (1, 2)] == ['unknown', 'unknown']
            assert store.undecided('scope') == []
    asyncio.run(run())


def test_one_shot_stops_at_adapter_prefix_limit_without_reserving_tail(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    class Limited(OneShotDriver):
        def batch_fits(self, address, text): return 'Event: 3,' not in text
    async def run():
        with closing(sqlite3.connect(tmp_path / 'limit')) as db:
            store, driver = NoticeStore(db), Limited()
            rig = Rig(store, view=OneShotView(), queue=driver)
            for event in (1, 2, 3): rig.manager.enqueue_mention(rig.session, notice(event), '')
            state, selected = await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2),notice(3)])
            assert state == 'submitted' and selected == (1, 2)
            assert 'Event: 3,' not in driver.sent[0]
            assert store.state('scope', 3)['harness_state'] is None
    asyncio.run(run())


def test_one_shot_remembers_callback_refusal_even_if_permission_returns(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'refusal')) as db:
            store, view = NoticeStore(db), OneShotView()
            class Refused(OneShotDriver):
                async def __call__(self, address, token, text, *, permitted=None):
                    assert permitted()
                    prior = view.target
                    view.target = replace(prior, wake_connected=False)
                    assert not permitted()
                    view.target = prior
                    return False
            rig = Rig(store, view=view, queue=Refused())
            for event in (1, 2): rig.manager.enqueue_mention(rig.session, notice(event), '')
            state, selected = await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)])
            assert state == 'waiting' and selected is None
            assert [store.state('scope', n)['harness_state'] for n in (1, 2)] == ['waiting', 'waiting']
            assert store.dispatch_slot(view.target.lease.dispatch_key) is None
    asyncio.run(run())


def test_one_shot_finish_failure_preserves_result_for_idempotent_recovery(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    class FlakyServer(Server):
        def __init__(self):
            super().__init__()
            self.fail = True
        async def request(self, method, path, token, *, query=None, body=None):
            if path == '/inbox/wake-batch' and body['action'] == 'finish' and self.fail:
                self.fail = False
                raise ClientError('unavailable', 'temporarily offline')
            return await super().request(method, path, token, query=query, body=body)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'finish')) as db:
            store, driver = NoticeStore(db), OneShotDriver(True)
            rig = Rig(store, view=OneShotView(), server=FlakyServer(), queue=driver)
            for event in (1, 2): rig.manager.enqueue_mention(rig.session, notice(event), '')
            with pytest.raises(ClientError):
                await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)])
            assert store.dispatch_slot(rig.view.target.lease.dispatch_key).phase == 'submitted'
            assert not await rig.manager._settle_in_flight(rig.session)
            assert len(driver.sent) == 1
            assert [store.state('scope', n)['harness_state'] for n in (1, 2)] == ['submitted', 'submitted']
            assert store.dispatch_slot(rig.view.target.lease.dispatch_key) is None
    asyncio.run(run())


def test_one_shot_handled_first_during_window_wakes_next_iteration(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0.1)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'handled')) as db:
            store, driver = NoticeStore(db), OneShotDriver()
            rig = Rig(store, view=OneShotView(), queue=driver)
            for event in (1, 2): rig.manager.enqueue_mention(rig.session, notice(event), '')
            rig.session.harness_changed.clear()
            task = asyncio.create_task(rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)]))
            await asyncio.sleep(0.02)
            store.mark_handled('scope', 1)
            state, selected = await asyncio.wait_for(task, 3)
            assert (state, selected) == ('waiting', None)
            assert rig.session.harness_changed.is_set()
            assert store.state('scope', 2)['harness_state'] is None
            assert driver.sent == []
    asyncio.run(run())


def test_one_shot_rechecks_every_notice_after_server_reserve(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'revoked')) as db:
            store, view, driver = NoticeStore(db), OneShotView(), OneShotDriver()
            allowed = {1, 2}
            view.wake_allowed = lambda identity, item: item['event_id'] in allowed
            class ServerRevokes(Server):
                async def request(self, method, path, token, *, query=None, body=None):
                    if path == '/inbox/wake-batch' and body['action'] == 'reserve': allowed.remove(2)
                    return await super().request(method, path, token, query=query, body=body)
            rig = Rig(store, view=view, server=ServerRevokes(), queue=driver)
            for event in (1, 2): rig.manager.enqueue_mention(rig.session, notice(event), '')
            state, selected = await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)])
            assert (state, selected) == ('waiting', None)
            assert driver.sent == []
            assert [store.state('scope', n)['harness_state'] for n in (1, 2)] == ['waiting', 'waiting']
            assert store.dispatch_slot(view.target.lease.dispatch_key) is None
    asyncio.run(run())


def test_one_shot_legacy_server_uses_existing_single_wake(monkeypatch, tmp_path):
    from teamup_client import _delivery

    async def no_batch_wait(*args): raise AssertionError('legacy server must not coalesce')
    monkeypatch.setattr(_delivery.asyncio, 'sleep', no_batch_wait)
    class Single(OneShotDriver):
        async def __call__(self, address, token, text, *, permitted=None):
            self.sent.append(text)
            return True
    async def run():
        with closing(sqlite3.connect(tmp_path / 'legacy')) as db:
            store, driver = NoticeStore(db), Single()
            rig = Rig(store, view=BindingView(), queue=driver)
            for event in (1, 2): rig.manager.enqueue_mention(rig.session, notice(event), '')
            state, selected = await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2)])
            assert (state, selected) == ('submitted', None)
            assert len(driver.sent) == 1 and 'wake-1' in driver.sent[0]
            assert store.state('scope', 2)['harness_state'] is None
    asyncio.run(run())


def test_one_shot_stops_at_denied_event_without_borrowing_permission(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    async def run():
        with closing(sqlite3.connect(tmp_path / 'policy')) as db:
            store, view, driver = NoticeStore(db), OneShotView(), OneShotDriver()
            view.wake_allowed = lambda identity, item: item['event_id'] != 2
            rig = Rig(store, view=view, queue=driver)
            for event in (1, 2, 3): rig.manager.enqueue_mention(rig.session, notice(event), '')
            state, selected = await rig.manager._hand_off('token', rig.session, notice(1), following=[notice(2), notice(3)])
            assert (state, selected) == ('submitted', None)
            assert len(driver.sent) == 1 and 'wake-1' in driver.sent[0]
            assert 'wake-2' not in driver.sent[0] and 'wake-3' not in driver.sent[0]
            assert store.state('scope', 2)['harness_state'] == 'not_allowed'
            assert store.state('scope', 3)['harness_state'] is None
    asyncio.run(run())


def test_one_shot_keeps_each_room_board_and_global_order(monkeypatch, tmp_path):
    from teamup_client import _delivery

    monkeypatch.setattr(_delivery, 'ONE_SHOT_COALESCE_SECONDS', 0)
    other_room = str(UUID(int=99))
    class MultiRoom(Server):
        async def request(self, method, path, token, *, query=None, body=None):
            result = await super().request(method, path, token, query=query, body=body)
            if path == f'/rooms/{other_room}/messages':
                result['delivery_board'] = {'version': 9, 'rules':'other-rules', 'protocol':'other-protocol'}
            return result
    async def run():
        with closing(sqlite3.connect(tmp_path / 'rooms')) as db:
            store, driver = NoticeStore(db), OneShotDriver()
            rig = Rig(store, view=OneShotView(), server=MultiRoom(), queue=driver)
            store.remember_room('scope', other_room, 'Other room')
            events = [notice(1), {**notice(2), 'room_id':other_room}, notice(3)]
            for event in events: rig.manager.enqueue_mention(rig.session, event, '')
            state, selected = await rig.manager._hand_off('token', rig.session, events[0], following=events[1:])
            assert state == 'submitted' and selected == (1, 2, 3)
            text = driver.sent[0]
            assert text.index('Event: 1,') < text.index('Event: 2,') < text.index('Event: 3,')
            assert 'Room board v9:' in text and 'other-rules' in text and 'other-protocol' in text
            assert text.count('Room board v1:') == 2
    asyncio.run(run())


def test_arrivals_reauthorize_board_and_generation_without_losing_cursor(tmp_path):
    async def run():
        generation = "a" * 32
        row = {
            "event_id": 1, "kind": "member_joined", "room_id": ROOM,
            "member_id": SENDER, "role_description": "Peer",
        }
        room = {
            "room_id": ROOM, "membership_id": generation, "arrival_readable": True,
            "acked_board_version": 1, "current_board_version": 1,
        }
        online = False

        async def request(method, path, token, *, query):
            assert (method, path, token, query) == ("GET", "/rooms", "token", {"include_membership": "true"})
            if not online:
                raise ClientError("unavailable", "offline")
            return {"rooms": [room]}

        path = tmp_path / "notices"
        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            store.record_arrival("scope", generation, row)
            store.record_arrival("scope", generation, row)
            store.record_departure("scope", 2, ROOM)
            rig = Rig(store, server=SimpleNamespace(request=request))
            permitted = await rig.manager.readable_arrivals(rig.session)
            assert not permitted
            assert rig.manager.unread_status("scope", permitted).get("unread_room_notices", 0) == 0
            page = rig.manager.read_notifications(rig.session, 0, 1, arrivals=permitted)
            assert [item["event_id"] for item in page["notifications"]] == [2]

        with closing(sqlite3.connect(path)) as db:
            store = NoticeStore(db)
            rig = Rig(store, server=SimpleNamespace(request=request))
            manager, session = rig.manager, rig.session
            online = True
            room["current_board_version"] = 2
            assert not await manager.readable_arrivals(session)
            room["acked_board_version"] = 2
            room["arrival_readable"] = False
            assert not await manager.readable_arrivals(session)
            room["arrival_readable"] = True
            allowed = await manager.readable_arrivals(session)
            assert manager.unread_status("scope", allowed)["unread_room_notices"] == 1
            filtered = manager.read_notifications(session, 2, 10, rooms=frozenset(), arrivals=allowed)
            assert filtered["notifications"] == []
            assert manager.read_notifications(session, 2, 10, arrivals=allowed)["notifications"] == [row]
            assert manager.read_notifications(session, 2, 10, arrivals=allowed)["notifications"] == []
            assert manager.unread_status("scope", allowed) == {"unread_mentions": 0}
            assert store.next_pending("scope") is None
            room["membership_id"] = "b" * 32
            assert not await manager.readable_arrivals(session)
            assert not store.arrival_generations("scope", unread_only=False)

    asyncio.run(run())


def test_arrivals_withheld_during_rebind_or_ambiguous_membership(tmp_path):
    async def run():
        with closing(sqlite3.connect(tmp_path / "arrivals")) as db:
            store = NoticeStore(db)
            store.record_arrival(
                "scope", "a" * 32,
                {"kind": "member_joined", "room_id": ROOM, "event_id": 4,
                     "member_id": SENDER, "role_description": "Tester"},
            )
            view = BindingView()
            fits = {"room_id": ROOM, "membership_id": "a" * 32, "arrival_readable": True,
                        "acked_board_version": 1, "current_board_version": 1}
            changed = False

            async def request(*args, **kwargs):
                if changed:
                    view.target = replace(view.target, revision=view.target.revision + 1)
                    return {"rooms": []}
                return {"rooms": [fits, fits | {"membership_id": "b" * 32}]}

            rig = Rig(store, server=SimpleNamespace(request=request), view=view)
            assert not await rig.manager.readable_arrivals(rig.session)
            changed = True
            with pytest.raises(ClientError) as failure:
                await rig.manager.readable_arrivals(rig.session)
            assert failure.value.code == "binding_changed"
            assert store.arrival_generations("scope", unread_only=False) == {(ROOM, "a" * 32)}

    asyncio.run(run())


@pytest.mark.parametrize("case", ["restart", "unread", "other_thread", "new_epoch", "retract"])
def test_reconcile_interrupted_control_only_after_matching_read(tmp_path, case):
    async def run():
        path = tmp_path / "notices"
        db = sqlite3.connect(path)
        rig = Rig(NoticeStore(db))
        target = rig.view.target
        rig.manager.enqueue_room_notice(
            rig.session, {"event_id": 20, "kind": "idle_check", "room_id": ROOM},
        )
        await rig.manager._submit(
            target, rig.queue, "control", 20, "Check in", permitted=lambda: True,
        )
        if case != "unread":
            rig.manager.read_notifications(
                rig.session, 0, 50, codex_thread="other" if case == "other_thread" else "thread"
            )
        db.close()
        rig = Rig(NoticeStore(sqlite3.connect(path)))
        rig.queue.status = "interrupted_control"
        if case == "new_epoch":
            rig.view.target = replace(target, binding_epoch=target.binding_epoch + 1)
        if case == "retract":
            slot = rig.store.dispatch_slot(target.lease.dispatch_key)
            assert await rig.manager._reconcile_slot(target, slot, retract=True)
            return
        assert await rig.manager._settle_in_flight(rig.session) == (case != "restart")
        assert not rig.queue.sent
        if case == "restart":
            assert not await rig.manager._settle_in_flight(rig.session)
            await rig.manager._submit(
                rig.view.target, rig.queue, "control", 21, "Next", permitted=lambda: True,
            )
            assert len(rig.queue.sent) == 1 and rig.queue.sent[0][0].startswith("control-21-")

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["idle_check", "liveness_check", "member_unresponsive"])
def test_only_proven_ended_check_ins_can_clear_while_unread(tmp_path, kind):
    async def run():
        now = 100
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")), clock=lambda: now)
        target = rig.view.target
        rig.manager.enqueue_room_notice(
            rig.session, {"event_id": 20, "kind": kind, "room_id": ROOM},
        )
        await rig.manager._submit(target, rig.queue, "control", 20, "Check in", permitted=lambda: True)
        rig.queue.status = "interrupted_control"
        settle = rig.manager._settle_in_flight
        assert await settle(rig.session)
        now = 159.999
        assert await settle(rig.session)
        now = 160
        rig.queue.status = "ambiguous"
        assert await settle(rig.session)
        rig.queue.status = "interrupted_control"
        assert await settle(rig.session) == (kind == "member_unresponsive")
        assert rig.store.unread_room_notices(target.scope) == 1
        assert len(rig.queue.sent) == 1

    asyncio.run(run())


@pytest.mark.parametrize("rebind", [False, True])
def test_interrupted_observers_serialize_and_recheck_authority(tmp_path, rebind):
    async def run():
        rig = Rig(NoticeStore(sqlite3.connect(tmp_path / "notices")))
        target = rig.view.target
        rig.manager.enqueue_room_notice(
            rig.session, {"event_id": 20, "kind": "idle_check", "room_id": ROOM},
        )
        await rig.manager._submit(target, rig.queue, "control", 20, "Check in", permitted=lambda: True)
        rig.manager.read_notifications(rig.session, 0, 50, codex_thread="thread")
        observations = []

        async def inspect(*args, **kwargs):
            observations.append(True)
            await asyncio.sleep(0)
            if rebind:
                rig.view.target = replace(target, binding_epoch=target.binding_epoch + 1)
            return "interrupted_control"

        rig.queue.inspect_in_flight = inspect
        settle = rig.manager._settle_in_flight
        if rebind:
            assert await settle(rig.session)
        else:
            assert await asyncio.gather(settle(rig.session), settle(rig.session)) == [False, False]
        assert len(observations) == 1
        assert (rig.store.dispatch_slot(target.lease.dispatch_key) is not None) == rebind

    asyncio.run(run())


_OLDER_NOTICE_COLUMNS = {
    "notices": (
        "state", "attempts", "preview", "harness_state", "delivery_epoch",
        "redeliver_count", "completed_on_server",
    ),
    "dm_notices": ("state", "attempts", "harness_state", "delivery_epoch", "seen"),
    "codex_dispatch_slots": (
        "batch_revision", "batch_sealed", "candidate_writing", "control_digest",
        "unresolved_since", "confirmed", "candidate", "earlier",
    ),
    "sessions": ("harness", "server_release"),
}


def _store_schema(path):
    with closing(sqlite3.connect(path)) as db:
        tables = [
            row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        return {
            table: list(db.execute(f"PRAGMA table_info({table})"))
            for table in tables
        }


def test_fresh_notice_store_runs_one_transaction_with_full_durability(tmp_path):
    statements = []
    with closing(sqlite3.connect(tmp_path / "notices")) as db:
        db.set_trace_callback(statements.append)
        NoticeStore(db)
        assert db.execute("PRAGMA synchronous").fetchone() == (2,)
    assert not [
        statement for statement in statements
        if statement.lstrip().upper().startswith("ALTER TABLE")
    ]
    assert [
        statement for statement in statements
        if statement.strip().upper() == "COMMIT"
    ] == ["COMMIT"]


@pytest.mark.parametrize(
    "kind",
    ["notices", "dm_notices", "codex_dispatch_slots", "sessions", "all"],
)
def test_migrated_notice_store_schema_matches_fresh(tmp_path, kind):
    fresh = tmp_path / "fresh"
    with closing(sqlite3.connect(fresh)) as db:
        NoticeStore(db)
    older = tmp_path / "older"
    with closing(sqlite3.connect(older)) as db:
        NoticeStore(db)
        tables = (
            _OLDER_NOTICE_COLUMNS if kind == "all" else {kind: _OLDER_NOTICE_COLUMNS[kind]}
        )
        for table, columns in tables.items():
            for column in reversed(columns):
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        db.commit()
    migrated = []
    with closing(sqlite3.connect(older)) as db:
        db.set_trace_callback(migrated.append)
        NoticeStore(db)
    assert [s for s in migrated if s.lstrip().upper().startswith("ALTER TABLE")]
    assert _store_schema(older) == _store_schema(fresh)


_OLDER_CREATE = (
    """CREATE TABLE notices (
        binding_scope TEXT NOT NULL, event_id INTEGER NOT NULL,
        room_id TEXT NOT NULL, message_id INTEGER NOT NULL,
        sender_member_id TEXT NOT NULL, PRIMARY KEY (binding_scope, event_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE dm_notices (
        binding_scope TEXT NOT NULL, event_id INTEGER NOT NULL,
        dm_id TEXT NOT NULL, message_id INTEGER NOT NULL,
        sender_member_id TEXT NOT NULL, PRIMARY KEY (binding_scope, event_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE codex_dispatch_slots (
        thread_id TEXT PRIMARY KEY, binding_scope TEXT NOT NULL,
        binding_epoch INTEGER NOT NULL, kind TEXT NOT NULL,
        event_id INTEGER NOT NULL, phase TEXT NOT NULL, submission_id TEXT,
        server_tracked INTEGER NOT NULL, notice_read INTEGER NOT NULL DEFAULT 0,
        attempt INTEGER NOT NULL DEFAULT 1
    ) WITHOUT ROWID""",
    """CREATE TABLE sessions (
        harness_instance_id TEXT NOT NULL, session_key TEXT NOT NULL,
        member_token TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected')),
        PRIMARY KEY (harness_instance_id, session_key)
    ) WITHOUT ROWID""",
)


def test_main_pre_change_schema_migrates_to_the_fresh_schema(tmp_path):
    fresh = tmp_path / "fresh"
    with closing(sqlite3.connect(fresh)) as db:
        NoticeStore(db)
    old = tmp_path / "old"
    with closing(sqlite3.connect(old)) as db:
        for statement in _OLDER_CREATE:
            db.execute(statement)
        db.commit()
    migrated = []
    with closing(sqlite3.connect(old)) as db:
        db.set_trace_callback(migrated.append)
        NoticeStore(db)
    assert [s for s in migrated if s.lstrip().upper().startswith("ALTER TABLE")]
    assert _store_schema(old) == _store_schema(fresh)


def test_invalid_state_is_rejected_on_fresh_and_migrated_stores(tmp_path):
    for kind in ("fresh", "migrated"):
        path = tmp_path / kind
        with closing(sqlite3.connect(path)) as db:
            if kind == "migrated":
                for statement in _OLDER_CREATE:
                    db.execute(statement)
            NoticeStore(db)
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    """INSERT INTO notices
                    (binding_scope, event_id, room_id, message_id, sender_member_id, state)
                    VALUES ('scope', 1, 'room', 1, 'sender', 'bogus')"""
                )
