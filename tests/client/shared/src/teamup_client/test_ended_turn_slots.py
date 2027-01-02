"""Independent contract tests for "An ended turn never blocks later mentions" (#1026).

Contract under test, at commit 983b6aeab7dd9e23548311f98d9955636940dccf:

* ``docs/modules/mcp-client-v1.md``: "An ended turn never blocks later mentions (#1026)",
  "Wake delivery progress (#402)" and "Wake readiness";
* ``docs/modules/dsh-wake-queue.md``: "An ended turn, and the owner's release";
* ``docs/modules/harness-delivery.md``: "Codex submission and turn correlation";
* the Lab lead's decision on a move to another device (issue comment 8244671735).

The product code does not implement this contract yet, so many tests fail on purpose. Each
failure is an assertion about the contract; a failure of the rig itself (an unexpected Server
route, for example) is reported as an error and must be fixed here, not in the product.

The rig is the unit style of ``test_delivery.py`` with fakes of its own: a binding view, a
Server that keeps the completion record, one queue driver per harness whose observations the
test scripts, a real ``NoticeStore`` on sqlite and a real ``DeliveryManager``. Delivery is
driven with ``manager._hand_off(...)``, reconciliation with ``manager._settle_in_flight(session)``
and the status with ``manager.wake_delivery(IDENTITY, READY)``. A notice "goes out" through the
real ``deliver_loop``, which the rig runs until nothing new is written or asked, so the tests
do not depend on where an implementation puts the delivery of a queued notice.

What depends on the agent rather than on TeamUp is never faked; each such test says so in its
docstring.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import pytest
from teamup_client import _coordinator
from teamup_client._binding_types import Lease, WakeTarget
from teamup_client._config import Binding
from teamup_client._delivery import DeliveryManager
from teamup_client._notices import NoticeStore, open_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator
from teamup_client.wake_driver import WakeObservation, wake_input_digest

# --- the wire names of the Lab lead's decisions (issue comments 8246435483 and 8246526190) ------
# `GET /sync/capabilities` advertises `reachability_held` and `wake_settlement`;
# `taken_event_ids` goes with `finish` of wake-batch and `settle` of wake-attempt;
# `wake_taken` (`true`, `false` or `null`) is on every event of the unprocessed page, and a
# missing value means `null`; `wake_settlement=true` goes on the inbox reads of a session whose
# wake-ups are all reserved first.
CAPABILITIES_PATH = "/sync/capabilities"
TAKEN_EVENT_IDS = "taken_event_ids"
WAKE_TAKEN = "wake_taken"
WAKE_SETTLEMENT = "wake_settlement"
# The one shape the decision leaves to the Server: the coordinates of the turn that took the
# event, which the mark keeps.
TAKEN_TURN = "wake_taken_turn"
#
# The DSH bridge's read-only inspection for the owner release (dsh-wake-queue.md): the bridge
# action `inspect` answers `inspected` with `queue` (`empty`, `pending` or `unknown`) and `turn`
# (`idle`, `active` or `unknown`). The contract does not name the adapter method that carries
# it; the shared Client already defines the two optional read-only observations of the owner
# release, ``QueueInspector.inspect_queue`` and ``TurnInspector.inspect_turn``
# (teamup_client.wake_driver), so the fake bridge answers through them, where the bridge's
# `idle` turn is spelled `ended`.
QUEUE_EMPTY, QUEUE_ITEMS, QUEUE_UNREADABLE = "empty", "pending", "unknown"
TURN_NONE, TURN_ACTIVE, TURN_UNCLEAR = "ended", "active", "unknown"
# -------------------------------------------------------------------------------------------------
ROOM, OTHER_ROOM, MEMBER, SENDER, DM_ID = (str(UUID(int=n)) for n in (1, 2, 3, 4, 5))
THREAD, OTHER_THREAD = str(UUID(int=6)), str(UUID(int=7))
DSH_SESSION = "152ad3a8-7be4-4330-9753-8a969e72d752"
IDENTITY = ("harness", "session")
SCOPE = "scope"
OWNER = "owner"
READY = {"state": "ready", "poll": None, "rooms": None}
BOARD = {"version": 1, "rules": "rules", "protocol": "protocol"}

# The rule the reconciliation notice carries, quoted by the contract.
RULE_HEAD = "Check the receipt and any in-progress work first."
TAKEOVER_RULE = (
    'After a takeover from another chat, "found nothing" counts only with evidence that the '
    "earlier chat can no longer act, or when the outside service deduplicates by a key that both "
    "holders share for this mention and this action; otherwise that one action waits for your "
    "owner's confirmation, and other work continues."
)
# An affirmative claim that a turn ended. "it is unknown whether a turn took it or the turn
# ended", "no turn ended" and "not the turn ended" are not claims.
ENDED_CLAIM = re.compile(
    r"(?<!whether )(?<!if )(?<!or )(?<!nor )(?<!no )(?<!not )(?<!never )"
    r"\b(?:a|the) turn (?:has )?ended\b",
    re.IGNORECASE,
)


def message_id(event: int) -> int:
    return 500 + event


def body(event: int) -> str:
    """The room message behind an event: distinctive, and never a message reference."""
    return f"please review draft {message_id(event)}"


def mention(event: int, room: str = ROOM) -> dict:
    return {
        "event_id": event,
        "room_id": room,
        "sender_member_id": SENDER,
        "message_id": message_id(event),
    }


def dm_notice(event: int) -> dict:
    return {
        "event_id": event,
        "kind": "dm",
        "dm_id": DM_ID,
        "sender_member_id": SENDER,
        "message_id": message_id(event),
    }


def inbox_event(event: int, room: str = ROOM) -> dict:
    """One event of the Server's unprocessed page, before the Server adds its mark."""
    return {
        "event_id": event,
        "kind": "mention",
        "message": {**mention(event, room), "text": body(event)},
    }
def digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def norm(text: str) -> str:
    return " ".join(text.replace("\u201c", '"').replace("\u201d", '"').split())


def is_notice(text: str) -> bool:
    """A wake-up that carries the contract's check-first rule for the Agent."""
    return RULE_HEAD in norm(text)


def names(text: str, event: int) -> bool:
    """The text names the mention by event ID and message reference."""
    return f"msg-{message_id(event)}" in text and re.search(rf"\b{event}\b", text) is not None


def texts(writes) -> list[str]:
    return [text for _, _, text in writes]


def notices_for(writes, event: int) -> list[str]:
    return [text for text in texts(writes) if is_notice(text) and names(text, event)]


def instructions_for(writes, event: int) -> list[str]:
    """Wake-ups that carry the original message as an instruction."""
    return [text for text in texts(writes) if body(event) in text]


def event_of(marker) -> int:
    """The event a dispatch marker belongs to."""
    return next(int(part) for part in str(marker).split("-") if part.isdigit())


def only(items: list, what: str):
    assert len(items) == 1, f"expected exactly one {what}, found {len(items)}"
    return items[0]


class Crash(BaseException):
    """The process dies between the Client's record and the external write."""


class View:
    """The narrow binding view the delivery manager reads (teamup_client._binding_types)."""

    secure_private = True
    signed_in_console = True

    def __init__(self, *, kind="codex", address=THREAD, epoch=1, profile=None, capabilities=None):
        self.target = WakeTarget(
            IDENTITY, MEMBER, "token", SCOPE, 1, epoch, True, Lease(kind, address), kind,
        )
        self.capabilities = dict(
            capabilities or {"reachability_held": True, "wake_settlement": True}
        )
        self.profile = {
            **(profile if profile is not None else {"member_id": MEMBER, "binding_epoch": epoch}),
            # The decision names GET /sync/capabilities. The rig mirrors the same two flags in
            # the member profile, so an implementation that receives them from its binding
            # layer reads the same values as one that asks the Server.
            **self.capabilities,
        }
        self.admitted = None  # None admits every mention and room notice
        self.dm = True
        self.outcomes: list[str] = []

    def wake_target(self, identity):
        return self.target

    async def verify_session_member(self, identity):
        return dict(self.profile)

    def require_session_binding(self, identity, revision=None):
        if revision is not None and revision != self.target.revision:
            raise ClientError("binding_changed", "Session changed")

    def wake_allowed(self, identity, notice):
        return self.target.wake_connected and (
            self.admitted is None or self.admitted(notice)
        )

    def dm_allowed(self, identity, notice):
        return self.dm

    def wake_policy_key(self, identity):
        return ("policy",)

    def grant_room_wake(self, identity, room_id, event_id):
        return False

    def catch_up_permitted(self, identity, room_id, drivers):
        return False

    def record_wake_outcome(self, identity, outcome):
        self.outcomes.append(outcome)


