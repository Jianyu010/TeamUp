"""NP-21: leadership and liveness churn on a controlled clock.

Rooms of scripted members run through repeated availability churn: the leader
drops, the deputy follows, the emergency deputy drops too, heartbeats flap around
the 45-second freshness bound, everyone drops at once, and members turn deaf,
while pings arm reply timers. After every step the benchmark reads the public
projections and checks the leadership and liveness invariants against its own
model of who is available. At the end it reads each room log through the console
route and checks the damping and batching rules over the whole history.

Only time is controlled. Sweeps are the Server's startup sweep after a restart,
so wall-clock time grows with the number of requests, not with the clock.
"""

import asyncio
import itertools
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from tests.scenarios import _results, _stack
from tests.scenarios._focused_rooms import (
    FocusedApi,
    FocusedServer,
    RoomClock,
    room_path,
)
from tests.scenarios._leadership import READY, Crew, room_log
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric, ms

BENCHMARK = "NP-21"
# rooms, members per room, rounds, requests in flight, wall-clock budget (s)
LEVELS = {
    "quick": (2, 7, 2, 16, 120),
    "nightly": (6, 8, 4, 24, 300),
    "weekly": (30, 12, 6, 48, 1200),
}
FRESH = timedelta(seconds=45)
HOLD = timedelta(seconds=60)
ALERT_INTERVAL = timedelta(minutes=10)
DEAF = {"state": "no_driver", "rooms": None}
STAGES = {"clear", "waiting", "checked", "flagged"}
CAUSES = {"no_reply", "idle", "deaf", "offline"}
ROLES = ("leader", "deputy", "emergency_deputy")


def parse(moment):
    return datetime.fromisoformat(moment)


def layout(rooms, size):
    """(name, account) per member per room. The second member shares the leader's
    account and carries a leadership term, so the account rules are exercised."""
    return [
        [
            (f"R{index} Lead", f"lead{index}"),
            (f"R{index} Coordinator", f"lead{index}"),
            (f"R{index} QA", f"qa{index}"),
        ]
        + [(f"R{index} Engineer{k}", f"eng{index}n{k}") for k in range(size - 3)]
        for index in range(rooms)
    ]


@dataclass
class Room:
    names: list
    room: dict = field(default_factory=dict)
    members: list = field(default_factory=list)
    accounts: dict = field(default_factory=dict)  # member_id -> account name
    leader: object = None
    deputy: str | None = None
    epoch: int = 1
    revoked: bool = False  # leadership passed on for a deaf leader
    former: list = field(default_factory=list)  # leaders deposed while deaf
    pings: dict = field(
        default_factory=lambda: defaultdict(set)
    )  # member_id -> message IDs

    @property
    def path(self):
        return room_path(self.room)

    def by_id(self, member_id):
        return next(m for m in self.members if m.member_id == member_id)


