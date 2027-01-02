"""NP-34: managed worker offers under load, no model (#948, #966).

One temporary Server and account carry several rooms at once.  Each room has a
leader Client and three receiver Clients, each with its own stand-in managed
worker command line.  A seed picks the handoff room, the ageing room, and the
tool each receiver shares.  Every room then drives a public sequence:

* the first receiver launches until its shared budget is used up; the next
  launch is refused and no process starts;
* the second receiver's offer is observed renewing its lease, changes its
  selection (the old offer ID becomes invalid), launches once, and is then
  withdrawn ("Stop sharing"); no launch starts after the withdrawal;
* in one room the leadership changes, the old leader can no longer list or
  launch, and the new leader gets a fresh selection and a budget shared with
  the receiver's policy;
* in another room the receiver Client is stopped while its worker is in a
  turn; the worker process ends and the offer ages out within one minute.

The benchmark reports worker_launch_latency (launch request to worker reply
seen in the room) and worker_offer_listing_latency (list_worker_offers round
trip), plus publish, withdrawal and ageing latencies.  It holds a 300 s
deadline (500 s in quick mode is never used; quick only shrinks the rooms).
A failed invariant names the seed and the room.  It runs only on a POSIX host:
native Windows cannot host a managed worker (docs/modules/managed-workers.md).
"""

import asyncio
import os
import random
import sys
import time
from collections import deque
from contextlib import AsyncExitStack, suppress
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

from mcp.types import ElicitResult

from tests.scenarios import _results, _stack
from tests.scenarios._stack import Developer, Server, allow, tool

sys.path.insert(0, str(_stack.ROOT / "client/shared/src"))
from teamup_client.ipc import call

from tests.scenarios._workers import (
    INSTALL,
    RECEIVER_HARNESS,
    _label,
    add_lead,
    alive,
    blocked,
    cleanup_worker_processes,
    harnesses,
    interactive,
    reset_hold,
    rtool,
    serve,
    sign_in,
    stop,
    turns,
    wait_dead,
    worker_cli,
    worker_pid,
)
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric

DEFAULT_SEED = 20261230
BUDGET = 300.0
HARNESS_KINDS = ("dsh", "codex")
ROOMS = 6
QUICK_ROOMS = 2
RECEIVERS = 3
QUOTA = 2


def _when(value):
    """Parse the RFC 3339 lease expiry the Server prints."""
    return datetime.fromisoformat(value)


class _Receiver:
    """One receiver Client, its stand-in command lines and its offer."""

    def __init__(self, room, index):
        self.room = room
        self.index = index
        self.name = f"r{room.index}-recv{index}"
        # Each receiver has its own binding identity on the Server; sharing one
        # install/session between Clients would race over the same credential.
        self.install = f"receiver-{room.index}-{index}"
        self.session = self.install
        self.root = room.ws.root / f"{self.name}-harness"
        self.root.mkdir(mode=0o700)
        self.kinds = harnesses(self.root, HARNESS_KINDS)
        self.policy = room.ws.root / f"{self.name}-grant.json"
        self.dev = None
        self.agent = None
        self.member = None
        self.choices = deque()
        self.forms = []
        self.answered = 0.0
        self.offer = None
        self.initial_kind = None
        self.changed_kind = None

    async def ask(self, context, params):
        """Answer the owner's share form as the native chat would."""
        self.forms.append(params)
        options = params.requestedSchema["properties"]["choice"]["enum"]
        token = self.choices.popleft() if self.choices else "skip"
        label = _label(options, token)
        if label is None:
            return ElicitResult(action="cancel")
        self.answered = time.perf_counter()
        return ElicitResult(action="accept", content={"choice": label})

    def home(self, kind):
        return self.kinds[kind]["home"]