class FakeServer:
    """The Server routes of the delivery path, with the completion record and the mark on events.

    The settlement rules of the Lab lead's decision (issue comment 8246435483) are modelled here,
    so that a test observes what the Client's own requests make the Server record:

    * a new event starts untaken; an event stored before the Server kept the mark (``legacy``)
      and an event with an open reservation are unknown;
    * a mention handed out for the first time by an inbox read without ``wake_settlement=true``
      is unknown from then on;
    * ``finish`` and ``settle`` carry ``taken_event_ids``: entries mark a turn that provably
      ended and took exactly those events, an empty list and ``retract`` mark a submission that
      provably never reached the app, and a missing field is unknown;
    * only the reserved single ID, or a prefix of the reserved manifest in its order, is
      accepted; anything else is ``invalid_request`` and changes nothing;
    * a repeated ``finish`` or ``settle`` after a lost answer succeeds and changes nothing, a
      batch that was never reserved is closed as today and marks nothing, and after
      ``binding_changed`` nothing is marked;
    * a settlement answers only for its own reservation under the current binding: one that
      arrives after a move, or for an earlier epoch than the reservation's, is
      ``binding_changed`` and rewrites no mark;
    * taken stays taken, and an event that was unknown before stays unknown when a later
      settlement leaves it in the untaken rest or retracts its reservation;
    * a Server that does not advertise ``wake_settlement`` marks nothing and shows no mark.
    """

    _MISSING = object()

    def __init__(self, *, log=None, capabilities=None):
        self.log = log if log is not None else []
        self.capabilities = dict(
            capabilities or {"reachability_held": True, "wake_settlement": True}
        )
        self.capability_reads = 0
        self.handled: set[int] = set()
        self.lookup_failures: set[int] = set()
        self.after_lookup = None
        self.lookup_reads: list[int] = []
        self.inbox_queries: list[dict] = []
        self.inbox_reads = 0
        self.break_inbox_after = 0
        self.fail_inbox = 0
        self.unprocessed: list[dict] = []
        self.rooms = {ROOM: "Release room", OTHER_ROOM: "Other room"}
        self.member_epoch = 1
        self.legacy: set[int] = set()
        self.wake_taken: dict[int, bool | None] = {}
        self.omit_mark: set[int] = set()
        self.handed_out: set[int] = set()
        self.attempts: dict[int, int] = {}  # event -> the epoch of its reservation
        self.batches: dict[int, tuple[int, list[int]]] = {}  # number -> (epoch, manifest)
        self.closed: dict[tuple, tuple[int, list[int], object]] = {}
        self.settlements: list[tuple[str, object]] = []
        self.refusals: list[tuple[str, object]] = []
        self.lose_answers = 0
        self.refuse_binding = False

    # -- what the unprocessed page shows -----------------------------------------------------------

    def mark_of(self, event: int) -> bool | None:
        """The mark of an event: True (a turn took it), False (none did) or None (unknown)."""
        if event in self.wake_taken:
            return self.wake_taken[event]
        if event in self.legacy or event in self.attempts:
            return None
        if any(event in manifest for _, manifest in self.batches.values()):
            return None
        return False

    def _page(self, query) -> list[dict]:
        declares = query.get(WAKE_SETTLEMENT) == "true"
        tracking = self.capabilities["wake_settlement"]
        events = [
            event for event in self.unprocessed if event["event_id"] > query["after"]
        ][: query["limit"]]
        records = []
        for event in events:
            eid = event["event_id"]
            if eid not in self.handed_out:
                self.handed_out.add(eid)
                if tracking and not declares and eid not in self.wake_taken:
                    self.wake_taken[eid] = None
            record = dict(event)
            if tracking and eid not in self.omit_mark:
                record[WAKE_TAKEN] = self.mark_of(eid)
                if record[WAKE_TAKEN] is True:
                    record[TAKEN_TURN] = {"thread_id": THREAD, "turn_id": "turn-A"}
            records.append(record)
        return records

    # -- reservations and settlements ---------------------------------------------------------------

    def _settle(self, action, body, key, epoch, manifest, receipt, taken):
        if (
            self.refuse_binding
            or body.get("binding_epoch") != self.member_epoch
            or body.get("binding_epoch") != epoch
        ):
            raise ClientError("binding_changed", "The binding changed")  # nothing is marked
        tracking = self.capabilities["wake_settlement"]
        if tracking and taken is not self._MISSING and (
            not isinstance(taken, list) or taken != manifest[: len(taken)]
        ):
            self.refusals.append((action, taken))
            raise ClientError("invalid_request", "taken_event_ids is not a prefix of the reservation")
        self._close(key, epoch, manifest, taken)
        if tracking:  # a Server that does not advertise wake_settlement marks nothing
            if taken is self._MISSING:
                for event in manifest:
                    if self.mark_of(event) is not True:
                        self.wake_taken[event] = None
            else:
                for event in manifest[: len(taken)]:
                    self.wake_taken[event] = True
                # The rest regains only the proof it had before this reservation: with the
                # reservation closed, its mark is its own record, or untaken when it has none.
        self.settlements.append((action, self._shown(taken)))
        if self.lose_answers:
            self.lose_answers -= 1
            raise ClientError("unavailable", "Connection lost")
        return receipt

    def _close(self, key, epoch, manifest, taken):
        if key[0] == "attempt":
            self.attempts.pop(key[1], None)
        else:
            self.batches.pop(key[1], None)
        self.closed[key] = (epoch, manifest, taken)

    def _again(self, action, body, key, receipt):
        """A repeated finish, settle or retract after a lost answer: the same result and no
        change. After a move it is stale as well, and still marks nothing."""
        epoch, _, taken = self.closed[key]
        if body.get("binding_epoch") != self.member_epoch or body.get("binding_epoch") != epoch:
            raise ClientError("binding_changed", "The binding changed")
        self.settlements.append((action, self._shown(taken)))
        return receipt

    def _batch(self, body):
        number, revision, action = body["batch_number"], body["revision"], body["action"]
        key = ("batch", number)
        if action == "reserve":
            self.batches[number] = (body["binding_epoch"], list(body["event_ids"]))
            return {"batch_number": number, "revision": revision}
        assert action == "finish", action
        receipt = {"batch_number": number, "revision": revision}
        if number in self.batches:
            epoch, manifest = self.batches[number]
            return self._settle("finish", body, key, epoch, manifest, receipt,
                                body.get(TAKEN_EVENT_IDS, self._MISSING))
        if key in self.closed:  # a repeated finish after a lost answer: the same result
            return self._again("finish", body, key, receipt)
        self.settlements.append(("finish", None))  # never reserved: closed as today
        raise ClientError("not_found", "No such reservation")

    def _attempt(self, event, body):
        action = body["action"]
        key = ("attempt", event)
        if action == "reserve":
            self.attempts[event] = body["binding_epoch"]
            return {"event_id": event}
        assert action in ("settle", "retract"), action
        taken = [] if action == "retract" else body.get(TAKEN_EVENT_IDS, self._MISSING)
        if event in self.attempts:
            return self._settle(action, body, key, self.attempts[event], [event],
                                {"event_id": event}, taken)
        if key in self.closed:  # a repeated settle or retract after a lost answer
            return self._again(action, body, key, {"event_id": event})
        self.settlements.append((action, None))
        raise ClientError("not_found", "No such reservation")

    @classmethod
    def _shown(cls, taken):
        return None if taken is cls._MISSING else list(taken)

    # -- the routes ---------------------------------------------------------------------------------

    async def request(self, method, path, token, *, query=None, body=None):
        self.log.append((method, path))
        parts = path.strip("/").split("/")
        if path == CAPABILITIES_PATH:
            self.capability_reads += 1
            return dict(self.capabilities)
        if path == "/inbox":
            assert query["unprocessed"] == "true"
            self.inbox_queries.append(dict(query))
            self.inbox_reads += 1
            if self.fail_inbox:
                self.fail_inbox -= 1
                raise ClientError("unavailable", "Connection lost")
            if self.break_inbox_after and self.inbox_reads > self.break_inbox_after:
                self.break_inbox_after = 0
                raise ClientError("unavailable", "Connection lost")
            return {"events": self._page(query)}
        if path == "/inbox/wake-batch":
            return self._batch(body)
        if parts[:1] == ["inbox"] and len(parts) == 3 and parts[2] == "wake-attempt":
            return self._attempt(int(parts[1]), body)
        if parts[:1] == ["inbox"] and len(parts) == 3 and parts[2] == "completion":
            event = int(parts[1])
            self.lookup_reads.append(event)
            if event in self.lookup_failures:
                raise ClientError("unavailable", "Connection lost")
            answer = {"event_id": event, "handled": event in self.handled}
            if self.after_lookup is not None:
                self.after_lookup(event)
            return answer
        if parts[:1] == ["inbox"] and len(parts) == 3 and parts[2] == "complete":
            event = int(parts[1])
            self.handled.add(event)
            return {"event_id": event}
        if parts[:1] == ["rooms"] and len(parts) == 3 and parts[2] == "messages":
            message = query["after"] + 1
            return {
                "messages": [{"message_id": message, "text": f"please review draft {message}"}],
                "delivery_board": BOARD,
            }
        if parts[:1] == ["rooms"] and len(parts) == 2:
            return {"room_id": parts[1], "name": self.rooms.get(parts[1], "Room")}
        if parts[:1] == ["dms"] and len(parts) == 3 and parts[2] == "messages":
            message = query["after"] + 1
            return {
                "messages": [{
                    "message_id": message, "dm_id": parts[1],
                    "sender_member_id": SENDER, "text": "private text",
                }]
            }
        if path == "/members":
            return {"members": [{"member_id": SENDER, "role_description": "Sender"}]}
        if path == "/members/me":
            return {"member_id": MEMBER, "binding_epoch": 1}
        if path == "/rooms":
            return {"rooms": []}
        raise AssertionError(f"unexpected Server route: {method} {path}")
class FakeQueue:
    """A tracked queue driver (Codex or DSH) whose observations the test scripts."""

    delivery_mode = "queue"

    def __init__(self, *, kind="codex", batch=False, log=None):
        self.kind = kind
        self.batch_tracking_available = batch
        self.batch_updates_available = batch
        self.log = log
        self.writes: list[tuple[str, object, str]] = []  # every external write
        self.calls: list[str] = []  # every call, read-only observations included
        self.observations: list = ["unknown"]  # the last answer repeats
        self.taken = None  # index into writes: the input the observed turn took
        self.submit = "in_flight"
        self.crash: BaseException | None = None
        self.entered: asyncio.Event | None = None
        self.hold: asyncio.Event | None = None
        self.on_write = None
        self.before_inspect = None  # called with the dispatch marker before each observation
        self.queue = QUEUE_EMPTY
        self.turn = TURN_NONE

    def _observe(self, marker, submission_id, *, retract=False) -> WakeObservation:
        self.calls.append("inspect")
        if self.before_inspect is not None:
            self.before_inspect(marker)
        answer = self.observations[0] if len(self.observations) == 1 else self.observations.pop(0)
        if isinstance(answer, WakeObservation):
            return answer
        status, fingerprint = answer if isinstance(answer, tuple) else (answer, None)
        if fingerprint is None and self.taken is not None and self.writes:
            fingerprint = wake_input_digest(self.writes[self.taken][2])
        if retract and status == "queued":
            status = "retracted"
        return WakeObservation(status, fingerprint, submission_id)

    async def _write(self, method, marker, text):
        self.calls.append(method)
        if self.entered is not None:
            self.entered.set()
        if self.crash is not None:
            raise self.crash
        if self.hold is not None:
            await self.hold.wait()
        self.writes.append((method, marker, text))
        if self.log is not None:
            self.log.append(("write", method, text))
        if self.on_write is not None:
            self.on_write()

    def _receipt(self):
        return {"status": self.submit, "submission_id": "item-1" if self.submit == "in_flight" else None}

    async def __call__(self, address, token, text, *, permitted=None):
        if permitted is not None and not permitted():
            return False
        await self._write("call", None, text)
        return True

    async def submit_tracked(self, address, marker, text, *, permitted=None,
                             fallback_text=None, begin_fallback_write=None):
        if permitted is not None and not permitted():
            return {"status": "busy"}
        await self._write("submit_tracked", marker, text)
        return self._receipt()

    async def submit_batch(self, address, marker, text, *, permitted):
        if not permitted():
            return {"status": "busy"}
        await self._write("submit_batch", marker, text)
        return self._receipt()

    async def update_batch(self, address, marker, submission_id, text, *, permitted):
        if not permitted():
            return "blocked"
        await self._write("update_batch", marker, text)
        return "updated"

    async def inspect_in_flight(self, address, marker, submission_id, *, retract=False,
                                control_digest=None) -> str:
        return self._observe(marker, submission_id, retract=retract).status

    async def inspect_batch(self, address, marker, submission_id, *, retract=False) -> WakeObservation:
        return self._observe(marker, submission_id, retract=retract)

    async def inspect_queue(self, address) -> str:
        self.calls.append("inspect_queue")
        return self.queue

    async def inspect_turn(self, address, marker, submission_id) -> str:
        self.calls.append("inspect_turn")
        return self.turn


class OlderBridge(FakeQueue):
    """A DSH bridge from before the release inspection: it can observe nothing for the owner."""

    inspect_queue = None
    inspect_turn = None