class Churn:
    def __init__(self, crew, samples, names, concurrency):
        self.crew, self.api, self.clock = crew, crew.api, crew.clock
        self.samples = samples
        self.gate = asyncio.Semaphore(concurrency)
        self.rooms = [Room(room_names) for room_names in names]
        self.last_beat = {}  # member_id -> clock time of the last heartbeat
        self.deaf = set()  # member IDs whose last report was not ready
        self.violations = []
        self.counts = Counter()

    # Requests ------------------------------------------------------------------

    async def timed(self, name, method, path, token, **kwargs):
        """One idempotent request (a read or a heartbeat). A connection the
        restarted Server closed is retried once on a fresh one."""
        async with self.gate:
            started = time.perf_counter()
            try:
                body = await self.api.call(method, path, token, **kwargs)
            except httpx.TransportError:
                self.counts["transport_retries"] += 1
                body = await self.api.call(method, path, token, **kwargs)
            self.samples[name].append(ms(time.perf_counter() - started))
            return body

    async def each(self, calls):
        return await asyncio.gather(*calls)

    def violate(self, detail):
        self.counts["violations"] += 1
        if len(self.violations) < 20:
            self.violations.append(f"{self.clock.now:%H:%M:%S} {detail}")

    # Setup -----------------------------------------------------------------------

    async def populate(self):
        async def build(state):
            members = []
            for name, account in state.names:
                member = await self.crew.enroll(name, account)
                members.append(member)
                state.accounts[member.member_id] = account
            state.members, state.leader = members, members[0]
            await self.beat(members)
            state.room = await self.api.call(
                "POST",
                "/v1/rooms",
                state.leader.token,
                json={"name": state.names[0][0]},
            )
            await self.api.acknowledge(state.path, state.leader.token)
            # Only this room's accounts: a pool update adds at most 50 at a time.
            await self.crew.trust(
                state.leader, state.room, {account for _, account in state.names}
            )
            for member in members[1:]:
                await self.crew.join(member, state.room)
            projection = await self.crew.leadership(state.leader, state.room)
            if (
                self.rooms.index(state) % 2 == 0
            ):  # Even rooms appoint, odd rooms keep auto.
                _, projection = await self.crew.appoint(
                    state.leader, state.room, members[2]
                )
                assert projection["deputy"]["source"] == "appointed"
            else:
                assert projection["deputy"]["source"] == "auto", projection
            state.deputy = projection["deputy"]["member_id"]

        await asyncio.gather(*(build(state) for state in self.rooms))

    # Availability model ------------------------------------------------------------

    async def beat(self, members, *, deaf=()):
        deaf = {m.member_id for m in deaf}

        async def one(member):
            report = DEAF if member.member_id in deaf else READY
            await self.timed(
                "heartbeat_latency",
                "POST",
                "/v1/presence/heartbeat",
                member.token,
                json={"reachability": report},
            )
            self.last_beat[member.member_id] = self.clock.now
            if member.member_id in deaf:
                self.deaf.add(member.member_id)
            else:
                self.deaf.discard(member.member_id)

        await self.each(one(member) for member in members)

    def everyone(self):
        return [m for state in self.rooms for m in state.members]

    def online(self, member_id):
        seen = self.last_beat.get(member_id)
        return seen is not None and self.clock.now - seen < FRESH

    async def advance(self, seconds, members=(), *, deaf=()):
        self.clock.now += timedelta(seconds=seconds)
        await self.beat(list(members), deaf=deaf)

    async def sweep(self):
        """Restart for the startup sweep and wait until its passes settle."""
        started = time.perf_counter()
        await self.crew.server.restart()
        restarted = time.perf_counter()
        await self.crew.quiesce()
        self.samples["sweep_restart"].append(ms(restarted - started))
        self.samples["sweep_settle"].append(ms(time.perf_counter() - restarted))
        self.counts["sweeps"] += 1

    # Invariants ------------------------------------------------------------------

    async def check(self, label, *, strict=False):
        """Check every room. ``strict`` means every deputy has been available for
        two sweeps at least 60 s apart, so no emergency deputy may remain."""
        await self.each(self.check_room(state, label, strict) for state in self.rooms)

    async def check_room(self, state, label, strict=False):
        self.counts["invariant_checks"] += 1
        leader = state.leader
        summaries = await self.timed(
            "projection_latency", "GET", "/v1/rooms", leader.token
        )
        [summary] = [
            r for r in summaries["rooms"] if r["room_id"] == state.room["room_id"]
        ]
        view = summary["leadership"]
        roster = await self.timed(
            "roster_latency",
            "GET",
            f"{state.path}/members",
            leader.token,
            params={"include_membership": "true"},
        )
        rows = {row["member_id"]: row for row in roster["members"]}
        where = f"{label} room {state.names[0][0]}"

        # Exactly one leader, never replaced for being offline or unresponsive
        # (only the deaf-leader phase revokes, and it updates the model); the
        # deputy stays.
        if (view["leader"] or {}).get("member_id") != leader.member_id:
            self.violate(f"{where}: leader is {view['leader']}")
        if view["leadership_epoch"] != state.epoch:
            self.violate(f"{where}: epoch moved to {view['leadership_epoch']}")
        if (view["deputy"] or {}).get("member_id") != state.deputy:
            self.violate(f"{where}: deputy changed to {view['deputy']}")
        if [m for m, r in rows.items() if r["leadership_role"] == "leader"] != [
            leader.member_id
        ]:
            self.violate(f"{where}: roster leaders differ")

        flagged = set()
        for member_id, row in rows.items():
            live = row["liveness"]
            if live["stage"] not in STAGES:
                self.violate(f"{where}: stage {live['stage']}")
            if live["stage"] == "flagged":
                flagged.add(member_id)
                if live["cause"] not in CAUSES:
                    self.violate(f"{where}: flagged without cause {live}")
            elif live["cause"] is not None:
                self.violate(f"{where}: cause outside flagged {live}")
            if live["stage"] == "clear":
                if live["pending_pings"] != 0 or live["since"] is not None:
                    self.violate(f"{where}: clear record keeps state {live}")
            else:
                pinged = state.pings[member_id]
                if live["message_id"] is not None and live["message_id"] not in pinged:
                    self.violate(f"{where}: unknown armed message {live}")
                if not 1 <= live["pending_pings"] <= len(pinged):
                    self.violate(f"{where}: pending pings out of bounds {live}")

        def available(member_id):
            return (
                member_id is not None
                and self.online(member_id)
                and member_id not in self.deaf
                and member_id not in flagged
            )

        ids = {role: (view[role] or {}).get("member_id") for role in ROLES}
        for role, member_id in ids.items():
            if member_id is not None and view[role]["available"] != available(
                member_id
            ):
                self.violate(
                    f"{where}: {role} available={view[role]['available']} "
                    f"but the model says {available(member_id)}"
                )
        emergency = ids["emergency_deputy"]
        if emergency is not None:
            if state.accounts[emergency] == state.accounts[leader.member_id]:
                self.violate(f"{where}: emergency deputy on the leader's account")
            if emergency in (leader.member_id, state.deputy):
                self.violate(f"{where}: emergency deputy holds another role")
            if available(state.deputy):
                # Allowed while the 60-second clearing hold runs; it must not act.
                self.counts["emergency_held_while_deputy_available"] += 1
                if view["acting_member_id"] == emergency:
                    self.violate(f"{where}: emergency deputy acts beside the deputy")
                if strict:
                    self.violate(
                        f"{where}: emergency deputy outlived its clearing hold"
                    )
        expected = next(
            (m for m in (ids["leader"], ids["deputy"], emergency) if available(m)),
            ids["leader"],
        )
        if view["acting_member_id"] != expected:
            self.violate(
                f"{where}: acting {view['acting_member_id']} expected {expected}"
            )

        # Privileged authority (board view can_edit) belongs to the available leader,
        # else the available deputy, else the leader nominally; an emergency deputy
        # acts for coordination only and never edits (leadership.md#authority).
        privileged = next(
            (m for m in (ids["leader"], ids["deputy"]) if available(m)), ids["leader"]
        )
        expect = {
            member_id: member_id == privileged
            for member_id in (ids["leader"], ids["deputy"], emergency)
            if member_id is not None
        }
        plain = next(m for m in state.members[3:] if m.member_id not in expect)
        expect[plain.member_id] = False
        for former in state.former:  # A deposed leader keeps no authority.
            expect.setdefault(former.member_id, False)
        for member_id, allowed in expect.items():
            board = await self.timed(
                "board_view_latency",
                "GET",
                f"{state.path}/board/view",
                state.by_id(member_id).token,
            )
            if board["can_edit"] != allowed:
                self.violate(f"{where}: can_edit={board['can_edit']} for {member_id}")

    async def flap_observed(self, stale):
        """The leaders' availability flips exactly at the 45-second bound."""
        views = await self.each(
            self.crew.leadership(s.members[3], s.room) for s in self.rooms
        )
        for state, view in zip(self.rooms, views, strict=True):
            if view["leader"]["available"] == stale:
                self.violate(
                    f"flap {state.names[0][0]}: leader available="
                    f"{view['leader']['available']} with a stale={stale} heartbeat"
                )
            else:
                self.counts["flaps_stale" if stale else "flaps_fresh"] += 1

    async def hold(self, online):
        """Pass the 60-second hold in two fresh 31-second steps, then sweep."""
        for _ in range(2):
            await self.advance(31, online)
        await self.sweep()

    async def emergencies(self, what, unavailable, *, previous=None):
        """Every room has an available emergency deputy that acts; with
        ``previous`` it must differ from the one chosen before. Returns them."""
        views = await self.each(
            self.crew.leadership(s.members[3], s.room) for s in self.rooms
        )
        chosen = {}
        for state, view in zip(self.rooms, views, strict=True):
            emergency = (view["emergency_deputy"] or {}).get("member_id")
            where = f"{what} {state.names[0][0]}"
            if emergency is None or emergency in unavailable:
                self.violate(f"{where}: no available emergency deputy in {view}")
                continue
            if previous is not None and emergency == previous.get(
                state.room["room_id"]
            ):
                self.violate(f"{where}: the unavailable emergency deputy was kept")
                continue
            if view["acting_member_id"] != emergency:
                self.violate(f"{where}: the emergency deputy does not act {view}")
                continue
            self.counts[f"emergency_{what}"] += 1
            chosen[state.room["room_id"]] = emergency
        return chosen

    # Workload ----------------------------------------------------------------------

    async def post(self, state, member, text, mentions=()):
        async with self.gate:
            started = time.perf_counter()
            message = await self.crew.post(member, state.room, text, mentions=mentions)
            self.samples["post_latency"].append(ms(time.perf_counter() - started))
        for target in mentions:
            state.pings[target.member_id].add(message["message_id"])
        self.counts["pings"] += len(mentions)
        return message

    def engineers(self, state, round_):
        others = [m for m in state.members[3:] if m.member_id != state.deputy]
        return [others[(round_ + k) % len(others)] for k in range(3)]

    async def ping(self, round_):
        async def one(state):
            sender, answering, absent = self.engineers(state, round_)
            deputy = state.by_id(state.deputy)
            await self.post(
                state,
                sender,
                f"Round {round_}: status please.",
                mentions=[state.leader, deputy, answering, absent],
            )
            await self.post(
                state, deputy, f"Round {round_}: echo.", mentions=[answering]
            )

        await self.each(one(state) for state in self.rooms)

    async def round(self, round_):
        everyone = self.everyone()
        leaders = {s.leader.member_id for s in self.rooms}
        deputies = {s.deputy for s in self.rooms}
        start = self.clock.now
        await self.ping(round_)

        # The leader drops, then the deputy soon after.
        await self.advance(46, [m for m in everyone if m.member_id not in leaders])
        await self.check(f"r{round_} leader out")
        up = [m for m in everyone if m.member_id not in leaders | deputies]
        for _ in range(2):  # The deputy's last heartbeat is 60 s old: stale.
            await self.advance(30, up)
        await self.check(f"r{round_} deputy out")
        await self.sweep()  # The sweep observes the missing deputy; the hold starts.
        await self.check(f"r{round_} deputy out, hold running")
        await self.hold(up)
        await self.check(f"r{round_} emergency chosen")
        chosen = await self.emergencies("created", leaders | deputies)

        # The emergency deputy drops too, past its own 60-second hold.
        down = leaders | deputies | set(chosen.values())
        rest = [m for m in everyone if m.member_id not in down]
        for _ in range(2):  # 62 s without a heartbeat: the emergency deputy is stale.
            await self.advance(31, rest)
        await self.sweep()
        await self.check(f"r{round_} emergency out, hold running")
        await self.hold(rest)
        await self.check(f"r{round_} emergency replaced")
        await self.emergencies("replaced", down, previous=chosen)

        # Everyone returns: authority is back at once; the sweep clears emergencies.
        await self.beat(everyone)
        await self.check(f"r{round_} restored")
        await self.sweep()
        await self.check(f"r{round_} restored and swept")
        # Two 31-second steps keep every heartbeat fresh; the clearing hold passes.
        for _ in range(2):
            await self.advance(31, everyone)
        await self.sweep()
        await self.check(f"r{round_} emergency cleared", strict=True)

        # Leaders and some engineers flap around the 45-second bound.
        flappers = leaders | {
            self.engineers(s, round_ + 1)[0].member_id for s in self.rooms
        }
        steady = [m for m in everyone if m.member_id not in flappers]
        flapping = [m for m in everyone if m.member_id in flappers]
        await self.beat(flapping)
        # Each gap is the age of the flappers' last heartbeat when the sweep and the
        # check run, just under or just over the 45-second bound; then they beat.
        for step, gap in enumerate((44, 46, 44, 46, 46, 44)):
            await self.advance(22, steady)
            await self.advance(gap - 22, steady)
            await self.sweep()
            await self.check(f"r{round_} flap {step} ({gap} s)")
            await self.flap_observed(gap > 45)
            await self.beat(flapping)

        # Mass simultaneous outage, held past the damping window.
        await self.advance(46)
        await self.check(f"r{round_} mass outage")
        await self.sweep()
        await self.advance(61)
        await self.sweep()
        await self.check(f"r{round_} mass outage held")

        # Back online; one engineer per room is deaf and one stays offline while
        # the reply timers come due.
        # Odd rounds make the answering engineer deaf, even rounds the sender.
        deaf = [self.engineers(s, round_)[round_ % 2] for s in self.rooms]
        absent = {self.engineers(s, round_)[2].member_id for s in self.rooms}
        online = [m for m in everyone if m.member_id not in absent]
        await self.beat(online, deaf=deaf)
        await self.check(f"r{round_} deaf")
        self.clock.now = max(self.clock.now, start + timedelta(minutes=11))
        await self.beat(online, deaf=deaf)
        await self.sweep()
        await self.check(f"r{round_} replies due")
        # Even rooms answer; odd rooms stay silent and are flagged after the grace.
        await self.each(
            self.post(s, s.by_id(s.deputy), f"Round {round_}: on it.")
            for i, s in enumerate(self.rooms)
            if i % 2 == 0
        )
        self.clock.now += timedelta(minutes=6)
        await self.beat(online, deaf=deaf)
        await self.sweep()
        await self.check(f"r{round_} grace over")
        # Alerts come due once more within the round for later flags.
        self.clock.now += ALERT_INTERVAL
        await self.beat(online)
        await self.sweep()
        await self.check(f"r{round_} alerts")

        # Everyone posts, clearing every record before the next round.
        await self.beat(everyone)
        await self.each(
            self.post(s, member, f"Round {round_} wrap-up.")
            for s in self.rooms
            for member in s.members
        )
        await self.check(f"r{round_} cleared")

    async def deaf_leaders(self):
        """Every other room's leader stays online but cannot be woken past the
        30-minute grace; each such room converges to exactly one new leader, its
        available deputy, while the other rooms keep theirs."""
        victims = self.rooms[::2]
        deaf = [s.leader for s in victims]
        everyone = self.everyone()
        await self.beat(everyone, deaf=deaf)
        await self.sweep()
        await self.check("deaf leaders: grace starts")
        for state in victims:
            notices = await self.crew.notices(
                state.leader, "leadership_at_risk", room=state.room
            )
            if [n["leadership_epoch"] for n in notices] != [1]:
                self.violate(f"deaf {state.names[0][0]}: at-risk notices {notices}")
        # 40-second heartbeats keep everyone online through the grace period.
        for step in range(1, 47):
            await self.advance(40, everyone, deaf=deaf)
            if step % 8 == 0:
                await self.sweep()
                await self.check(f"deaf leaders +{step * 40 // 60} min")
        await self.advance(40, everyone, deaf=deaf)  # 31 minutes in
        await self.sweep()
        for state in victims:
            view = await self.crew.leadership(state.members[3], state.room)
            successor = (view["leader"] or {}).get("member_id")
            if successor != state.deputy or view["leadership_epoch"] != 2:
                self.violate(f"deaf {state.names[0][0]}: leadership is {view}")
                continue
            self.counts["deaf_leader_revocations"] += 1
            state.former.append(state.leader)
            state.leader, state.epoch, state.revoked = state.by_id(successor), 2, True
            new_deputy = (view["deputy"] or {}).get("member_id")
            if (
                new_deputy is None
                or state.accounts[new_deputy] == state.accounts[successor]
            ):
                self.violate(f"deaf {state.names[0][0]}: no valid new deputy {view}")
            state.deputy = new_deputy
        await self.check("deaf leaders: revoked")
        await self.beat(everyone)  # The former leaders become wakeable again.
        await self.check("deaf leaders: former leaders back")
        await self.sweep()
        for _ in range(2):
            await self.advance(31, everyone)
        await self.sweep()
        await self.check("deaf leaders: settled", strict=True)

    # Room log --------------------------------------------------------------------

    async def audit(self, admin):
        for state in self.rooms:
            started = time.perf_counter()
            entries, _ = await room_log(self.api, admin.console, state.room)
            self.samples["room_log_read"].append(ms(time.perf_counter() - started))
            self.audit_room(state, entries)

    def audit_room(self, state, entries):
        where = f"log {state.names[0][0]}"
        by_kind = defaultdict(list)
        for entry in entries:
            by_kind[entry["kind"]].append(entry)
        self.counts["log_entries"] += len(entries)

        expected = ["created", "leader_unreachable"] if state.revoked else ["created"]
        if [e["detail"]["reason"] for e in by_kind["leadership_changed"]] != expected:
            self.violate(f"{where}: leadership changed {by_kind['leadership_changed']}")

        acting = by_kind["acting_leader_changed"]
        self.counts["acting_changes"] += len(acting)
        for previous, entry in itertools.pairwise(acting):
            if entry["detail"]["from"] != previous["detail"]["to"]:
                self.violate(f"{where}: acting chain broken at {entry['log_id']}")
            if parse(entry["at"]) - parse(previous["at"]) < HOLD:
                self.violate(
                    f"{where}: acting entries {previous['at']} and {entry['at']} flap"
                )

        emergency = by_kind["emergency_deputy_changed"]
        self.counts["emergency_changes"] += len(emergency)
        reasons = Counter(e["detail"]["reason"] for e in emergency)
        self.counts["log_emergency_created"] += reasons["deputy_unavailable"]
        self.counts["log_emergency_replaced"] += reasons["previous_unavailable"]
        chosen_at = {}
        for entry in emergency:
            detail = entry["detail"]
            if detail["to"] is not None:
                if (
                    state.accounts[detail["to"]]
                    == state.accounts[state.leader.member_id]
                ):
                    self.violate(f"{where}: emergency on leader account {entry}")
                chosen_at[detail["to"]] = parse(entry["at"])
            if detail["reason"] == "previous_unavailable":
                since = chosen_at.get(detail["from"])
                if since is not None and parse(entry["at"]) - since < HOLD:
                    self.violate(f"{where}: emergency replaced within 60 s {entry}")

        checks = [
            (e["subject_member_id"], e["detail"]["message_id"])
            for e in by_kind["check_in_sent"]
        ]
        self.counts["liveness_checks"] += len(checks)
        for key, count in Counter(checks).items():
            if count > 1:
                self.violate(f"{where}: {count} check-ins for one arming {key}")
        flags = [
            (e["subject_member_id"], e["detail"]["message_id"])
            for e in by_kind["member_flagged"]
            if e["detail"]["message_id"] is not None
        ]
        self.counts["flags"] += len(by_kind["member_flagged"])
        for key, count in Counter(flags).items():
            if count > 1:
                self.violate(f"{where}: {count} flags for one arming {key}")
        for member_id, message_id in checks + flags:
            if message_id not in state.pings[member_id]:
                self.violate(
                    f"{where}: timer for a message that never pinged {member_id}"
                )

        alerts = defaultdict(list)
        for entry in by_kind["leader_alerted"]:
            alerts[entry["subject_member_id"]].append(parse(entry["at"]))
            if entry["subject_member_id"] in entry["detail"]["member_ids"]:
                self.violate(f"{where}: alert about the recipient itself {entry}")
        self.counts["alerts"] += len(by_kind["leader_alerted"])
        for recipient, times in alerts.items():
            for earlier, later in itertools.pairwise(times):
                if later - earlier < ALERT_INTERVAL:
                    self.violate(
                        f"{where}: alerts to {recipient} {earlier} and {later}"
                    )