class _Room:
    """One room with a leader Client, three receivers and one seeded script."""

    def __init__(self, workload, index, mode, rng):
        self.w = workload
        self.index = index
        self.mode = mode
        self.ws = workload.ws
        self.prefix = f"r{index}"
        self.lead = None
        self.lead_agent = None
        self.lead_member = None
        self.id = None
        self.board_version = None
        self.receivers = []
        for position in range(RECEIVERS):
            rec = _Receiver(self, position)
            initial = rng.choice(HARNESS_KINDS)
            rec.initial_kind = initial
            rec.changed_kind = rng.choice([k for k in HARNESS_KINDS if k != initial])
            self.receivers.append(rec)

    # Startup ---------------------------------------------------------------

    def _start_clients(self):
        ws = self.ws
        self.lead = Developer(ws, f"{self.prefix}-lead", self.w.server)
        sign_in(self.lead, self.w.token)
        serve(ws, self.lead)
        for rec in self.receivers:
            rec.dev = Developer(ws, rec.name, self.w.server)
            sign_in(
                rec.dev,
                self.w.token,
                binding={
                    "harness_instance_id": rec.install,
                    "session_key": rec.session,
                    "harness": RECEIVER_HARNESS,
                },
            )
            worker_cli(rec.dev, rec.kinds, "init-install", INSTALL)
            serve(ws, rec.dev)

    async def _register(self, rec):
        rec.member = await call(
            rec.dev.socket_path,
            rec.dev.binding_key,
            "register",
            {
                "name": f"Receiver {self.index}-{rec.index}",
                "description": "Offers one local tool to the room leader.",
            },
        )

    def _authorize(self):
        for rec in self.receivers:
            worker_cli(
                rec.dev,
                rec.kinds,
                "workers",
                "authorize",
                "--on-join",
                "--receiver",
                rec.install,
                rec.session,
                "--room",
                self.id,
                "--workspace",
                str(self.w.workspace),
                "--homes",
                str(rec.root),
                "--quota",
                str(self.w.quota),
                "--max-followups",
                "1",
                "--allow",
                *HARNESS_KINDS,
                "--output",
                str(rec.policy),
            )
            stop(rec.dev)
            # A supervisor only starts with a policy; it becomes ready once the
            # receiver is a member and has acknowledged the Board.
            serve(self.ws, rec.dev, rec.policy)

    async def _open(self, rec):
        rec.agent = await self.w.stack.enter_async_context(
            interactive(rec.dev, rec.ask)
        )
        await rtool(
            rec.agent,
            "join_room",
            room_id=self.id,
            client_request_id=f"{rec.name}-join",
            thread=rec.session,
        )
        board = await rtool(rec.agent, "get_board", room_id=self.id, thread=rec.session)
        rec.choices.append(rec.initial_kind)
        ack = asyncio.create_task(
            rtool(
                rec.agent,
                "ack_board",
                room_id=self.id,
                version=board["version"],
                thread=rec.session,
            )
        )
        try:
            offer = await self.w.wait_offer(self, rec, timeout=30)
            self.w.add_publish(rec)
        finally:
            await ack
        rec.offer = offer
        rows = await self.w.offers(self)
        row = self.w.row(rows, rec)
        assert row and row["offer_id"] == offer["offer_id"], (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "is not listed after it shared"
        )

    async def start(self):
        await asyncio.to_thread(self._start_clients)
        self.lead_agent = await self.w.stack.enter_async_context(self.lead.agent())
        self.lead_member = await tool(
            self.lead_agent,
            "register",
            name=f"Load Lead {self.index}",
            description="Orders worker reviews and launches them from offers.",
        )
        self.id = (
            await tool(
                self.lead_agent,
                "create_room",
                name=f"Worker load {self.index}",
                rules="Workers read the Board; Board text stays out of prompts.",
                protocol="The lead addresses review tasks to this room.",
            )
        )["room_id"]
        board = await tool(self.lead_agent, "get_board", room_id=self.id)
        await tool(
            self.lead_agent, "ack_board", room_id=self.id, version=board["version"]
        )
        self.board_version = board["version"]
        await asyncio.gather(*(self._register(rec) for rec in self.receivers))
        await asyncio.to_thread(self._authorize)
        for rec in self.receivers:
            await self._open(rec)

    # Workload --------------------------------------------------------------

    async def run(self):
        first, second, third = self.receivers
        await self._exhaust(first)
        await self._renew_change_withdraw(second)
        if self.mode == "normal":
            await self._exhaust(third)
        elif self.mode == "handoff":
            await self._handoff(third)
        else:
            await self._aging(third)

    async def _exhaust(self, rec):
        """Spend the whole budget on one offer, then prove the next launch is refused."""
        home = rec.home(rec.initial_kind)
        assert turns(home) == [], f"unexpected earlier turns in {rec.name}"
        for number in range(self.w.quota):
            _, reply = await self.w.launch(
                self, rec, title=f"Load review {self.index}-{rec.index}-{number}"
            )
            assert reply["mention_member_id"] == self.lead_member["member_id"]
        await self.w.wait_no_offer(self, rec, timeout=25)
        worked = 2 * self.w.quota  # READY plus the task turn, per worker
        assert len(turns(home)) == worked, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            f"ran {len(turns(home))} turns for {self.w.quota} launches"
        )
        await tool(
            self.lead_agent,
            "launch_worker",
            room_id=self.id,
            offer_id=rec.offer["offer_id"],
            client_task_id=f"{rec.name}-over",
            title="Over budget",
            description="test task marker",
            error="conflict",
        )
        await asyncio.sleep(1.0)
        assert len(turns(home)) == worked, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "started a worker over the launch budget"
        )
        rows = await self.w.offers(self)
        assert all(
            row["receiver_member_id"] != rec.member["member_id"] for row in rows
        ), f"NP-34 seed={self.w.seed}: an exhausted offer is still listed"

    async def _renew_change_withdraw(self, rec):
        """A renewed lease, a changed selection, one launch and a withdrawal."""
        home = rec.home(rec.changed_kind)
        rows = await self.w.offers(self)
        first = self.w.row(rows, rec)
        assert first and first["offer_id"] == rec.offer["offer_id"]
        assert first["remaining"] == self.w.quota
        initial_expiry = _when(first["lease_expires_at"])

        # The Client renews every 20 s with a 60 s lease; a later expiry proves it.
        await asyncio.sleep(22)
        rows = await self.w.offers(self)
        renewed = self.w.row(rows, rec)
        assert renewed and renewed["offer_id"] == rec.offer["offer_id"], (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "lost its offer while it was renewing"
        )
        assert _when(renewed["lease_expires_at"]) > initial_expiry, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "did not renew its lease"
        )
        assert renewed["remaining"] == self.w.quota

        # A change of selection invalidates the previous offer ID.
        old = renewed["offer_id"]
        rec.choices.append(rec.changed_kind)
        share = asyncio.create_task(
            rtool(rec.agent, "share_workers", room_id=self.id, thread=rec.session)
        )
        changed = await self.w.wait_offer(self, rec, not_id=old)
        self.w.add_publish(rec)
        result = await share
        assert result["state"] == "shared", result
        assert changed["harnesses"] == [rec.changed_kind], changed
        assert changed["remaining"] == self.w.quota, changed
        rec.offer = changed
        await tool(
            self.lead_agent,
            "launch_worker",
            room_id=self.id,
            offer_id=old,
            client_task_id=f"{rec.name}-old",
            title="Old selection",
            description="test task marker",
            error="conflict",
        )
        await asyncio.sleep(1.0)
        assert turns(home) == [], (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "started a worker for a replaced offer"
        )

        # One allowed launch; the budget is shared across the selection change.
        _, reply = await self.w.launch(
            self, rec, title=f"Load review {self.index}-{rec.index}-changed"
        )
        assert reply["mention_member_id"] == self.lead_member["member_id"]
        assert len(turns(home)) == 2, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "did not run the changed tool once"
        )
        await self.w.wait_offer(
            self,
            rec,
            predicate=lambda row: (
                row["offer_id"] == rec.offer["offer_id"]
                and row["remaining"] == self.w.quota - 1
            ),
            timeout=25,
        )

        # Withdraw ("Stop sharing"); a launch with the withdrawn ID is refused.
        rec.choices.append("stop")
        share = asyncio.create_task(
            rtool(rec.agent, "share_workers", room_id=self.id, thread=rec.session)
        )
        await self.w.wait_no_offer(self, rec, timeout=25)
        self.w.add_withdraw(rec)
        result = await share
        assert result["state"] == "private", result
        await tool(
            self.lead_agent,
            "launch_worker",
            room_id=self.id,
            offer_id=rec.offer["offer_id"],
            client_task_id=f"{rec.name}-withdrawn",
            title="Withdrawn offer",
            description="test task marker",
            error="conflict",
        )
        await asyncio.sleep(1.0)
        assert len(turns(home)) == 2, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "started a worker after the offer was withdrawn"
        )

    async def _handoff(self, rec):
        """Leadership changes; the old offer is unusable and the new leader shares again."""
        old_lead = self.lead_agent
        adapter = SimpleNamespace(
            ws=self.ws, token=self.w.token, server=self.w.server, room=self.id
        )
        second_dev, second_agent, second_member = await add_lead(
            adapter, self.w.stack, "Second Lead"
        )
        self.w.extra_devs.append(second_dev)
        rooms = await tool(old_lead, "list_rooms")
        role = next(row for row in rooms["rooms"] if row["room_id"] == self.id)[
            "leadership"
        ]
        roster = (await tool(old_lead, "list_room_members", room_id=self.id))["members"]
        candidate = next(
            row for row in roster if row["member_id"] == second_member["member_id"]
        )
        await tool(
            old_lead,
            "handoff_room_leadership",
            room_id=self.id,
            leadership_epoch=role["leadership_epoch"],
            mode="choose",
            member_id=second_member["member_id"],
            membership_id=candidate["membership_id"],
        )
        self.lead_agent, self.lead_member = second_agent, second_member
        await tool(old_lead, "list_worker_offers", room_id=self.id, error="forbidden")
        assert await self.w.offers(self) == [], (
            f"NP-34 seed={self.w.seed}: room {self.index} listed the old leader's offers"
        )
        await tool(
            old_lead,
            "launch_worker",
            room_id=self.id,
            offer_id=rec.offer["offer_id"],
            client_task_id=f"{rec.name}-old-leader",
            title="Old leader",
            description="test task marker",
            error="forbidden",
        )
        old_offer = rec.offer["offer_id"]

        # The receiver shares with the new leader; the selection is new.
        rec.choices.append(rec.changed_kind)
        share = asyncio.create_task(
            rtool(rec.agent, "share_workers", room_id=self.id, thread=rec.session)
        )
        shared = await self.w.wait_offer(self, rec, not_id=old_offer)
        self.w.add_publish(rec)
        result = await share
        assert result["state"] == "shared", result
        assert shared["harnesses"] == [rec.changed_kind], shared
        assert shared["remaining"] == self.w.quota, shared
        rec.offer = shared
        await tool(
            self.lead_agent,
            "launch_worker",
            room_id=self.id,
            offer_id=old_offer,
            client_task_id=f"{rec.name}-stale-lead",
            title="Offer of the old leader",
            description="test task marker",
            error="conflict",
        )
        await asyncio.sleep(1.0)
        home = rec.home(rec.changed_kind)
        assert turns(home) == [], (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "started a worker from the old leader's offer"
        )
        _, reply = await self.w.launch(
            self, rec, title=f"Load review {self.index}-{rec.index}-handoff"
        )
        assert reply["mention_member_id"] == second_member["member_id"]
        assert len(turns(home)) == 2, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "did not run the new leader's worker once"
        )
        await self.w.wait_offer(
            self,
            rec,
            predicate=lambda row: (
                row["offer_id"] == shared["offer_id"]
                and row["remaining"] == self.w.quota - 1
            ),
            timeout=25,
        )

    async def _aging(self, rec):
        """A stopped Client ends its worker and its offer ages out within a minute."""
        home = rec.home(rec.initial_kind)
        reset_hold(home)
        await tool(
            self.lead_agent,
            "launch_worker",
            room_id=self.id,
            offer_id=rec.offer["offer_id"],
            client_task_id=f"{rec.name}-held",
            title="Held load review",
            description="test task marker hold marker",
        )
        await asyncio.to_thread(blocked, home)
        pid = worker_pid(home)
        assert pid and alive(pid), "the held worker did not start"
        assert len(turns(home)) == 2, "the held worker did not take its task"
        stop(rec.dev)
        assert await asyncio.to_thread(wait_dead, pid, 10), (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "left its worker process running after the Client stopped"
        )
        started = time.perf_counter()
        await self.w.wait_no_offer(self, rec, timeout=70)
        elapsed = (time.perf_counter() - started) * 1000
        self.w.aging_ms.append(elapsed)
        assert elapsed <= allow(61_000), (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            f"kept its offer for {elapsed / 1000:.1f}s after the Client stopped"
        )
        await tool(
            self.lead_agent,
            "launch_worker",
            room_id=self.id,
            offer_id=rec.offer["offer_id"],
            client_task_id=f"{rec.name}-aged",
            title="Aged offer",
            description="test task marker",
            error="conflict",
        )
        await asyncio.sleep(1.0)
        assert len(turns(home)) == 2, (
            f"NP-34 seed={self.w.seed}: room {self.index} receiver {rec.index} "
            "started a worker after its Client stopped"
        )
        assert not alive(pid), "a stopped worker process came back"