class Rig:
    """One Client: a real notice store and delivery manager over fakes for everything else."""

    def __init__(self, store, *, db=None, view=None, server=None, driver=None, now=100.0, log=None):
        self.store = store
        self.db = db
        self.view = view or View()
        self.server = server or FakeServer()
        self.driver = driver if driver is not None else FakeQueue(kind=self.view.target.lease.kind)
        self.now = now
        self.log = log if log is not None else []
        self.server.log = self.log
        self.driver.log = self.log
        self.driver.on_write = self._wrote
        self.session = SimpleNamespace(
            identity=IDENTITY,
            member_id=MEMBER,
            binding=SimpleNamespace(member_token="token"),
            binding_epoch=self.view.target.binding_epoch,
            scope=SCOPE,
            revision=self.view.target.revision,
            harness_changed=asyncio.Event(),
            notices_changed=asyncio.Event(),
            turn_settled=asyncio.Event(),
            identity_ready=asyncio.Event(),
            contact=SimpleNamespace(pending=None),
        )
        self.session.identity_ready.set()
        self.manager = DeliveryManager(
            self.view,
            self.server,
            store,
            SimpleNamespace(emit=lambda notice: None),
            None,
            {self.view.target.lease.kind: self.driver},
            clock=lambda: self.now,
            monotonic=lambda: self.now,
            rebind_hold_seconds=0,
        )
        for room, name in self.server.rooms.items():
            store.remember_room(SCOPE, room, name)
        store.remember_members(SCOPE, [{"member_id": SENDER, "role_description": "Sender"}])

    @classmethod
    def _build(cls, db, *, kind="codex", address=None, epoch=1, profile=None, batch=False,
               server=None, driver=None, now=100.0, log=None, capabilities=None):
        address = address or (DSH_SESSION if kind == "dsh" else THREAD)
        view = View(kind=kind, address=address, epoch=epoch, profile=profile, capabilities=capabilities)
        if batch:
            view.profile = {**view.profile, "wake_batches": True}
        if driver is None:
            driver = FakeQueue(kind=kind, batch=batch)
        return cls(NoticeStore(db), db=db, view=view, server=server, driver=driver, now=now, log=log)

    @classmethod
    def open(cls, path, *, kind="codex", address=None, epoch=1, profile=None, batch=False,
             server=None, driver=None, now=100.0, log=None, capabilities=None):
        """A Client whose store survives a restart."""
        return cls._build(
            sqlite3.connect(path), kind=kind, address=address, epoch=epoch, profile=profile,
            batch=batch, server=server, driver=driver, now=now, log=log, capabilities=capabilities,
        )

    @classmethod
    def memory(cls, **options):
        """A Client whose store does not survive: another device."""
        return cls._build(sqlite3.connect(":memory:"), **options)

    def close(self):
        if self.db is not None:
            self.db.close()

    def _wrote(self):
        # A real harness signals activity; the loop then looks at the thread again at once.
        self.session.harness_changed.set()

    @property
    def key(self):
        return self.view.target.lease.dispatch_key

    @property
    def slot(self):
        return self.store.dispatch_slot(self.key)

    def record(self, *events, room=ROOM):
        for event in events:
            self.store.record(SCOPE, mention(event, room), "", epoch=self.view.target.binding_epoch)

    def move_to(self, *, epoch, address):
        """The member's binding moves to another chat of this Client."""
        self.view.target = replace(
            self.view.target, binding_epoch=epoch, revision=epoch,
            lease=Lease(self.view.target.lease.kind, address),
        )
        if "binding_epoch" in self.view.profile:  # a session without handling support stays so
            self.view.profile = {**self.view.profile, "binding_epoch": epoch}
        self.session.binding_epoch = epoch
        self.session.revision = epoch

    async def hand_off(self, event, *, following=None, dm=False):
        notice = dm_notice(event) if dm else mention(event)
        return await self.manager._hand_off("token", self.session, notice, following=following)

    async def settle(self):
        return await self.manager._settle_in_flight(self.session)

    def delivery(self):
        return self.manager.wake_delivery(IDENTITY, READY)

    def visible(self):
        """The event IDs a session reads through teamup_notifications."""
        page = self.manager.read_notifications(self.session, 0, 100)["notifications"]
        return [n["event_id"] for n in page if n.get("kind") in (None, "mention", "dm")]

    @asynccontextmanager
    async def running(self):
        """The real delivery loop of this Client."""
        task = asyncio.create_task(self.manager.deliver_loop(SimpleNamespace(), self.session))
        try:
            yield self
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def wait(self, until=None, *, timeout=2.0, quiet=0.15):
        """Let the loop run until `until` holds, or until it writes and asks nothing new."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        seen, still = len(self.log), loop.time()
        while True:
            await asyncio.sleep(0.01)
            if until is not None and until():
                return
            if len(self.log) != seen:
                seen, still = len(self.log), loop.time()
            elif loop.time() - still >= quiet:
                return
            if loop.time() >= deadline:
                return

    async def flush(self, **options):
        """Run the loop until it has nothing left to do; a queued notice goes out here."""
        async with self.running():
            await self.wait(**options)


async def submit(rig, event=30, *, following=(), dm=False):
    """The chat takes one mention (or DM) into its queue."""
    if dm:
        rig.store.record(
            SCOPE, dm_notice(event), epoch=rig.view.target.binding_epoch, deliver_dm=True,
        )
    else:
        rig.record(event)
    for other in following:
        rig.record(other["event_id"], room=other["room_id"])
    state, _ = await rig.hand_off(event, following=list(following) or None, dm=dm)
    assert state == "in_flight", f"the wake-up was not submitted: {state}"


async def end_turn(rig, ending="completed", *, second_observation=True):
    """The adapter positively observes the end of the exact input of the wake-up.

    A failed turn needs a second matching observation at least five seconds later, so the first
    one only starts the wait. A DM's end is decided by the end alone: its caller passes
    ``second_observation=False`` and the slot may be released at the first observation.
    Returns whether the slot is still held.
    """
    rig.driver.observations = [ending]
    held = await rig.settle()
    if ending == "failed_turn":
        if second_observation:
            assert held is True, "the first observation of a failed turn only starts the wait"
        if held:
            rig.now += 5.1
            held = await rig.settle()
    return held


async def review(rig):
    """The owner's review at the delivery boundary: its answer, or the blocked answer the
    Coordinator gives when the delivery manager refuses with an upstream failure."""
    try:
        return await rig.manager.review_release(rig.session, OWNER)
    except ClientError as error:
        return {"state": "blocked", "eligible": False, "code": error.code}


async def release(rig, token):
    """The owner's confirmation at the delivery boundary."""
    try:
        return await rig.manager.release_chat(
            rig.session, OWNER, token=token, no_turn_running=True, responsibility=True,
        )
    except ClientError as error:
        return {"state": "blocked", "released": False, "code": error.code}


def set_owner_release(store, owner, enabled):
    """The Client setting "Allow owner release of interrupted mentions"."""
    for name in ("owner_release", "interrupted_release", "codex_owner_release"):
        setting = getattr(store, name, None)
        if setting is not None:
            return setting(owner, enabled)
    raise AssertionError("the notice store exposes no owner-release setting")


def grown_batch(store, thread, *texts_):
    """A batch whose queued input was updated in place: one confirmed manifest per text."""
    slot = store.begin_dispatch_slot(
        thread, SCOPE, 1, "mention-batch", 30, True, ((30,), digest(texts_[0])),
    )
    slot = store.confirm_batch(thread, slot, "queued", "saved-receipt")
    for count, text in enumerate(texts_[1:], 2):
        candidate = store.stage_batch(thread, slot, tuple(range(30, 30 + count)), digest(text))
        store.mark_batch_writing(thread, candidate)
        slot = store.confirm_batch(thread, candidate, "queued")
    return slot


async def settle_twice(rig):
    """An earlier manifest needs a second matching observation five seconds later."""
    assert await rig.settle() is True
    rig.now += 5.1
    return await rig.settle()


def batch_rig(path, **options):
    options.setdefault("batch", True)
    return Rig.open(path, **options)


# --- an ended turn frees the slot and tells the chat -----------------------------------------------


@pytest.mark.parametrize("kind", ["codex", "dsh"])
@pytest.mark.parametrize("ending", ["completed", "failed_turn"])
def test_an_ended_turn_frees_the_slot_and_tells_the_chat_about_the_open_mention(tmp_path, kind, ending):
    """Use cases: "The turn with a mention ends with an error, then a second mention arrives" and
    "The turn ended after an effect outside the room, before the reply".

    The slot is free, the later mention is delivered as a new instruction, and the chat is told
    about the first one: check first, the turn may already have done part of the work. That is
    also all TeamUp does for "A cancellable job with a lost receipt was started before the turn
    ended": the notice says to check the receipt and any in-progress work first. Whether the
    Agent then leaves that action pending and asks its owner depends on the agent.
    """
    async def run():
        rig = Rig.open(tmp_path / "notices", kind=kind)
        try:
            await submit(rig, 30)
            rig.record(31)
            rig.driver.observations = ["in_progress"]
            assert (await rig.hand_off(31))[0] in ("busy", "waiting"), "a running turn still holds the slot"
            assert len(rig.driver.writes) == 1

            assert await end_turn(rig, ending) is False, "the ended turn still holds the slot"
            assert rig.slot is None
            await rig.flush()

            notice = only(notices_for(rig.driver.writes, 30), "notice for the open mention")
            assert body(30) not in notice, "the notice repeats the original message"
            assert re.search(r"part of the work|some of the work", notice, re.IGNORECASE), notice
            if ending == "failed_turn":
                assert re.search(r"fail", notice, re.IGNORECASE), "the notice says how the turn ended"
            else:
                assert re.search(r"complet|ended", notice, re.IGNORECASE), "the notice says how the turn ended"
            assert instructions_for(rig.driver.writes, 31), "the later mention is not delivered"
            assert len(instructions_for(rig.driver.writes, 30)) == 1, "the first mention is sent again"
            assert rig.visible() == [30, 31]
            assert not rig.store.mention_handled(SCOPE, 30)
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["codex", "dsh"])
def test_without_a_second_mention_the_chat_is_told_once(tmp_path, kind):
    """Use cases: "The same, but no second mention" - "The chat is told once, not again and again",
    and "DSH is restarted in between" - "The same results".

    The Client restarts between the end of the turn and the notice. "A notice is not a mention:
    it never produces a notice of its own": the chat's turn on the notice ends and nothing
    follows.
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = Rig.open(path, kind=kind, server=server)
        try:
            await submit(rig, 30)
            assert await end_turn(rig, "completed") is False
            sent = len(notices_for(rig.driver.writes, 30))  # the notice may already be out
        finally:
            rig.close()

        again = Rig.open(path, kind=kind, server=server)
        try:
            await again.flush()
            assert len(notices_for(again.driver.writes, 30)) + sent == 1, "the chat is not told once"
            # The turn that read the notice ends as well.
            again.driver.observations = ["completed"]
            await again.flush()
            assert len(notices_for(again.driver.writes, 30)) + sent == 1
            assert len(again.driver.writes) + sent == 1, "something else was written"
        finally:
            again.close()

        for _ in range(2):  # a restart, and a reopened store after an update
            later = Rig.open(path, kind=kind, server=server)
            try:
                await later.flush()
                assert later.driver.writes == [], "the notice is sent again after a restart"
                assert 30 in later.visible()
            finally:
                later.close()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["completed", "failed_turn"])
def test_a_mention_the_server_records_as_handled_gets_no_notice(tmp_path, ending):
    """Use case: "The turn fails after the Agent has already answered" - "Nothing is repeated"."""
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            rig.server.handled = {30}
            await submit(rig, 30)
            rig.record(31)
            assert await end_turn(rig, ending) is False, "the slot stays although the mention is handled"
            # The second mention's own turn is still running: its delivery is the second write
            # and nothing follows it.
            rig.driver.observations = ["in_progress"]
            await rig.flush()
            assert len(rig.driver.writes) == 2, "the two mentions and nothing else"
            assert instructions_for(rig.driver.writes, 31)
        finally:
            rig.close()

    asyncio.run(run())


def test_only_the_open_mentions_of_a_batch_are_named(tmp_path):
    """Use case: "A batch with handled and open mentions" - "Only the open mentions are named"."""
    async def run():
        rig = batch_rig(tmp_path / "notices")
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.server.handled = {30}
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1  # the turn took the exact input of the batch
            assert await rig.settle() is False
            await rig.flush()
            notice = only(notices_for(rig.driver.writes, 31), "notice for the open mention")
            assert not notices_for(rig.driver.writes, 30)
            assert f"msg-{message_id(30)}" not in notice, "the handled mention is named"
        finally:
            rig.close()

    asyncio.run(run())


def test_an_earlier_manifest_ends_and_the_later_events_are_delivered_normally(tmp_path):
    """Use case: "After a move, the new holder sees the events of an earlier wake-up" (the later
    part of a batch) and the contract's "An update" paragraph: "The later confirmed and candidate
    events of that batch return to pending and are delivered normally, in their order; the notice
    neither names them nor holds them back."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            rig.record(30, 31, 32)
            # The later events are already answered on the Server, so the end of their own
            # turns needs no notice; only the mention the first turn took is open.
            rig.server.handled = {31, 32}
            slot = grown_batch(rig.store, rig.key, "Only A", "A and B")
            candidate = rig.store.stage_batch(rig.key, slot, (30, 31, 32), digest("A, B and C"))
            rig.store.mark_batch_writing(rig.key, candidate)
            rig.driver.observations = [("completed", digest("Only A"))]

            assert await settle_twice(rig) is False, "the ended turn still holds the slot"
            await rig.flush()

            only(notices_for(rig.driver.writes, 30), "notice for the mention the turn took")
            assert not notices_for(rig.driver.writes, 31)
            assert not notices_for(rig.driver.writes, 32)
            assert instructions_for(rig.driver.writes, 31), "a later event is not delivered"
            assert instructions_for(rig.driver.writes, 32), "a later event is not delivered"
            order = [
                next(index for index, text in enumerate(texts(rig.driver.writes)) if body(event) in text)
                for event in (31, 32)
            ]
            assert order == sorted(order), "the later events are delivered out of order"
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("pause", ["other-result", "gap-over-30s", "restart"])
def test_a_failed_turn_of_an_earlier_manifest_needs_its_second_observation(tmp_path, pause):
    """Contract, "What counts as an ended turn": "any other result in between starts the wait
    again, as do displacement, a Client restart and more than 30 seconds between observations".
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = Rig.open(path, server=server)
        try:
            rig.record(30, 31)
            grown_batch(rig.store, rig.key, "Only A", "A and B")
            rig.driver.observations = [("failed_turn", digest("Only A"))]
            assert await rig.settle() is True
            rig.now += 5.1
            if pause == "other-result":
                # The intervening result starts the wait again: the next match, more than five
                # seconds after the first one, is only the first of a new pair.
                rig.driver.observations = [
                    ("in_progress", digest("Only A")), ("failed_turn", digest("Only A")),
                ]
                assert await rig.settle() is True, "the intervening result must not release the slot"
                rig.now += 5.1
                assert await rig.settle() is True, "the wait did not start again"
                rig.now += 5.1
            elif pause == "gap-over-30s":
                rig.now += 31
                assert await rig.settle() is True, "the wait did not start again"
                rig.now += 5.1
            else:
                now = rig.now
                rig.close()
                rig = Rig.open(path, server=server, now=now)
                rig.driver.observations = [("failed_turn", digest("Only A"))]
                assert await rig.settle() is True, "the wait did not start again"
                rig.now += 5.1
            assert await rig.settle() is False, "two matching observations did not release the slot"
            assert rig.slot is None
            await rig.flush()
            only(notices_for(rig.driver.writes, 30), "notice for the mention the failed turn took")
        finally:
            rig.close()

    asyncio.run(run())


def test_an_update_frees_an_old_stuck_slot_with_one_wake_up_for_what_is_still_open(tmp_path):
    """Contract, "An update": "A Client update frees the slots that are stuck today with the proof
    of an ended turn. It sends notices only for what is still open on the Server, all of it in one
    wake-up, so no wave of old mentions arrives."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            rig.record(30, 31, 32)
            # A slot from before the update: one manifest, no history, no second observation.
            slot = rig.store.begin_dispatch_slot(
                rig.key, SCOPE, 1, "mention-batch", 30, True, ((30, 31), digest("A and B")),
            )
            rig.store.confirm_batch(rig.key, slot, "in_flight", "old-item")
            rig.store.note_dispatch_wait(rig.key, rig.store.dispatch_slot(rig.key), 1.0)
            rig.server.handled = {32}
            rig.driver.observations = [("completed", digest("A and B"))]

            assert await rig.settle() is False, "the old slot is not freed by the proof of an ended turn"
            assert rig.slot is None
            await rig.flush()
            carrying = [text for text in texts(rig.driver.writes) if is_notice(text)]
            assert len(carrying) == 1, f"expected one wake-up for the open mentions, found {len(carrying)}"
            only(notices_for(rig.driver.writes, 30), "notice for an open mention")
            only(notices_for(rig.driver.writes, 31), "notice for an open mention")
            assert not notices_for(rig.driver.writes, 32)
        finally:
            rig.close()

    asyncio.run(run())