async def leadership_churn(ws, quick, profile):
    level = "quick" if quick else profile
    rooms, size, rounds, concurrency, budget = LEVELS[level]
    budget = _stack.allow(budget)
    labels = {
        "profile": level,
        "rooms": rooms,
        "members_per_room": size,
        "rounds": rounds,
        "concurrency": concurrency,
    }
    samples = defaultdict(list)
    churn = None

    def metrics():
        found = [
            metric(BENCHMARK, name, "ms", labels, _results.stats(values))
            for name, values in sorted(samples.items())
        ]
        if churn is not None:
            found += [
                metric(
                    BENCHMARK, f"churn_{name}", "count", labels, _results.stats([value])
                )
                for name, value in sorted(churn.counts.items())
            ]
        return found

    clock = RoomClock()
    names = layout(rooms, size)
    keys = Crew.accounts(*sorted({account for room in names for _, account in room}))
    try:
        async with FocusedServer(
            ws, keys, clock, connections=concurrency + 8, liveness={}, accounts=True
        ) as server:
            crew = Crew(FocusedApi(server.client), server, clock, keys)
            churn = Churn(crew, samples, names, concurrency)
            async with asyncio.timeout(budget):
                await crew.admin()  # Before any timer: earlier account CLIs reset them.
                await churn.populate()
                await churn.check("setup")
                for round_ in range(rounds):
                    await churn.round(round_)
                await churn.deaf_leaders()
                await churn.audit(await crew.admin())
    except (AssertionError, TimeoutError) as failure:
        detail = str(failure) or type(failure).__name__
        if isinstance(failure, TimeoutError):
            detail = f"NP-21 {level} did not finish within {budget}s"
        # A wrong answer seen before time ran out still counts as one.
        wrong = churn.violations if churn else ()
        raise BenchmarkFailure(detail, metrics(), wrong=wrong) from failure
    if churn.violations:
        raise BenchmarkFailure(
            f"{churn.counts['violations']} invariant violations: "
            + "; ".join(churn.violations),
            metrics(),
        )
    if churn.counts["deaf_leader_revocations"] != len(churn.rooms[::2]):
        raise BenchmarkFailure("NP-21: not every deaf leader was replaced", metrics())
    # The churn must have exercised the emergency deputy in every room and round:
    # chosen after the deputy's hold, replaced after its own, and logged as such.
    expected = rooms * rounds
    for name in (
        "emergency_created",
        "emergency_replaced",
        "flaps_stale",
        "flaps_fresh",
        "log_emergency_created",
        "log_emergency_replaced",
    ):
        if churn.counts[name] < expected:
            raise BenchmarkFailure(
                f"NP-21 {level}: {name} is {churn.counts[name]}, expected at least "
                f"{expected} ({rooms} rooms x {rounds} rounds)",
                metrics(),
            )
    for required in (
        "liveness_checks",
        "flags",
        "alerts",
        "acting_changes",
        "emergency_changes",
    ):
        if not churn.counts[required]:
            raise BenchmarkFailure(f"NP-21 {level} produced no {required}", metrics())
    return metrics()


LEADERSHIP_BENCHMARKS = {BENCHMARK: ("Leadership and liveness churn", leadership_churn)}