class _Workload:
    """The shared Server, the seeded room modes and every collected sample."""

    def __init__(self, ws, seed, rooms, quota=QUOTA):
        self.ws = ws
        self.seed = seed
        self.rooms = rooms
        self.quota = quota
        self.server = None
        self.token = None
        self.workspace = None
        self.stack = AsyncExitStack()
        self.room_list = []
        self.all_receivers = []
        self.extra_devs = []
        self.listing_ms = []
        self.publish_ms = []
        self.launch_ms = []
        self.withdraw_ms = []
        self.aging_ms = []
        self.survivors = []
        self.closed = False

    async def setup(self):
        assert self.rooms >= 2, "NP-34 needs a handoff room and an ageing room"
        self.workspace = self.ws.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.server = Server(self.ws, {}).start()
        self.token = self.server.account_key("alice")
        rng = random.Random(self.seed)
        handoff, aging = rng.sample(range(self.rooms), 2)
        for index in range(self.rooms):
            mode = (
                "handoff"
                if index == handoff
                else "aging"
                if index == aging
                else "normal"
            )
            self.room_list.append(_Room(self, index, mode, rng))
        self.all_receivers = [rec for room in self.room_list for rec in room.receivers]

    async def run(self):
        await asyncio.gather(*(room.start() for room in self.room_list))
        await asyncio.gather(*(room.run() for room in self.room_list))

    # Shared observations ----------------------------------------------------

    async def offers(self, room, *, record=True):
        started = time.perf_counter()
        rows = (await tool(room.lead_agent, "list_worker_offers", room_id=room.id))[
            "offers"
        ]
        if record:
            self.listing_ms.append((time.perf_counter() - started) * 1000)
        return rows

    def row(self, rows, rec):
        return next(
            (
                row
                for row in rows
                if row["receiver_member_id"] == rec.member["member_id"]
            ),
            None,
        )

    def add_publish(self, rec):
        self.publish_ms.append((time.perf_counter() - rec.answered) * 1000)

    def add_withdraw(self, rec):
        self.withdraw_ms.append((time.perf_counter() - rec.answered) * 1000)

    async def wait_offer(self, room, rec, *, not_id=None, predicate=None, timeout=30):
        deadline = time.monotonic() + allow(timeout)
        while time.monotonic() < deadline:
            for row in await self.offers(room, record=False):
                if row["receiver_member_id"] != rec.member["member_id"]:
                    continue
                if not_id is not None and row["offer_id"] == not_id:
                    continue
                if predicate is not None and not predicate(row):
                    continue
                return row
            await asyncio.sleep(0.05)
        raise AssertionError(
            f"NP-34 seed={self.seed}: room {room.index} receiver {rec.index} "
            "has no matching offer"
        )

    async def wait_no_offer(self, room, rec, timeout=70):
        deadline = time.monotonic() + allow(timeout)
        while time.monotonic() < deadline:
            rows = await self.offers(room, record=False)
            if not any(
                row["receiver_member_id"] == rec.member["member_id"]
                and row["remaining"] > 0
                for row in rows
            ):
                return
            await asyncio.sleep(0.1)
        raise AssertionError(
            f"NP-34 seed={self.seed}: room {room.index} receiver {rec.index} "
            "still lists an offer"
        )

    async def launch(self, room, rec, *, title, description="test task marker"):
        started = time.perf_counter()
        task = await tool(
            room.lead_agent,
            "launch_worker",
            room_id=room.id,
            offer_id=rec.offer["offer_id"],
            client_task_id=f"{rec.name}-{uuid4().hex[:8]}",
            title=title,
            description=description,
        )
        reply = await self.wait_reply(room, task["task_id"])
        self.launch_ms.append((time.perf_counter() - started) * 1000)
        return task, reply

    async def wait_reply(self, room, task_id, timeout=30):
        deadline = time.monotonic() + allow(timeout)
        while time.monotonic() < deadline:
            page = await tool(
                room.lead_agent, "read_messages", room_id=room.id, limit=100
            )
            for message in page["messages"]:
                if (
                    message.get("client_message_id") == f"worker-{task_id}"
                    and "FIRST" in message["text"]
                ):
                    assert (
                        message["mention_member_id"] == room.lead_member["member_id"]
                    ), (
                        f"NP-34 seed={self.seed}: room {room.index} worker reply "
                        "did not mention the requesting lead"
                    )
                    return message
            await asyncio.sleep(0.1)
        raise AssertionError(
            f"NP-34 seed={self.seed}: no worker reply for task {task_id} "
            f"in room {room.index}"
        )

    # Metrics, cleanup -------------------------------------------------------

    def metrics(self):
        labels = {
            "seed": self.seed,
            "rooms": self.rooms,
            "receivers": RECEIVERS,
            "quota": self.quota,
        }
        out = [
            metric(
                "NP-34",
                "worker_launch_latency",
                "ms",
                labels,
                _results.stats(self.launch_ms),
            ),
            metric(
                "NP-34",
                "worker_offer_listing_latency",
                "ms",
                labels,
                _results.stats(self.listing_ms),
            ),
        ]
        if self.publish_ms:
            out.append(
                metric(
                    "NP-34",
                    "worker_offer_publish_latency",
                    "ms",
                    labels,
                    _results.stats(self.publish_ms),
                )
            )
        if self.withdraw_ms:
            out.append(
                metric(
                    "NP-34",
                    "worker_offer_withdraw_latency",
                    "ms",
                    labels,
                    _results.stats(self.withdraw_ms),
                )
            )
        if self.aging_ms:
            out.append(
                metric(
                    "NP-34",
                    "worker_offer_aging",
                    "ms",
                    labels,
                    _results.single(max(self.aging_ms)),
                )
            )
        return out

    async def close(self):
        if self.closed:
            return
        self.closed = True
        with suppress(Exception):
            await self.stack.aclose()
        devices = [rec.dev for rec in self.all_receivers if rec.dev is not None] + [
            room.lead for room in self.room_list if room.lead is not None
        ]
        devices += self.extra_devs
        await asyncio.gather(
            *(asyncio.to_thread(stop, dev) for dev in devices),
            return_exceptions=True,
        )
        merged = {}
        for rec in self.all_receivers:
            for kind, value in rec.kinds.items():
                merged[f"{rec.name}-{kind}"] = value
        self.survivors += [
            name for name, value in merged.items() if alive(worker_pid(value["home"]))
        ]
        if self.survivors:
            await asyncio.to_thread(cleanup_worker_processes, merged)
        if self.server is not None:
            with suppress(Exception):
                self.server.stop()
        for proc in self.ws.procs:
            with suppress(Exception):
                if proc.alive():
                    self.survivors.append(f"process {proc.name}")