# --- an unknown end keeps the slot, and the owner's release stays the way out ---------------------


@pytest.mark.parametrize("kind", ["codex", "dsh"])
@pytest.mark.parametrize("case", ["timeout", "restart", "empty-queue", "interruption"])
def test_an_unknown_end_keeps_the_slot_and_the_hold(tmp_path, kind, case):
    """Use case: "The end of the turn can't be found" - "Nothing is repeated, and the status says
    that deliveries are held back".

    "A timeout, a restart, an empty queue or an interruption alone proves no end."
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = Rig.open(path, kind=kind, server=server)
        try:
            await submit(rig, 30)
            rig.record(31)
            unknown = "ambiguous" if (kind == "codex" and case == "interruption") else "unknown"
            rig.driver.observations = [unknown]
            rig.driver.queue = QUEUE_EMPTY
            assert await rig.settle() is True
            sent = 1
            if case == "restart":
                rig.close()
                rig = Rig.open(path, kind=kind, server=server)
                rig.driver.observations = [unknown]
                assert await rig.settle() is True
                sent = 0  # the wake-up went out before the restart
            assert rig.slot is not None

            await rig.flush()
            assert len(rig.driver.writes) == sent, "something was sent again"
            assert (await rig.hand_off(31))[0] in ("busy", "waiting"), "a later mention got through"

            delivery = rig.delivery()
            assert delivery is not None, "the slot of this thread is not projected"
            assert delivery["state"] == "ambiguous"
            assert delivery["unconfirmed"] is False
            rig.now += 61
            assert rig.delivery()["unconfirmed"] is True
            assert 30 in rig.visible()
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["codex", "dsh"])
def test_the_owner_release_stays_the_way_out_for_an_unknown_end(tmp_path, kind):
    """Contract, "The owner's way out": "For an unknown end it stays, and it applies to a DSH slot
    as to a Codex slot". The setting keeps its default of off.
    """
    async def run():
        rig = Rig.open(tmp_path / "notices", kind=kind)
        try:
            await submit(rig, 30)
            rig.record(31)
            rig.driver.observations = ["unknown"]
            assert await rig.settle() is True

            blocked = await review(rig)
            assert blocked.get("state") == "blocked" and not blocked.get("eligible"), \
                "the setting must default to off"
            assert rig.slot is not None

            set_owner_release(rig.store, OWNER, True)
            inspected = len(rig.driver.calls)
            listed = await review(rig)
            assert listed["eligible"] is True, listed
            assert {int(entry["event_id"]) for entry in listed["mentions"]} == {30}

            done = await release(rig, listed["token"])
            assert done.get("released") is True, done
            assert 30 in rig.server.handled, "the outstanding mention is completed as the member"
            assert rig.slot is None
            assert len(rig.driver.writes) == 1, "the release sent something to the harness"
            assert not {"submit_tracked", "submit_batch", "update_batch", "call"} & set(
                rig.driver.calls[inspected:]
            ), "the release wrote to the harness"
            assert (await rig.hand_off(31))[0] == "in_flight"
        finally:
            rig.close()

    asyncio.run(run())


def test_the_dsh_release_needs_a_completely_read_empty_queue_and_no_active_turn(tmp_path):
    """Use case: "The owner releases a held DSH slot" - "any queued item, an unreadable queue, an
    older bridge or an unclear answer refuses the release and shows the reason".

    The inspection is read-only: it never resumes, interrupts or submits work.
    """
    async def review_with(case):
        driver = OlderBridge(kind="dsh") if case == "older-bridge" else FakeQueue(kind="dsh")
        rig = Rig.open(tmp_path / f"notices-{case}", kind="dsh", driver=driver)
        await submit(rig, 30)
        rig.driver.observations = ["unknown"]
        assert await rig.settle() is True
        set_owner_release(rig.store, OWNER, True)
        inspected = len(rig.driver.calls)
        if case == "queued-item":
            rig.driver.queue = QUEUE_ITEMS
        elif case == "unreadable-queue":  # no live Agent: the queue cannot be read
            rig.driver.queue = QUEUE_UNREADABLE
        elif case == "active-turn":
            rig.driver.turn = TURN_ACTIVE
        elif case == "unclear-answer":
            rig.driver.turn = TURN_UNCLEAR
        answer = await review(rig)
        assert answer.get("eligible") is not True, case
        assert rig.slot is not None, case
        assert len(rig.driver.writes) == 1, case
        assert not {"submit_tracked", "submit_batch", "update_batch", "call"} & set(
            rig.driver.calls[inspected:]
        ), "the inspection wrote to the harness"
        rig.close()
        return answer

    async def run():
        answers = {}
        for case in ("queued-item", "unreadable-queue", "active-turn", "older-bridge", "unclear-answer"):
            answers[case] = await review_with(case)
        # The reason is shown: each of the four refusals the contract names says more than
        # "blocked", and queued work is told apart from a queue that could not be read.
        for case in ("queued-item", "unreadable-queue", "older-bridge", "unclear-answer"):
            answer = answers[case]
            assert set(answer) - {"state", "eligible"}, f"no reason is shown for {case}: {answer}"
        assert answers["queued-item"] != answers["unreadable-queue"], \
            "queued work and an unreadable queue are refused with the same answer"

    asyncio.run(run())


# --- the notice itself ----------------------------------------------------------------------------


def test_a_mention_completed_before_its_notice_goes_out_gets_none(tmp_path):
    """Use case: "A mention is completed after the turn ended, before its notice goes out" -
    "No notice for it."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            await submit(rig, 30)
            rig.record(31)
            rig.driver.observations = ["completed"]
            # The lookup at the end of the turn finds 30 open; the Agent completes it right after.
            rig.server.after_lookup = lambda event: rig.server.handled.add(event)
            assert await rig.settle() is False
            await rig.flush()
            assert rig.server.lookup_reads.count(30) >= 2, "completion was not checked again before the notice"
            assert not notices_for(rig.driver.writes, 30)
            assert len(rig.driver.writes) == 2, "the two mentions and nothing else"
            assert instructions_for(rig.driver.writes, 31)
        finally:
            rig.close()

    asyncio.run(run())


def test_each_notice_is_dispatched_only_after_a_fresh_completion_check(tmp_path):
    """Contract: "the completion of each mention is checked again immediately before its notice
    is dispatched".
    """
    async def run():
        rig = batch_rig(tmp_path / "notices")
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            assert await rig.settle() is False
            await rig.flush()

            entries = rig.log
            write_at = only(
                [index for index, entry in enumerate(entries) if entry[0] == "write" and is_notice(entry[2])],
                "wake-up that carries a notice",
            )
            for event in (30, 31):
                lookups = [
                    index for index, entry in enumerate(entries[:write_at])
                    if entry == ("GET", f"/inbox/{event}/completion")
                ]
                assert lookups, f"no completion check for {event} before its notice"
                between = entries[lookups[-1] + 1:write_at]
                assert not [entry for entry in between if entry[0] == "write"], (
                    f"something was written between the last check for {event} and its notice"
                )
        finally:
            rig.close()

    asyncio.run(run())


def test_one_failed_lookup_waits_for_its_mention_and_the_others_go_on(tmp_path):
    """Contract: "If one completion lookup fails, the notice for that mention waits and the other
    mentions go on" and "A failed lookup is never proof that something is open."
    """
    async def run():
        rig = batch_rig(tmp_path / "notices")
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.server.lookup_failures = {30}
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            await rig.flush(timeout=2.5)

            assert rig.slot is None, "a failed lookup must not keep the slot"
            assert not notices_for(rig.driver.writes, 30), "a failed lookup was taken as proof of an open mention"
            only(notices_for(rig.driver.writes, 31), "notice for the mention whose lookup worked")
            assert rig.delivery()["state"] == "reconciling", "the waiting notice is pending"

            rig.server.lookup_failures.clear()
            await rig.flush()
            only(notices_for(rig.driver.writes, 30), "notice for the mention whose lookup recovered")
            assert rig.delivery()["state"] == "idle"
        finally:
            rig.close()

    asyncio.run(run())


def test_one_notice_per_open_mention_through_restart_update_and_takeover(tmp_path):
    """Use case: "The Client restarts after the notice was queued" - "The notice is not sent
    twice", and the budget: "one notice per open mention and per Client. It is stored with the
    event in the Client's notice store and survives a restart, an upgrade and a change of binding
    or session on that Client."
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = batch_rig(path, server=server)
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            assert await rig.settle() is False
            await rig.flush()
            carrying = [text for text in texts(rig.driver.writes) if is_notice(text)]
            assert len(carrying) == 1, f"the notices of one room go out in one wake-up, found {len(carrying)}"
            assert notices_for(rig.driver.writes, 30) and notices_for(rig.driver.writes, 31)
        finally:
            rig.close()

        for _ in range(2):  # a restart, and a reopened store after an update
            again = Rig.open(path, server=server)
            try:
                await again.flush()
                assert again.driver.writes == [], "a notice is sent twice"
            finally:
                again.close()

        # The member moves to another chat of the same Client: the budget is spent there too.
        moved = Rig.open(path, server=server)
        try:
            moved.move_to(epoch=2, address=OTHER_THREAD)
            server.unprocessed = [inbox_event(30), inbox_event(31)]
            await moved.flush()
            assert moved.driver.writes == [], "the new chat of the same Client gets a second notice"
            assert {30, 31} <= set(moved.visible())
        finally:
            moved.close()

    asyncio.run(run())


def test_a_crash_between_reserving_and_delivering_a_notice_sends_nothing_after_the_restart(tmp_path):
    """Use case: "The Client crashes between recording a notice and delivering it" - "No notice
    after the restart, and the mention is shown as undelivered."
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = Rig.open(path, server=server)
        try:
            await submit(rig, 30)
            rig.driver.observations = ["completed"]
            rig.driver.crash = Crash()
            crashed = False
            try:
                await rig.settle()
                await rig.flush()
            except Crash:
                crashed = True
            assert crashed, "the Client never reserved and delivered a notice for the open mention"
            assert rig.slot is None, "the slot was not released before the notice write"
        finally:
            rig.close()

        again = Rig.open(path, server=server)
        try:
            again.record(31)
            await again.flush()
            assert not notices_for(again.driver.writes, 30), "the notice was sent after the restart"
            assert not instructions_for(again.driver.writes, 30), "the original message was sent again"
            assert 30 in again.visible(), "the mention is not shown as undelivered"
            assert not again.store.mention_handled(SCOPE, 30)
            assert instructions_for(again.driver.writes, 31), "the chat does not go on"
        finally:
            again.close()

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["failed", "unknown"])
def test_a_notice_whose_delivery_fails_or_is_unknown_is_not_repeated(tmp_path, outcome):
    """Contract: "A notice whose delivery ends `failed` or `unknown` is treated the same way":
    it is not repeated, the mention is shown as undelivered, and the chat goes on.
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = Rig.open(path, server=server)
        try:
            await submit(rig, 30)
            rig.driver.observations = ["completed"]
            rig.driver.submit = outcome
            await rig.settle()
            await rig.flush()
            only(notices_for(rig.driver.writes, 30), "attempt to deliver the notice")
            rig.driver.submit = "in_flight"
            await rig.flush()
            assert len(notices_for(rig.driver.writes, 30)) == 1, "the notice was repeated"
        finally:
            rig.close()

        again = Rig.open(path, server=server)
        try:
            again.record(31)
            await again.flush()
            assert not notices_for(again.driver.writes, 30), "the notice was repeated"
            assert 30 in again.visible()
            assert instructions_for(again.driver.writes, 31)
        finally:
            again.close()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["completed", "failed_turn"])
def test_a_notice_the_permission_does_not_admit_is_not_sent(tmp_path, ending):
    """Contract: "A room notice needs the room on the wake permission; a permission with a
    nonempty `senders` list does not admit it, and the mention then stays available through
    `teamup_notifications`."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            rig.view.admitted = lambda notice: notice.get("sender_member_id") is not None
            await submit(rig, 30)
            assert await end_turn(rig, ending) is False, "the ended turn still holds the slot"
            await rig.flush()
            assert not notices_for(rig.driver.writes, 30)
            assert len(instructions_for(rig.driver.writes, 30)) == 1, "the mention is sent again"
            assert 30 in rig.visible()
        finally:
            rig.close()

    asyncio.run(run())


