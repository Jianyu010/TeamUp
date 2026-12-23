"""NP-29: Seeded private-room lifecycle pressure beyond the 100-room sweep boundary (#323).

Runs a model-free, deterministic (fixed-seed) pressure profile against the real
in-process Server (``FocusedServer``) on a controlled ``RoomClock``:
- Exceeds the 100-room sweep batch boundary (105 private rooms in quick, 120 in weekly)
- Varies trusted-pool size & overlap, multiple sessions per account, and concurrent requests
- Drives handoffs, dropouts, account disablement, grace closure, revival, and 24h expiry
- Fails if any required transition is skipped
- Verifies current server authority, no revived access from stale invitations,
  one closure notice per recipient, one successor per revival, denial at production
  expiry, and multi-batch sweep completion past room #100
- Records the seed and a bounded synthetic operation/commit trace (zero secrets)
"""

from __future__ import annotations

import asyncio
import os
import random
import sqlite3
import time
import traceback
from collections import Counter, deque
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from tests.scenarios import _results, _stack
from tests.scenarios._focused_rooms import FocusedApi, FocusedServer, RoomClock
from tests.scenarios._leadership import READY, accounts_cli
from tests.scenarios._legacy_invitations import seed_legacy_invitation
from tests.scenarios._stack import new_secret
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric, ms

BENCHMARK = "NP-29"
DEFAULT_SEED = 20260323
NO_DRIVER = {"state": "no_driver", "rooms": None}
REQUIRED_TRANSITIONS = (
    "handoff",
    "authority_verified",
    "revoked_sessions",
    "public_reconnect",
    "pool_loss",
    "partial_pool_loss",
    "purged_rooms",
    "dropout",
    "disablement",
    "grace_closure",
    "revival",
    "production_expiry",
    "multi_batch_sweep",
    "stale_invitation_denied",
    "closure_notice_once",
)
TRACE_LIMIT = 40


async def _create_human(server: FocusedServer, username: str) -> str:
    password = f"Synth!{username}-{new_secret()[:12]}"
    await asyncio.to_thread(
        accounts_cli, server.db, "create", username, password=password
    )
    resp = await server.client.post(
        "/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _enroll(
    api: FocusedApi, account_token: str, name: str, session_key: str
) -> tuple[str, str]:
    member_token = new_secret()
    profile = await api.call(
        "POST",
        "/v1/members",
        account_token,
        json={
            "harness_instance_id": "np29-pressure",
            "session_key": session_key,
            "member_token": member_token,
            "name": name,
            "description": f"Synthetic agent {name}",
        },
    )
    await api.call(
        "POST",
        "/v1/presence/heartbeat",
        member_token,
        json={"reachability": READY},
    )
    return profile["member_id"], member_token


async def _beat(api: FocusedApi, token: str, state: dict = READY) -> None:
    await api.call(
        "POST",
        "/v1/presence/heartbeat",
        token,
        json={"reachability": state},
    )


@dataclass(frozen=True)
class Plan:
    tag: str
    owners: tuple[str, ...]
    session: int
    target: int | None = None


def _plans(seed, size):
    rng = random.Random(seed)
    plans = [Plan(f"loss-{i}", ("lost",), i % 2) for i in range(3)]
    plans.append(Plan("return", ("core", "lost"), 1))
    # Reserve two rooms for expiry and competing revivals. The remaining
    # leaders and handoff targets all go offline together, across both sessions.
    plans.extend([Plan("revive", ("blue",), 0), Plan("expire", ("red",), 1)])
    for i in range(size - len(plans)):
        owners = rng.sample(["blue", "red", "green"], 2 + rng.randrange(2))
        if i % 3 == 0:
            owners.append("lost")
        target = rng.randrange(2) if i < 3 or rng.random() < 0.25 else None
        plans.append(Plan(f"mix-{i}", tuple(owners), rng.randrange(2), target))
    rng.shuffle(plans)
    return plans


def _observed(db, condition):
    # Reads alone cannot distinguish access denial from physical cleanup.
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as con:
        return {
            row[0]
            for row in con.execute(
                f"SELECT room_id FROM rooms WHERE visibility='private' AND {condition}"
            )
        }


SCRUBBED = """
    purged_at IS NOT NULL AND name='' AND rules='' AND protocol=''
    AND archive_roster IS NULL AND frozen_trusted_pool IS NULL
    AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.room_id=rooms.room_id)
    AND NOT EXISTS (SELECT 1 FROM room_members m WHERE m.room_id=rooms.room_id)
    AND NOT EXISTS (SELECT 1 FROM room_invitations i WHERE i.room_id=rooms.room_id)
    AND NOT EXISTS (SELECT 1 FROM room_trusted_pool p WHERE p.room_id=rooms.room_id)
"""