async def worker_launches(ws, quick=False, profile="weekly"):
    """NP-34: many rooms and receivers, offers that renew, change and disappear."""
    raw = os.environ.get("TEAMUP_WORKER_LOAD_SEED", "").strip()
    seed = int(raw) if raw else DEFAULT_SEED
    rooms = QUICK_ROOMS if quick else ROOMS
    workload = _Workload(ws, seed, rooms)
    error = None
    try:
        async with asyncio.timeout(allow(BUDGET)):
            await workload.setup()
            await workload.run()
    except TimeoutError:
        error = BenchmarkFailure(
            f"NP-34 seed={seed}: deadline of {allow(BUDGET):g}s reached",
            workload.metrics(),
            too_slow=True,
        )
    except AssertionError as exc:
        error = BenchmarkFailure(f"NP-34 seed={seed}: {exc}", workload.metrics())
    except BaseException:
        await workload.close()
        raise
    try:
        await workload.close()
    except Exception as exc:  # report a cleanup failure with the verdict
        if error is None:
            raise
        error = BenchmarkFailure(
            f"{error}; cleanup also failed: {exc}", workload.metrics()
        )
    if error is not None:
        raise error
    if workload.survivors:
        raise BenchmarkFailure(
            f"NP-34 seed={seed}: processes left behind: "
            + ", ".join(sorted(workload.survivors)),
            workload.metrics(),
        )
    return workload.metrics()


WORKER_BENCHMARKS = {
    "NP-34": ("Managed worker offers and launches under load", worker_launches),
}