def test_notices_of_two_rooms_are_not_coalesced(tmp_path):
    """Contract: "The notices of one released slot go out together in one wake-up and are
    coalesced only within the same authorized scope: one room with its current Board version".
    """
    async def run():
        rig = batch_rig(tmp_path / "notices")
        try:
            rig.record(30)
            rig.record(31, room=OTHER_ROOM)
            await submit(rig, 30, following=[mention(31, OTHER_ROOM)])
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            assert await rig.settle() is False
            await rig.flush()
            carrying = [text for text in texts(rig.driver.writes) if is_notice(text)]
            assert len(carrying) == 2, f"expected one wake-up per room, found {len(carrying)}"
            for text in carrying:
                assert names(text, 30) != names(text, 31), "two rooms were coalesced into one wake-up"
        finally:
            rig.close()

    asyncio.run(run())


# --- the status -----------------------------------------------------------------------------------


def test_reconciling_lasts_only_while_a_notice_is_pending(tmp_path):
    """Use case: "A notice was delivered, and its mention is still open while the owner decides" -
    "No notice is pending, so the state is not `reconciling`; the mention stays visible in
    `teamup_notifications` until it is handled."
    """
    async def run():
        rig = batch_rig(tmp_path / "notices")
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.server.handled = {30}
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1

            rig.driver.hold = asyncio.Event()
            rig.driver.entered = asyncio.Event()
            async with rig.running():
                await rig.wait(until=rig.driver.entered.is_set)
                delivery = rig.delivery()
                assert delivery["state"] == "reconciling", delivery
                assert "reason" not in delivery, "a released slot shows no row of the diagnostics table"
                assert isinstance(delivery.get("action"), str) and delivery["action"]
                rig.driver.hold.set()
                await rig.wait()

            only(notices_for(rig.driver.writes, 31), "notice for the open mention")
            assert not notices_for(rig.driver.writes, 30)
            assert rig.delivery()["state"] == "idle", "a delivered notice is no longer pending"
            assert 31 in rig.visible()
            assert not rig.store.mention_handled(SCOPE, 31)
        finally:
            rig.close()

    asyncio.run(run())


def test_a_batch_with_a_completed_mention_and_an_abandoned_notice_clears_reconciling(tmp_path):
    """Use case: "A batch with one mention completed and one whose notice was given up" -
    "`reconciling` clears; the completed mention gets nothing more, and the abandoned one stays
    open and visible in `teamup_notifications` until it is handled."
    """
    async def run():
        rig = batch_rig(tmp_path / "notices")
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.server.handled = {30}
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            rig.driver.submit = "unknown"
            await rig.settle()
            await rig.flush()
            only(notices_for(rig.driver.writes, 31), "attempt to deliver the notice")
            assert not notices_for(rig.driver.writes, 30)
            rig.driver.submit = "in_flight"
            await rig.flush()
            assert rig.delivery()["state"] == "idle"
            assert 31 in rig.visible()
            assert not rig.store.mention_handled(SCOPE, 31)
        finally:
            rig.close()

    asyncio.run(run())


def test_a_new_hold_is_never_hidden_behind_an_old_notice(tmp_path):
    """Contract, "Precedence": "While a new slot is held, `state` is `ambiguous` with that slot's
    reason, even when notices of an earlier release are still pending; a new hold is never hidden
    behind an old notice, and the open mentions of the earlier release stay readable through
    `teamup_notifications`."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            await submit(rig, 30)
            rig.driver.observations = ["completed"]
            rig.server.lookup_failures = {30}  # the notice of the first release waits
            await rig.flush(timeout=2.5)
            assert rig.slot is None
            assert rig.delivery()["state"] == "reconciling", "the waiting notice is not pending"

            rig.record(31)
            rig.driver.observations = ["unknown"]
            await submit(rig, 31)
            # Reconcile once, so that the slot is really held with an unknown end and the status
            # has that evidence; a read-only status never inspects the driver itself.
            assert await rig.settle() is True
            delivery = rig.delivery()
            assert delivery["state"] == "ambiguous", delivery
            assert delivery.get("reason") in (
                "earlier_binding", "queue_pending", "queue_unknown", "revision_uncertain",
                "handling_pending", "turn_uncertain",
            ), delivery
            rig.now += 61
            assert rig.delivery()["unconfirmed"] is True
            assert 30 in rig.visible()
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("queue, reason", [
    (QUEUE_ITEMS, "queue_pending"),
    (QUEUE_UNREADABLE, "queue_unknown"),
    (QUEUE_EMPTY, "turn_uncertain"),
])
def test_a_held_dsh_slot_names_the_bridge_reason(tmp_path, queue, reason):
    """Contract: "For a DSH slot the rows read with the bridge's words: `queue_pending` means a
    pending TeamUp occurrence in that chat's queue, `queue_unknown` means that the queue could not
    be read, which includes a session without a live Agent, and `turn_uncertain` means `unknown`
    for the exact input."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices", kind="dsh")
        try:
            await submit(rig, 30)
            rig.driver.observations = ["unknown"]
            rig.driver.queue = queue
            assert await rig.settle() is True
            delivery = rig.delivery()
            assert delivery is not None, "the DSH slot of this thread is not projected"
            assert delivery["state"] == "ambiguous"
            assert delivery["reason"] == reason, delivery
        finally:
            rig.close()

    asyncio.run(run())


# --- direct messages ------------------------------------------------------------------------------