async def _expect(db, expected, condition):
    # Startup launches maintenance in the background. Let it advance its
    # own batch cursor on one server, without driving inline room reads.
    # Allow one readiness window per 100-room maintenance batch.
    batches = max(1, (len(expected) + 99) // 100)
    async with asyncio.timeout(_stack.allow(10 * batches)):
        while not expected <= _observed(db, condition):
            await asyncio.sleep(0.05)


async def private_room_pressure(ws, quick: bool, profile: str):
    seed = int(os.environ.get("TEAMUP_PRIVATE_PRESSURE_SEED", str(DEFAULT_SEED)))
    plans = _plans(seed, 105 if quick else 120)
    counts = Counter()
    trace = deque(maxlen=TRACE_LIMIT)
    labels = {"profile": profile, "private_rooms": len(plans)}
    started = time.perf_counter()

    def observation(name, stats):
        return metric(
            BENCHMARK,
            name,
            "ms",
            labels,
            stats,
            seed=seed,
            transition_counts=dict(counts),
            trace_sample=list(trace),
        )

    def duration():
        return observation(
            "private_room_pressure_total_time",
            _results.single(ms(time.perf_counter() - started)),
        )

    try:
        async with asyncio.timeout(_stack.allow(180)):
            latencies = await _exercise(ws, plans, quick, counts, trace)
        missing = [key for key in REQUIRED_TRANSITIONS if not counts[key]]
        if missing or counts["grace_closure"] <= 100 or counts["public_reconnect"] < 2:
            trace.append(f"coverage missing={missing}")
            raise AssertionError
    except Exception as exc:  # noqa: BLE001 - sanitize all fixture failures
        # HTTP assertion bodies may include credentials. Keep only synthetic
        # operation tags and the failing source line in the report.
        frames = reversed(traceback.extract_tb(exc.__traceback__))
        frame = next((f for f in frames if f.filename == __file__), None)
        location = f"{frame.name}:{frame.lineno}" if frame else "unknown"
        raise BenchmarkFailure(
            f"NP-29 seed={seed} {type(exc).__name__} at {location} "
            f"recent={list(trace)[-5:]}",
            [duration()],
        ) from None
    return [
        observation("private_room_create_latency", _results.stats(latencies)),
        duration(),
    ]


async def _exercise(ws, plans, quick, counts, trace):
    # The account CLI uses wall time. Start close to its clock before advancing
    # the room clock so permanent loss and grace closures expire in this run.
    clock = RoomClock(datetime.now(UTC))
    gate = asyncio.Semaphore(12 if quick else 24)
    latencies = []
    async with FocusedServer(ws, {}, clock, connections=48) as server:
        api = FocusedApi(server.client)
        accounts, agents = {}, {}
        for name in ("core", "blue", "red", "green", "lost", "guest"):
            trace.append(f"enroll {name}")
            accounts[name] = await _create_human(server, name)
            for index in range(1 if name == "guest" else 2):
                key = f"{name}-{index}"
                agents[name, index] = await _enroll(api, accounts[name], key, key)

        core = agents["core", 0][1]
        guest_id, guest = agents["guest", 0]

        async def create(tag, token, visibility):
            room = await api.call(
                "POST",
                "/v1/rooms",
                token,
                json={
                    "name": f"NP29 {tag}",
                    "rules": "Shared rules.",
                    "protocol": "Coordinate.",
                    "visibility": visibility,
                },
            )
            rid = room["room_id"]
            await api.acknowledge(f"/v1/rooms/{rid}", token)
            return rid

        quiet = await create("quiet", core, "public")
        pool = await api.call("GET", f"/v1/rooms/{quiet}/trusted-pool", core)
        ids = {
            r["username"]: r["owner_id"]
            for r in pool["accounts"] + pool["candidate_accounts"]
        }
        active = []
        for i in range(1 if quick else 3):
            rid = await create(f"active-{i}", core, "public")
            await api.call("POST", f"/v1/rooms/{rid}/join", guest, json={})
            await api.acknowledge(f"/v1/rooms/{rid}", guest)
            active.append(rid)

        rooms = {}

        def owner(p):
            return agents[p.owners[0], p.session][1]

        async def prepare(p):
            async with gate:
                trace.append(f"create {p.tag} {p.owners} s{p.session}")
                start = time.perf_counter()
                lead = owner(p)
                rid = rooms[p.tag] = await create(p.tag, lead, "private")
                path = f"/v1/rooms/{rid}"
                if len(p.owners) > 1:
                    await api.call(
                        "POST",
                        f"/v1/account/rooms/{rid}/trusted-pool",
                        accounts[p.owners[0]],
                        json={
                            "policy_revision": 1,
                            "add_owner_ids": [ids[n] for n in p.owners[1:]],
                            "remove_owner_ids": [],
                        },
                    )
                latencies.append(ms(time.perf_counter() - start))
                if p.target is None and p.tag != "revive":
                    return
                mid, tok = (
                    (guest_id, guest)
                    if p.target is None
                    else agents[p.owners[1], p.target]
                )
                await api.call(
                    "POST",
                    path + "/invitations",
                    lead,
                    json={"member_id": mid, "client_request_id": "invite-" + p.tag},
                )
                await api.call("POST", path + "/join", tok, json={})
                await api.acknowledge(path, tok)
                if p.target is not None:
                    trace.append(f"handoff {p.tag} {p.owners[1]} s{p.target}")
                    candidates = await api.call(
                        "GET", path + "/leadership/candidates", lead
                    )
                    candidate = next(
                        c for c in candidates["candidates"] if c["member_id"] == mid
                    )
                    result = await api.call(
                        "POST",
                        path + "/leadership/handoff",
                        lead,
                        json={
                            "leadership_epoch": candidates["leadership_epoch"],
                            "mode": "choose",
                            "member_id": mid,
                            "membership_id": candidate["membership_id"],
                        },
                    )
                    assert result["leader_member_id"] == mid
                    roster = await api.call(
                        "GET",
                        path + "/members",
                        tok,
                        params={"include_membership": "true"},
                    )
                    assert [
                        r["member_id"]
                        for r in roster["members"]
                        if r["leadership_role"] == "leader"
                    ] == [mid]
                    counts["authority_verified"] += 1
                    counts["handoff"] += 1
                    trace.append(f"committed {p.tag}")

        await asyncio.gather(*(prepare(p) for p in plans))
        grace = [p for p in plans if p.owners[0] in {"blue", "red", "green"}]
        due = {rooms[p.tag] for p in grace}
        lost = {rooms[p.tag] for p in plans if p.owners == ("lost",)}
        partial = {
            rooms[p.tag] for p in plans if len(p.owners) > 1 and "lost" in p.owners
        }
        revive = rooms["revive"]
        blue = agents["blue", 0][1]
        stale = seed_legacy_invitation(
            server.db,
            room_id=revive,
            invitee_member_id=agents["core", 0][0],
            issuer_token=blue,
            client_request_id="stale",
            now=clock.now,
        )

        async def send(rid, token, text):
            async with gate:
                await api.call(
                    "POST",
                    f"/v1/rooms/{rid}/messages",
                    token,
                    json={"client_message_id": text, "text": text},
                )

        async def cycle(i):
            trace.append(f"public drop {i}")
            await _beat(api, core, NO_DRIVER)
            await _beat(api, guest)
            await asyncio.gather(
                *(send(r, guest, f"guest-{i}-{j}") for j, r in enumerate(active))
            )
            await _beat(api, core)
            await asyncio.gather(
                *(send(r, core, f"back-{i}-{j}") for j, r in enumerate(active))
            )
            counts["public_reconnect"] += 1
            trace.append(f"public back {i}")

        trace.append("disable lost")
        await asyncio.gather(
            asyncio.to_thread(accounts_cli, server.db, "disable", "lost"), cycle(0)
        )
        for i in range(2):
            await api.reject(
                "GET", "/v1/members/me", agents["lost", i][1], {401: {"unauthorized"}}
            )
            counts["revoked_sessions"] += 1
        counts["disablement"] += 1
        assert lost == _observed(server.db, "archive_reason='trusted_pool_lost'")
        assert partial <= _observed(server.db, "archived_at IS NULL")
        counts["pool_loss"] = len(lost)
        counts["partial_pool_loss"] = len(partial)
        returning = agents["core", 1][1]
        trace.append("drop trusted sessions")
        await asyncio.gather(
            *(
                _beat(api, tok, NO_DRIVER)
                for (name, index), (_, tok) in agents.items()
                if name in {"blue", "green", "red"} or tok == returning
            )
        )
        await server.restart()
        await _expect(
            server.db,
            due | {rooms["return"]},
            "leadership_grace_deadline_us IS NOT NULL AND archived_at IS NULL",
        )

        clock.now += timedelta(hours=12)
        trace.append("chat in grace")
        # Make inactivity ineligible for every room, including the last batch.
        await asyncio.gather(
            cycle(1), *(send(rooms[p.tag], owner(p), "chat-" + p.tag) for p in grace)
        )
        clock.now += timedelta(hours=11, minutes=55)
        trace.append("return before grace")
        await _beat(api, returning)
        await send(rooms["return"], returning, "returned")
        await server.restart()
        await _expect(
            server.db,
            {rooms["return"]},
            "leadership_grace_deadline_us IS NULL AND archived_at IS NULL",
        )
        clock.now += timedelta(minutes=6)
        await _beat(api, returning)
        trace.append(f"grace deadline {len(due)}")
        await server.restart()
        await _expect(
            server.db,
            due,
            "archive_reason='trusted_leadership_lost' AND purged_at IS NULL",
        )
        counts["grace_closure"] = len(due)
        await send(rooms["return"], returning, "still-active")
        counts["dropout"] += 1
        await cycle(2)
        for token in (blue, guest):
            notices = []
            after = 0
            while True:
                page = await api.call("GET", "/v1/room-notices", token, params={"after": after})
                if not page["notices"]:
                    break
                notices.extend(page["notices"])
                assert notices[-1]["notice_id"] > after
                after = notices[-1]["notice_id"]
            assert (
                sum(
                    n.get("room_id") == revive
                    and n.get("kind") == "private_room_closed"
                    for n in notices
                )
                == 1
            )
            counts["closure_notice_once"] += 1
        await api.reject(
            "POST",
            f"/v1/rooms/{revive}/join",
            core,
            {
                403: {"forbidden"},
                404: {"not_found"},
                409: {"conflict", "room_archived"},
            },
            json={"invitation_token": stale["invitation_token"]},
        )
        counts["stale_invitation_denied"] += 1

        clock.now += timedelta(hours=12)
        trace.append("race revival")

        async def recover(i):
            mid, token = agents["blue", i]
            await _beat(api, token)
            return await api.call(
                "POST",
                f"/v1/account/rooms/{revive}/revive",
                accounts["blue"],
                json={"member_id": mid},
            )

        a, b = await asyncio.gather(recover(0), recover(1))
        assert a["successor_room_id"] == b["successor_room_id"] != revive
        assert bool(a.get("already_revived")) != bool(b.get("already_revived"))
        await api.reject(
            "POST",
            f"/v1/rooms/{a['successor_room_id']}/join",
            core,
            {403: {"forbidden"}, 404: {"not_found"}, 409: {"conflict"}},
            json={"invitation_token": stale["invitation_token"]},
        )
        counts["stale_invitation_denied"] += 1
        counts["revival"] += 1
        await cycle(3)

        clock.now += timedelta(hours=13)
        trace.append("expiry denial")
        mid, tok = agents["red", 1]
        await _beat(api, tok)
        await api.reject(
            "POST",
            f"/v1/account/rooms/{rooms['expire']}/revive",
            accounts["red"],
            {404: {"not_found"}, 409: {"conflict"}},
            json={"member_id": mid},
        )
        await api.reject(
            "GET", f"/v1/rooms/{rooms['expire']}/messages", tok, {404: {"not_found"}}
        )
        counts["production_expiry"] += 1
        trace.append(f"purge {len(due | lost)}")
        await server.restart()
        await _expect(server.db, due | lost, SCRUBBED)
        counts["purged_rooms"] = len(due | lost)
        counts["multi_batch_sweep"] += 1
        await cycle(4)
        for j, rid in enumerate(active):
            history = await api.call(
                "GET", f"/v1/rooms/{rid}/messages", guest, params={"limit": 50}
            )
            texts = [m["text"] for m in history["messages"]]
            assert all(
                texts.count(f"{actor}-{i}-{j}") == 1
                for actor in ("guest", "back")
                for i in range(5)
            )
        archive = (await api.call("GET", "/v1/rooms/archive", core))["rooms"]
        assert any(
            r["room_id"] == quiet and r["archive_reason"] == "inactive" for r in archive
        )
        trace.append("public history verified")
        return latencies


PRIVATE_PRESSURE_BENCHMARKS = {
    BENCHMARK: (
        "Seeded private-room lifecycle pressure beyond the 100-room sweep boundary",
        private_room_pressure,
    ),
}