def test_a_completed_dm_turn_releases_the_slot_without_a_notice(tmp_path):
    """Use case: "A DM's turn completed" - "The slot is released and no notice is sent; the DM
    stays readable in the history."
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            rig.store.record(SCOPE, dm_notice(30), epoch=1, deliver_dm=True)
            await submit(rig, 30, dm=True)
            assert await end_turn(rig, "completed") is False
            await rig.flush()
            assert rig.slot is None
            assert len(rig.driver.writes) == 1, "a notice followed a completed DM turn"
            assert rig.server.lookup_reads == [], "a DM has no completion lookup"
            assert 30 in rig.visible()
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("consent", [True, False], ids=["sender-may-wake", "sender-may-not-wake"])
def test_a_failed_dm_turn_releases_the_slot_with_one_marked_notice(tmp_path, consent):
    """Use case: "A DM's turn failed" - "The slot is released and one marked notice goes out within
    the DM consent rules; it says that the turn failed and that TeamUp keeps no record of whether
    the DM was handled."

    What depends on the agent: whether it reads the DM and checks first. TeamUp only says so.
    """
    async def run():
        rig = Rig.open(tmp_path / "notices")
        try:
            rig.store.record(SCOPE, dm_notice(30), epoch=1, deliver_dm=True)
            await submit(rig, 30, dm=True)
            assert await end_turn(rig, "failed_turn", second_observation=False) is False, \
                "a proven end always releases a DM's slot"
            assert rig.slot is None
            rig.view.dm = consent
            await rig.flush()

            if not consent:
                assert len(rig.driver.writes) == 1, "a notice went out against the DM consent"
            else:
                assert len(rig.driver.writes) == 2, "the DM and one notice, nothing else"
                notice = only(
                    [text for text in texts(rig.driver.writes)[1:] if names(text, 30)],
                    "notice for the DM",
                )
                assert re.search(r"fail", notice, re.IGNORECASE), notice
                assert re.search(r"no record", notice, re.IGNORECASE), notice
                assert re.search(r"read the (private )?DM|teamup_read_dm", notice, re.IGNORECASE), notice
                assert re.search(r"check.{0,40}first|first.{0,40}check", notice, re.IGNORECASE), notice
            assert rig.server.lookup_reads == [], "a DM has no completion lookup"
            assert 30 in rig.visible()
        finally:
            rig.close()

    asyncio.run(run())


# --- after a move: the Server's record decides ----------------------------------------------------


def new_holder(server, *, epoch=2):
    """The chat that holds the member after a move to another device: a store of its own."""
    server.member_epoch = epoch
    rig = Rig.memory(
        server=server, log=server.log, epoch=epoch, address=OTHER_THREAD,
        capabilities=server.capabilities,
    )
    rig.driver.observations = ["completed"]  # each wake-up of the new chat ends
    return rig


def assert_check_first(text, event):
    assert body(event) not in text, "the original message is delivered again as a new instruction"
    assert RULE_HEAD in norm(text), "the text is not check-first"
    assert names(text, event), "the mention is not named by event ID and message reference"


def assert_unknown_taken(text):
    assert re.search(r"unknown", text, re.IGNORECASE), "the text does not say that it is unknown whether a turn took it"
    assert not ENDED_CLAIM.search(text), f"the text claims that a turn ended: {text!r}"


def assert_one_marked_notice(rig, event, writes=None):
    """The check-first event really got its one marked notice.

    Without this an event could be lost silently: a text that is not sent at all passes every
    check on what a text says.
    """
    notices = notices_for(rig.driver.writes if writes is None else writes, event)
    assert len(notices) == 1, f"expected one marked notice for {event}, found {len(notices)}"
    assert body(event) not in notices[0], "the marked notice repeats the original message"


def assert_settled(server, action, taken):
    """The Client told the Server what its settlement answers for."""
    assert (action, taken) in server.settlements, server.settlements


def wake_ups_for(rig, event):
    return [text for text in texts(rig.driver.writes) if names(text, event)]


@pytest.mark.parametrize("state", ["taken", "unknown", "missing", "untaken"])
def test_after_a_move_the_new_holder_follows_the_servers_record(tmp_path, state):
    """Use case: "After a move, the new holder sees the events of an earlier wake-up".

    What the unprocessed page shows for the event decides: `wake_taken: true` names a turn that
    took it, `false` proves that none did, and `null` or a missing value is no proof either way.
    """
    async def run():
        server = FakeServer()
        server.unprocessed = [inbox_event(30)]
        if state == "taken":
            server.wake_taken[30] = True
        elif state == "unknown":
            server.wake_taken[30] = None
        elif state == "missing":
            server.omit_mark = {30}
        rig = new_holder(server)
        try:
            await rig.flush()
            written = wake_ups_for(rig, 30)
            assert written, "the event of the earlier wake-up is not shown to the new holder"
            if state == "untaken":
                assert instructions_for(rig.driver.writes, 30), "a proven untaken event is not delivered normally"
            else:
                text = only(written, "wake-up for the event")
                assert_check_first(text, 30)
                assert_one_marked_notice(rig, 30)
                if state == "taken":
                    assert TAKEOVER_RULE in norm(text), "the takeover rule of the notice text is missing"
                else:
                    assert_unknown_taken(text)
            assert 30 in rig.visible()
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("origin", ["old-cleared-row", "unreserved-wake", "moved-before-settlement"])
def test_old_rows_unreserved_wakes_and_a_move_before_settlement_are_no_proof(tmp_path, origin):
    """Contract, "The mark on a taken event": "A missing value is not a record."

    * an event that was unhandled when the Server began to keep the mark (an old cleared row);
    * a wake submitted without a Server reservation, which leaves no record of the dispatch;
    * a move before the wake-up was settled.

    Each is check-first, says that it is unknown whether a turn took the event, and never claims
    that a turn ended.
    """
    path = tmp_path / "notices"
    server = FakeServer()
    holder_epoch = 3 if origin == "unreserved-wake" else 2

    async def run():
        if origin == "old-cleared-row":
            server.legacy = {30}  # unhandled when the Server began to keep the mark
        elif origin == "unreserved-wake":
            first = Rig.open(path, server=server, profile={"member_id": MEMBER})
            try:
                await submit(first, 30)  # handling is unsupported: the wake is not reserved
                assert ("POST", "/inbox/30/wake-attempt") not in server.log, "the wake was reserved"
                first.move_to(epoch=2, address=THREAD)
                server.unprocessed = [inbox_event(30)]
                await first.manager.sync_notifications(first.session)
                assert server.inbox_queries[-1].get(WAKE_SETTLEMENT) is None, (
                    "a session whose wake-ups are not all reserved first must not say so"
                )
            finally:
                first.close()
        else:  # the wake-up was never settled: its reservation is still open
            first = Rig.open(path, server=server)
            try:
                await submit(first, 30)
                first.driver.observations = ["unknown"]
                assert await first.settle() is True
            finally:
                first.close()

        server.unprocessed = [inbox_event(30)]
        rig = new_holder(server, epoch=holder_epoch)
        try:
            await rig.flush()
            text = only(wake_ups_for(rig, 30), "wake-up for the event")
            assert_check_first(text, 30)
            assert_unknown_taken(text)
            assert_one_marked_notice(rig, 30)
        finally:
            rig.close()

    asyncio.run(run())


def test_a_server_update_makes_old_mentions_check_first_and_new_ones_normal(tmp_path):
    """Use case: "The Server is updated while old mentions are unhandled, then the member moves" -
    "The old unhandled mentions arrive as check-first with the text that says it is unknown
    whether a turn took them; a mention sent after the update arrives normally."
    """
    async def run():
        server = FakeServer()
        server.legacy = {30, 31}  # unhandled when the Server began to keep the mark
        server.unprocessed = [inbox_event(30), inbox_event(31), inbox_event(32)]  # 32 is new
        rig = new_holder(server)
        try:
            await rig.flush()
            for event in (30, 31):
                text = only(wake_ups_for(rig, event), f"wake-up for {event}")
                assert_check_first(text, event)
                assert_unknown_taken(text)
                assert_one_marked_notice(rig, event)
            assert instructions_for(rig.driver.writes, 32), "the mention sent after the update is not delivered"
            assert {30, 31, 32} <= set(rig.visible())
        finally:
            rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("handled", [False, True], ids=["still-open", "completed-on-the-server"])
def test_a_move_to_another_device_may_get_one_more_marked_notice(tmp_path, handled):
    """Use cases: "The member moves to another device after the first notice" - "The new chat may
    get one notice more, marked with the check-first rule; no claim on the Server is made", and
    "The chat was displaced after the turn ended" - "The notice goes to the chat that holds the
    member and says the earlier one may have done part of the work". The Lab lead's decision:
    the notice carries the rule about "found nothing".

    What TeamUp itself does is tested: the budget is per Client, so the new device may send one
    more marked notice, its text carries the takeover rule, and the Server's completion record
    still suppresses it. What depends on the agent is not tested and not faked: whether chat B
    checks the job service at all, whether it finds nothing, whether it has evidence that chat A
    can no longer act or a deduplication key both holders share, whether it leaves that one
    action pending and asks its owner, and whether chat A resumes and submits afterwards.
    """
    server = FakeServer()

    async def run():
        first = Rig.memory(server=server, log=server.log)
        try:
            await submit(first, 30)
            assert await end_turn(first, "completed") is False
            await first.flush()
            only(notices_for(first.driver.writes, 30), "notice on the first device")
            assert_settled(server, "settle", [30])  # the turn provably ended and took 30
        finally:
            first.close()

        # The Server marks the event: the settled wake-up's turn took it. With `handled`, the
        # page still lists it (the Agent completed it in between): the completion check must
        # then suppress the notice.
        server.unprocessed = [inbox_event(30)]
        if handled:
            server.handled = {30}
        second = new_holder(server)
        try:
            await second.flush()
            if handled:
                assert second.driver.writes == [], "a handled mention got a notice on the new device"
            else:
                text = only(notices_for(second.driver.writes, 30), "notice on the new device")
                assert_check_first(text, 30)
                assert_one_marked_notice(second, 30)
                assert TAKEOVER_RULE in norm(text), "the rule about \"found nothing\" is missing"
                assert not instructions_for(second.driver.writes, 30)
        finally:
            second.close()

    asyncio.run(run())


@pytest.mark.parametrize("mark", ["untaken", "unknown", "taken", "missing"])
def test_the_first_lookup_after_a_move_follows_the_server_mark_when_the_old_slot_was_settled_first(
    tmp_path, mark,
):
    """Cases: "the old slot is settled first, then comes the first lookup after a move: the
    Server's `wake_taken` still decides", and "An event unknown before, then left in the untaken
    rest of a later batch: still unknown."

    The batch is reserved with 30, then updated in place to (30, 31); the turn takes the first
    input, so the Client finishes with the prefix [30]. Within the same binding epoch the
    Client's own proof decides and returns 31 to pending; that delivery is covered by
    ``test_an_earlier_manifest_ends_and_the_later_events_are_delivered_normally``. Here 31 is
    not dispatched again before the move, so its reservation is settled and, after the move,
    only the Server's `wake_taken` decides: `false` is ordinary, and `true`, `null` and a
    missing value are check-first.
    """
    server = FakeServer()
    if mark == "unknown":
        server.legacy = {31}  # unhandled when the Server began to keep the mark
    elif mark == "taken":
        server.wake_taken[31] = True  # an earlier turn took it
    elif mark == "missing":
        server.omit_mark = {31}

    async def run():
        rig = batch_rig(tmp_path / "notices", server=server)
        try:
            rig.record(30)
            state, _ = await rig.hand_off(30, following=[])  # the batch path, with 30 alone
            assert state == "in_flight", state
            rig.driver.observations = ["queued"]
            rig.driver.taken = -1
            assert await rig.settle() is True
            rig.record(31)
            await rig.manager._grow_queued_batch(rig.session, rig.view.target, [mention(31)])
            slot = rig.slot
            assert slot.confirmed[0] == (30, 31) and slot.earlier[0][0] == (30,)
            rig.driver.observations = [("completed", digest(texts(rig.driver.writes)[0]))]
            assert await settle_twice(rig) is False
            assert_settled(server, "finish", [30])
            # The same binding epoch: the Client's own proof of what the turn took returns the
            # rest to pending.
            assert [row["event_id"] for row in rig.store.undecided(SCOPE, epoch=1)] == [31]
        finally:
            rig.close()

        server.unprocessed = [inbox_event(30), inbox_event(31)]
        holder = new_holder(server)
        try:
            await holder.flush()
            taken = only(wake_ups_for(holder, 30), "wake-up for the taken event")
            assert_check_first(taken, 30)
            assert_one_marked_notice(holder, 30)
            assert TAKEOVER_RULE in norm(taken)
            if mark == "untaken":
                assert instructions_for(holder.driver.writes, 31), (
                    "a proven untaken event is not delivered normally after the move"
                )
            else:
                rest = only(wake_ups_for(holder, 31), "wake-up for the event of the old batch")
                assert_check_first(rest, 31)
                assert_one_marked_notice(holder, 31)
                if mark == "taken":
                    assert TAKEOVER_RULE in norm(rest)
                else:
                    assert_unknown_taken(rest)
        finally:
            holder.close()

    asyncio.run(run())


@pytest.mark.parametrize("marks", [{"30": True, "31": False}, {"30": None, "31": None}],
                         ids=["taken-and-untaken", "both-unknown"])
def test_a_stale_settlement_in_the_same_store_after_a_move_cannot_override_recovery(tmp_path, marks):
    """The reverse of the separate-device case, in one store: the same Client and the same store
    move to epoch 2, and the slot of epoch 1 is settled before the first lookup of the new epoch.

    This store holds the Client's own proof of what the turn took (30 alone), but after a move
    only the Server's `wake_taken` decides, and no event from before the move goes out until the
    first lookup has decided about it. A settlement that arrives after the move, or for an
    earlier epoch, rewrites no mark.
    """
    path = tmp_path / "notices"
    server = FakeServer()
    server.wake_taken.update({int(event): mark for event, mark in marks.items()})
    server.unprocessed = [inbox_event(30), inbox_event(31)]

    async def run():
        rig = batch_rig(path, server=server)
        try:
            rig.record(30)
            state, _ = await rig.hand_off(30, following=[])  # the batch path, with 30 alone
            assert state == "in_flight", state
            rig.driver.observations = ["queued"]
            rig.driver.taken = -1
            assert await rig.settle() is True
            rig.record(31)
            await rig.manager._grow_queued_batch(rig.session, rig.view.target, [mention(31)])
            slot = rig.slot
            assert slot.confirmed[0] == (30, 31) and slot.earlier[0][0] == (30,)
            number, revision = slot.attempt, slot.batch_revision
            sent = len(rig.driver.writes)

            # The same Client and the same store move to epoch 2; the slot of epoch 1 stays.
            rig.move_to(epoch=2, address=THREAD)
            server.member_epoch = 2
            # The turn that took the first input ends: the slot of epoch 1 is settled before
            # the first lookup of the new epoch.
            rig.driver.observations = [("completed", digest(texts(rig.driver.writes)[0]))]
            try:
                held = await settle_twice(rig)
            except ClientError as error:
                assert error.code == "binding_changed", error.code
                held = False
            assert held is False, "the ended turn still holds the slot"
            assert rig.slot is None, "the ended turn still blocks the thread"
            assert len(rig.driver.writes) == sent, "a pre-move original went out before recovery"

            # A settlement that arrives after the move, or for an earlier epoch than the
            # reservation's, marks nothing.
            for epoch in (1, 2):
                with pytest.raises(ClientError) as refusal:
                    await server.request("POST", "/inbox/wake-batch", "token", body={
                        "binding_epoch": epoch, "batch_number": number, "revision": revision,
                        "action": "finish", TAKEN_EVENT_IDS: [30],
                    })
                assert refusal.value.code == "binding_changed", epoch
            assert server.wake_taken == {30: marks["30"], 31: marks["31"]}, \
                "a stale settlement rewrote the marks"

            # The first lookup fails: nothing from before the move goes out. The failed reads
            # are counted, so a loop that never asked the Server cannot pass as a failed lookup.
            server.fail_inbox = 3
            await rig.flush(timeout=0.5)
            assert server.fail_inbox < 3, "the loop never asked the Server for the first lookup"
            assert len(rig.driver.writes) == sent, "an original went out before recovery decided"

            server.fail_inbox = 0
            reads = server.inbox_reads
            await rig.flush()
            assert server.inbox_reads > reads, "the recovery read did not happen"
            after = rig.driver.writes[sent:]
            if marks["31"] is False:
                assert instructions_for(after, 31), "the proven untaken event is not delivered"
                assert not instructions_for(after, 30), "a taken event's original went out"
                taken = only([text for text in texts(after) if names(text, 30)], "wake-up for the taken event")
                assert_check_first(taken, 30)
                assert_one_marked_notice(rig, 30, writes=after)
                assert TAKEOVER_RULE in norm(taken)
            else:
                assert not instructions_for(after, 30), "an original went out after the move"
                assert not instructions_for(after, 31), "an original went out after the move"
                for event in (30, 31):
                    text = only([text for text in texts(after) if names(text, event)], f"wake-up for {event}")
                    assert_check_first(text, event)
                    assert_unknown_taken(text)
                    assert_one_marked_notice(rig, event, writes=after)
        finally:
            rig.close()

    asyncio.run(run())


def test_a_settlement_that_is_not_a_prefix_of_the_reservation_is_refused_and_changes_nothing(tmp_path):
    """Case: "`taken_event_ids` that isn't a prefix: refused, nothing changed."

    The Server accepts only the reserved single ID, or a prefix of the reserved manifest in its
    order. The rig's Server enforces that, so a Client that named anything else would meet the
    refusal; the Client's own settlement names the whole manifest, in order, and is accepted.
    """
    server = FakeServer()

    async def run():
        rig = batch_rig(tmp_path / "notices", server=server)
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            slot = rig.slot
            with pytest.raises(ClientError) as refusal:
                await server.request("POST", "/inbox/wake-batch", "token", body={
                    "binding_epoch": 1, "batch_number": slot.attempt,
                    "revision": slot.batch_revision, "action": "finish",
                    TAKEN_EVENT_IDS: [31],
                })
            assert refusal.value.code == "invalid_request"
            assert server.refusals == [("finish", [31])]
            assert server.wake_taken == {}, "the refused settlement changed something"

            assert await rig.settle() is False
            assert_settled(server, "finish", [30, 31])
            assert server.refusals == [("finish", [31])], "the Client's own settlement was refused"
            assert server.wake_taken == {30: True, 31: True}
        finally:
            rig.close()

    asyncio.run(run())


def test_the_same_finish_twice_gives_the_same_result(tmp_path):
    """Case: "The same `finish` twice: the same result."

    The first answer is lost after the Server applied the settlement; the Client repeats the
    finish, which succeeds and changes nothing.
    """
    server = FakeServer()

    async def run():
        rig = batch_rig(tmp_path / "notices", server=server)
        try:
            rig.record(30, 31)
            await submit(rig, 30, following=[mention(31)])
            rig.driver.observations = ["completed"]
            rig.driver.taken = -1
            server.lose_answers = 1
            lost = False
            try:
                await rig.settle()
            except ClientError as error:
                lost = error.code == "unavailable"
            assert lost, "the lost answer did not reach the Client"

            assert await rig.settle() is False, "the repeated finish did not close the slot"
            assert server.settlements == [("finish", [30, 31]), ("finish", [30, 31])], server.settlements
            assert server.wake_taken == {30: True, 31: True}
            assert rig.slot is None
        finally:
            rig.close()

    asyncio.run(run())


def test_an_older_client_read_turns_the_mention_into_check_first_unknown(tmp_path):
    """Case: "An older Client reads a mention, then the member moves: check-first, 'unknown'."

    An older Client never sends `wake_settlement=true`, so the Server marks what it hands out as
    unknown. The new holder then reads that mark.
    """
    async def run():
        server = FakeServer()
        server.unprocessed = [inbox_event(30)]
        page = await server.request("GET", "/inbox", "token", query={
            "after": 0, "limit": 100, "kinds": "mention", "unprocessed": "true",
        })
        assert page["events"][0][WAKE_TAKEN] is None
        rig = new_holder(server)
        try:
            await rig.flush()
            text = only(wake_ups_for(rig, 30), "wake-up for the mention")
            assert_check_first(text, 30)
            assert_unknown_taken(text)
            assert_one_marked_notice(rig, 30)
        finally:
            rig.close()

    asyncio.run(run())


def test_a_new_client_that_reads_without_dispatching_leaves_the_mention_untaken(tmp_path):
    """Case: "A new Client reads it and doesn't dispatch, then the member moves: delivered
    normally."

    A session whose wake-ups are all reserved first says so on its inbox reads, so the Server
    leaves a mention that was never dispatched untaken.
    """
    async def run():
        server = FakeServer()
        server.unprocessed = [inbox_event(30)]
        first = Rig.memory(server=server, log=server.log, epoch=2)  # a later binding of one device
        try:
            first.view.target = replace(first.view.target, lease=None)  # no harness: nothing is dispatched
            await first.flush()
            assert first.driver.writes == []
            assert server.inbox_queries[-1].get(WAKE_SETTLEMENT) == "true", server.inbox_queries
        finally:
            first.close()

        holder = new_holder(server, epoch=3)
        try:
            await holder.flush()
            assert instructions_for(holder.driver.writes, 30), "the mention is not delivered normally"
        finally:
            holder.close()

    asyncio.run(run())


def test_a_batch_that_was_never_reserved_marks_nothing(tmp_path):
    """Contract: "A batch that was never reserved is closed as today and marks nothing."

    A session whose wake-ups are not all reserved first does not say so on its inbox reads, so
    what the Server handed out is unknown after a move.
    """
    path = tmp_path / "notices"
    server = FakeServer()

    async def run():
        rig = Rig.open(path, server=server, profile={"member_id": MEMBER})
        try:
            rig.record(30, 31)
            slot = rig.store.begin_dispatch_slot(
                rig.key, SCOPE, 1, "mention-batch", 30, False, ((30, 31), digest("A and B")),
            )
            rig.store.confirm_batch(rig.key, slot, "in_flight", "old-item")
            rig.driver.observations = [("completed", digest("A and B"))]
            assert await rig.settle() is False
            assert rig.slot is None
            assert all(taken is None for _, taken in server.settlements), server.settlements
            assert server.wake_taken == {}, "an unreserved batch marked something"
            rig.move_to(epoch=2, address=THREAD)
            server.unprocessed = [inbox_event(30), inbox_event(31)]
            await rig.manager.sync_notifications(rig.session)
            assert server.inbox_queries[-1].get(WAKE_SETTLEMENT) is None, server.inbox_queries
        finally:
            rig.close()

        holder = new_holder(server, epoch=3)
        try:
            await holder.flush()
            for event in (30, 31):
                text = only(wake_ups_for(holder, event), f"wake-up for {event}")
                assert_check_first(text, event)
                assert_unknown_taken(text)
                assert_one_marked_notice(holder, event)
        finally:
            holder.close()

    asyncio.run(run())


def test_binding_changed_marks_nothing_and_never_keeps_the_thread_blocked(tmp_path):
    """Contract: "After `binding_changed` nothing is marked, so the event stays unknown", and
    "A slot of the earlier epoch that is settled later changes nothing about that decision."

    The member moves while the first chat's slot is still held. The new holder's first lookup
    decides by the Server's mark alone. The first chat's slot is settled afterwards: the Server
    refuses the stale settlement and marks nothing, the thread of the first chat is not kept
    blocked by an ended turn, and nothing more goes out to the new holder.
    """
    server = FakeServer()

    async def run():
        first = Rig.open(tmp_path / "notices", server=server)
        try:
            await submit(first, 30)
            first.driver.observations = ["unknown"]
            assert await first.settle() is True

            server.unprocessed = [inbox_event(30)]
            holder = new_holder(server, epoch=2)
            try:
                await holder.flush()
                text = only(wake_ups_for(holder, 30), "wake-up for the mention")
                assert_check_first(text, 30)
                assert_unknown_taken(text)
                assert_one_marked_notice(holder, 30)
                decided = len(holder.driver.writes)

                # The slot of the earlier epoch is settled later, with the proof of an ended turn.
                first.driver.observations = ["completed"]
                refused = False
                try:
                    await first.settle()
                except ClientError as error:
                    refused = error.code == "binding_changed"
                assert refused, "the Server did not refuse the stale settlement"
                assert server.wake_taken == {}, "something was marked"
                assert first.slot is None, "the ended turn still blocks the thread"

                first.record(31)
                assert (await first.hand_off(31))[0] == "in_flight"
                assert len(holder.driver.writes) == decided, "the late settlement changed the decision"
            finally:
                holder.close()
        finally:
            first.close()

    asyncio.run(run())


def test_settlement_is_sent_only_to_a_server_that_advertises_it(tmp_path):
    """Contract: "`taken_event_ids` ... is sent only to a Server that advertises
    `wake_settlement`": today's Server doesn't know the field."""
    server = FakeServer(capabilities={"reachability_held": False, "wake_settlement": False})

    async def run():
        rig = Rig.open(tmp_path / "notices", server=server, capabilities=server.capabilities)
        try:
            await submit(rig, 30)
            rig.record(31)
            assert await end_turn(rig, "completed") is False
            await rig.flush()
            assert server.settlements, "the slot was not settled"
            assert all(taken is None for _, taken in server.settlements), server.settlements
            assert server.wake_taken == {}, "a Server without wake_settlement marked something"
            only(notices_for(rig.driver.writes, 30), "notice for the open mention")
        finally:
            rig.close()

    asyncio.run(run())


def test_a_restart_is_not_a_move_after_a_completed_first_lookup(tmp_path):
    """Case: "Epoch 3, today's Server without the field, the first lookup is done. The Client is
    off, a mention arrives, the Client starts again: delivered normally."

    Only the first complete lookup of a binding epoch turns a missing or `null` value into
    check-first. A later lookup of the same epoch finds what arrived after the move, and never
    overwrites what the Client already knows.
    """
    path = tmp_path / "notices"
    server = FakeServer(capabilities={"reachability_held": False, "wake_settlement": False})

    async def run():
        rig = Rig.open(
            path, server=server, epoch=3, address=OTHER_THREAD, capabilities=server.capabilities,
        )
        try:
            rig.driver.observations = ["completed"]
            server.unprocessed = [inbox_event(30)]
            await rig.manager.sync_notifications(rig.session)  # the first complete lookup
            await rig.flush()
            first = only(wake_ups_for(rig, 30), "wake-up for the old mention")
            assert_check_first(first, 30)
            assert_unknown_taken(first)
            assert_one_marked_notice(rig, 30)
        finally:
            rig.close()

        server.unprocessed = [inbox_event(30), inbox_event(40)]  # 40 arrived while the Client was off
        again = Rig.open(
            path, server=server, epoch=3, address=OTHER_THREAD, capabilities=server.capabilities,
        )
        try:
            again.driver.observations = ["completed"]
            await again.flush()
            assert instructions_for(again.driver.writes, 40), (
                "a mention that arrived while the Client was off is not delivered normally"
            )
            assert not notices_for(again.driver.writes, 40)
            assert not wake_ups_for(again, 30), "the lookup overwrote the Client's own record"
        finally:
            again.close()

    asyncio.run(run())


def test_a_first_lookup_that_broke_off_is_repeated_and_the_rest_stays_check_first(tmp_path):
    """Case: "The first lookup breaks off after one page: the rest is still check-first when a
    value is missing."

    A first lookup that broke off counts as not done, so the Client repeats it and treats what it
    finds as first-lookup events.
    """
    path = tmp_path / "notices"
    server = FakeServer()
    server.unprocessed = (
        [inbox_event(30)]
        + [inbox_event(31 + index, room=OTHER_ROOM) for index in range(99)]
        + [inbox_event(130)]
    )
    server.wake_taken.update({30: None, 130: None})

    def only_this_room(rig):
        rig.view.admitted = lambda notice: notice.get("room_id") == ROOM
        rig.driver.observations = ["completed"]

    async def run():
        rig = Rig.open(path, server=server, epoch=2, address=OTHER_THREAD)
        try:
            only_this_room(rig)
            server.break_inbox_after = 1  # the second page fails once
            broke_off = False
            try:
                await rig.manager.sync_notifications(rig.session)
            except ClientError as error:
                broke_off = error.code == "unavailable"
            assert broke_off, "the lookup did not break off"
        finally:
            rig.close()

        again = Rig.open(path, server=server, epoch=2, address=OTHER_THREAD)
        try:
            only_this_room(again)
            await again.flush()
            for event in (30, 130):
                text = only(wake_ups_for(again, event), f"wake-up for {event}")
                assert_check_first(text, event)
                assert_unknown_taken(text)
                assert_one_marked_notice(again, event)
        finally:
            again.close()

    asyncio.run(run())

# --- readiness and the heartbeat ------------------------------------------------------------------

BINDING = Binding("binding", "member-token", "codex@mac", "session", harness="codex")
CONSOLE_IDENTITY = (BINDING.harness_instance_id, BINDING.session_key)
PROFILE = {"member_id": MEMBER, "role_description": "Agent"}


def console_config():
    return SimpleNamespace(
        server_url="http://127.0.0.1:8000",
        enrollment_key=None,
        account_token="account-token",
        bindings=(BINDING,),
        installs=(),
    )


class PresenceServer(FakeServer):
    """The same fake Server plus what a bound session's status reads and heartbeats need.

    ``reject_ordinary`` answers an ordinary report with an unrelated 422; ``unrelated_422`` does
    the same for a ``held`` report, or for the ``no_driver`` sent in its place. A 422 records no
    heartbeat.
    """

    def __init__(self, *, held_capability, wake_settlement=True):
        super().__init__(capabilities={
            "reachability_held": held_capability, "wake_settlement": wake_settlement,
        })
        self.heartbeats: list = []
        self.received = asyncio.Event()
        self.unrelated_422 = 0
        self.reject_ordinary = 0

    @property
    def held_capability(self):
        return self.capabilities["reachability_held"]

    @held_capability.setter
    def held_capability(self, value):
        self.capabilities["reachability_held"] = bool(value)

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == "/members/me":
            return {**PROFILE, "binding_epoch": 1, "wake_connected": True}
        if path == "/members/me/wake":
            return {"member_id": MEMBER, "binding_epoch": 1, "wake_connected": True}
        if path == "/invitations":
            return {"invitations": []}
        if path == "/account/members":
            return {"members": []}
        if path == "/presence/heartbeat":
            report = body.get("reachability") if isinstance(body, dict) else None
            state = report.get("state") if isinstance(report, dict) else None
            if state in ("held", "no_driver"):
                if self.unrelated_422:
                    self.unrelated_422 -= 1
                    raise ClientError("invalid_request", "Server rejected the request parameters")
            elif body is not None and self.reject_ordinary:
                self.reject_ordinary -= 1
                raise ClientError("invalid_request", "Server rejected the request parameters")
            self.heartbeats.append(body)
            self.received.set()
            return {"observed_at": "2026-12-31T00:00:00Z"}
        return await super().request(method, path, token, query=query, body=body)

    async def next(self, count, *, timeout=2.0):
        while len(self.heartbeats) < count:
            self.received.clear()
            try:
                await asyncio.wait_for(self.received.wait(), timeout)
            except TimeoutError:
                raise AssertionError(
                    f"the Client recorded {len(self.heartbeats)} heartbeats, not {count}"
                ) from None
        return self.heartbeats[count - 1]


@asynccontextmanager
async def console(path, server, driver):
    """A signed-in console whose session holds a Codex lease on the thread under test."""
    with open_store(path) as notices:
        built = build_coordinator(
            console_config(), server, notices, SimpleNamespace(emit=lambda notice: None),
            None, {"codex": driver}, signed_in_console=True,
        )
        assert await built.confirmed_binding(built._console_id(CONSOLE_IDENTITY)) is not None
        built._set_lease(CONSOLE_IDENTITY, Lease("codex", THREAD))
        yield built, built._sessions[CONSOLE_IDENTITY]


async def held_slot(built, session, driver):
    """A tracked mention whose turn cannot be found: the slot holds later deliveries back."""
    built.delivery.enqueue_mention(session, mention(30), "")
    state, _ = await built.delivery._hand_off(BINDING.member_token, session, mention(30))
    assert state == "in_flight", state
    driver.observations = ["unknown"]
    assert await built.delivery._settle_in_flight(session) is True


async def heartbeat(built, session, server, count):
    session.presence_ready.set()  # a worker that was cancelled may have cleared it
    worker = asyncio.create_task(built._publish_presence(BINDING, session))
    try:
        return await server.next(count)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("interrupted, complete, expected", [
    (False, None, "unknown"),
    (False, True, "taken"),
    (None, False, "original"),
    (True, False, "original"),
], ids=["false-then-null", "false-then-true", "null-then-false", "true-then-false"])
def test_only_the_first_complete_lookup_after_a_move_decides(tmp_path, interrupted, complete, expected):
    """The Lab lead's table for an interrupted recovery (issue #1026, comment 8247398427).

    Page one of two is stored, page two fails, and the same store is closed and opened again.
    Pages from a lookup that broke off are provisional, so the first complete lookup decides:
    `false` is an ordinary mention, and `true`, `null` and a missing value are check-first with
    exactly one marked notice. Independent of the marks, nothing from before the move goes out
    while the lookup is incomplete, an event completed locally stays completed, and a notice
    budget that is already spent stays spent.
    """
    path = tmp_path / "notices"
    server = FakeServer()
    # Two real pages: 30, 31, 32 and 97 filler events on page one, 130 and 131 on page two.
    server.unprocessed = (
        [inbox_event(30), inbox_event(31), inbox_event(32)]
        + [inbox_event(33 + index, room=OTHER_ROOM) for index in range(97)]
        + [inbox_event(130), inbox_event(131)]
    )
    server.wake_taken.update({30: interrupted, 31: False, 130: False, 131: False})

    def only_this_room(rig):
        rig.view.admitted = lambda notice: notice.get("room_id") == ROOM
        rig.driver.observations = ["completed"]

    async def run():
        first = Rig.open(path, server=server)
        try:
            only_this_room(first)
            # The first device dispatches 32 at epoch 1; its turn ends and the chat is told once.
            await submit(first, 32)
            assert await end_turn(first, "completed") is False
            await first.flush()
            only(notices_for(first.driver.writes, 32), "the notice that spends the budget of 32")
            sent = len(first.driver.writes)

            # The same Client and store move to epoch 2. The first lookup stores page one and
            # loses page two.
            first.move_to(epoch=2, address=OTHER_THREAD)
            server.member_epoch = 2
            server.break_inbox_after = 1
            broke_off = False
            try:
                await first.manager.sync_notifications(first.session)
            except ClientError as error:
                broke_off = error.code == "unavailable"
            assert broke_off, "the lookup did not break off after page one"
            assert len(first.driver.writes) == sent, "something went out while the lookup was incomplete"
            # The Agent completes 31 locally while the lookup is incomplete.
            await first.manager.complete_mentions(first.session, [31])
            assert first.store.mention_handled(SCOPE, 31)
        finally:
            first.close()

        # The Server's record of the first event changes before the complete lookup. Event 32
        # takes the same mark, so the spent budget is checked for every mark.
        server.wake_taken[30] = complete
        server.wake_taken[32] = complete
        again = Rig.open(path, server=server, epoch=2, address=OTHER_THREAD)
        try:
            only_this_room(again)
            # Each delivered event is answered on the Server by the time its own turn ends, so
            # no reconciliation notice follows an ordinary delivery.
            again.driver.before_inspect = lambda marker: server.handled.add(event_of(marker))
            server.fail_inbox = 1
            await again.flush(timeout=0.5)
            assert server.fail_inbox == 0, "the loop never asked the Server"
            assert again.driver.writes == [], "something went out while the lookup was incomplete"

            server.fail_inbox = 0
            await again.flush()
            writes = again.driver.writes
            if expected == "original":
                first_for_30 = only(
                    [text for text in texts(writes) if names(text, 30)], "wake-up for the first event",
                )
                assert body(30) in first_for_30, "the proven untaken event is not delivered"
                assert len(instructions_for(writes, 30)) == 1, "the original does not go out once"
                assert not notices_for(writes, 30), "a notice went out for a proven untaken event"
            else:
                text = only(notices_for(writes, 30), "check-first notice for the first event")
                assert_check_first(text, 30)
                assert_one_marked_notice(again, 30)
                assert not instructions_for(writes, 30), "an original went out for a check-first event"
                if expected == "taken":
                    assert TAKEOVER_RULE in norm(text)
                else:
                    assert_unknown_taken(text)
            # Independent of the marks.
            assert not instructions_for(writes, 31), "a completed event was sent again"
            assert not notices_for(writes, 31), "a completed event got a notice"
            assert again.store.mention_handled(SCOPE, 31), "the local completion was lost"
            assert not notices_for(writes, 32), "a spent notice budget was used again"
            assert not instructions_for(writes, 32), "a dispatched event was sent again"
            # The complete lookup read the second page as well.
            assert instructions_for(writes, 130), "the second page was not recovered"
        finally:
            again.close()

        later = Rig.open(path, server=server, epoch=2, address=OTHER_THREAD)
        try:
            only_this_room(later)
            await later.flush()
            assert later.driver.writes == [], "something was repeated after a restart"
        finally:
            later.close()

    asyncio.run(run())


def test_a_held_slot_reports_held_with_deliveries_held(tmp_path):
    """Use case: "The end of the turn can't be found" - "the status says that deliveries are held
    back": `wake_readiness` reports `held` with blocker `deliveries_held` and no poll.
    """
    async def run():
        server = PresenceServer(held_capability=True)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            status = await built.execute(BINDING.binding_key, "binding_status", {})
            readiness = status["wake_readiness"]
            assert readiness["state"] == "held", readiness
            assert readiness["blocker"] == "deliveries_held", readiness
            assert readiness["poll"] is None, readiness
            assert status["wake_delivery"]["state"] == "ambiguous", status["wake_delivery"]

            # The end is found: nothing is held back any more, and one notice is pending.
            driver.observations = ["completed"]
            assert await built.delivery._settle_in_flight(session) is False
            status = await built.execute(BINDING.binding_key, "binding_status", {})
            assert status["wake_readiness"]["state"] == "ready", status["wake_readiness"]
            assert status["wake_readiness"]["blocker"] is None
            assert status["wake_delivery"]["state"] == "reconciling", status["wake_delivery"]

    asyncio.run(run())


def test_an_older_server_gets_the_legacy_no_driver_heartbeat(tmp_path, monkeypatch):
    """Contract, "Compatibility": "A Client whose Server does not advertise it sends the legacy
    fallback `no_driver` in the heartbeat ... `wake_readiness` for the Agent keeps `held` with
    blocker `deliveries_held` in that case".
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05)

    async def run():
        server = PresenceServer(held_capability=False)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            assert await heartbeat(built, session, server, 1) == {
                "reachability": {"state": "no_driver", "rooms": None},
            }
            status = await built.execute(BINDING.binding_key, "binding_status", {})
            assert status["wake_readiness"]["state"] == "held", status["wake_readiness"]
            assert status["wake_readiness"]["blocker"] == "deliveries_held"

    asyncio.run(run())


def test_an_unrelated_422_does_not_switch_the_client_to_the_legacy_fallback(tmp_path, monkeypatch):
    """Use case: "A heartbeat gets an unrelated 422" - "No heartbeat is recorded, as today, and
    the Client does not switch to the legacy fallback because of it."

    The decision: a 422 for `held`, or for the `no_driver` sent in its place, records no
    heartbeat, never leads to an empty heartbeat and changes nothing else.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05)

    async def run():
        server = PresenceServer(held_capability=True)
        server.unrelated_422 = 1
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            first = await heartbeat(built, session, server, 1)
            assert first == {"reachability": {"state": "held", "rooms": None}}
            second = await heartbeat(built, session, server, 2)
            assert second == first, "the Client switched to the legacy fallback after a 422"
            assert None not in server.heartbeats, "the Client sent a heartbeat without its report"

    asyncio.run(run())


@pytest.mark.parametrize("held_capability, state", [(True, "held"), (False, "no_driver")])
def test_a_held_member_still_reports_after_an_ordinary_422(
    tmp_path, monkeypatch, held_capability, state,
):
    """Case: "A held member after an ordinary 422: its report still goes out."

    An ordinary report that the Server rejects with 422 turns ordinary reports off, as today.
    `held`, and the `no_driver` sent in its place, always go out with their report.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05)

    async def run():
        server = PresenceServer(held_capability=held_capability)
        server.reject_ordinary = 1
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            assert await heartbeat(built, session, server, 1) is None, "the ordinary report was not refused"
            assert await heartbeat(built, session, server, 2) is None, "ordinary reports were not turned off"
            await held_slot(built, session, driver)
            assert await heartbeat(built, session, server, 3) == {
                "reachability": {"state": state, "rooms": None},
            }

    asyncio.run(run())


def test_an_upgraded_server_receives_held_from_the_next_connection(tmp_path, monkeypatch):
    """Use case: "The Server is upgraded and now advertises `reachability_held`" - "From the
    Client's next connection the heartbeat carries `held`, and a blocked member is no longer
    reported as `no_driver`."

    The decision: support is read once on every connection to the Server, not before each
    heartbeat. The next connection here is a new console on the same store, so a decision cached
    in the Client's local state would show.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05)
    path = tmp_path / "notices"

    async def run():
        server = PresenceServer(held_capability=False)
        driver = FakeQueue()
        async with console(path, server, driver) as (built, session):
            await held_slot(built, session, driver)
            assert await heartbeat(built, session, server, 1) == {
                "reachability": {"state": "no_driver", "rooms": None},
            }
            server.held_capability = True  # upgraded under the open connection
            assert await heartbeat(built, session, server, 2) == {
                "reachability": {"state": "no_driver", "rooms": None},
            }, "support was read again before a heartbeat"
        async with console(path, server, FakeQueue()) as (built, session):
            assert await heartbeat(built, session, server, 3) == {
                "reachability": {"state": "held", "rooms": None},
            }

    asyncio.run(run())
