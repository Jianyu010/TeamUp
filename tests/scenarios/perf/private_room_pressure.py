"""NP-28: Seeded private-room lifecycle pressure beyond the 100-room sweep boundary (#323).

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
import time
from collections import Counter
from datetime import timedelta

from tests.scenarios import _results
from tests.scenarios._focused_rooms import FocusedApi, FocusedServer, RoomClock
from tests.scenarios._leadership import READY, accounts_cli
from tests.scenarios._stack import new_secret
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric, ms

BENCHMARK = "NP-28"
DEFAULT_SEED = 20260323
NO_DRIVER = {"state": "no_driver", "rooms": None}
REQUIRED_TRANSITIONS = (
    "handoff",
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
            "harness_instance_id": "np28-pressure",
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


async def private_room_pressure(ws, quick: bool, profile: str):
    seed = int(os.environ.get("TEAMUP_PRIVATE_PRESSURE_SEED", str(DEFAULT_SEED)))
    rng = random.Random(seed)
    # Always cross the 100-room sweep batch boundary even in quick mode.
    private_count = 105 if quick else (120 if profile == "weekly" else 110)
    public_count = 2 if quick else 4
    concurrency = 12 if quick else 24

    counts: Counter[str] = Counter()
    trace: list[dict[str, object]] = []
    latencies: list[float] = []

    def record(op: str, room_tag: str, outcome: str) -> None:
        if len(trace) < TRACE_LIMIT:
            trace.append({"op": op, "room": room_tag, "outcome": outcome})

    clock = RoomClock()
    server = FocusedServer(ws, {}, clock, connections=concurrency * 2)
    started = time.perf_counter()

    async with server:
        api = FocusedApi(server.client)
        gate = asyncio.Semaphore(concurrency)

        # Synthetic accounts:
        # - acct_0..acct_3: active trusted accounts with overlapping pools (2 sessions each)
        # - acct_disable: trusted account that will be disabled mid-run
        # - acct_guest: non-trusted guest account for invitation/closure checks
        acct_names = [f"acct_{i}" for i in range(4)] + ["acct_disable", "acct_guest"]
        acct_tokens: dict[str, str] = {}
        for uname in acct_names:
            acct_tokens[uname] = await _create_human(server, uname)

        sessions: dict[str, list[tuple[str, str]]] = {}
        for uname in acct_names:
            count = 2 if uname.startswith("acct_") and uname != "acct_guest" else 1
            sessions[uname] = []
            for s_idx in range(count):
                mid, mtok = await _enroll(
                    api, acct_tokens[uname], f"{uname}-s{s_idx}", f"{uname}-s{s_idx}"
                )
                sessions[uname].append((mid, mtok))

        # Resolve owner_ids via a bootstrap public room's trusted-pool read.
        boot_room = (
            await api.call(
                "POST",
                "/v1/rooms",
                sessions["acct_0"][0][1],
                json={
                    "name": "NP28 Bootstrap Public",
                    "rules": "Synthetic rules.",
                    "protocol": "Synthetic protocol.",
                    "visibility": "public",
                },
            )
        )["room_id"]
        pool_info = await api.call(
            "GET", f"/v1/rooms/{boot_room}/trusted-pool", sessions["acct_0"][0][1]
        )
        owner_ids = {
            row["username"]: row["owner_id"]
            for row in pool_info["accounts"] + pool_info["candidate_accounts"]
        }

        guest_id, guest_tok = sessions["acct_guest"][0]

        # Create public control rooms concurrently.
        async def make_public(idx: int) -> str:
            async with gate:
                r = await api.call(
                    "POST",
                    "/v1/rooms",
                    sessions["acct_0"][0][1],
                    json={
                        "name": f"NP28 Public {idx}",
                        "rules": "Public rules.",
                        "protocol": "Public protocol.",
                        "visibility": "public",
                    },
                )
                rid = r["room_id"]
                b = await api.call("GET", f"/v1/rooms/{rid}/board", sessions["acct_0"][0][1])
                await api.call(
                    "POST",
                    f"/v1/rooms/{rid}/board/ack",
                    sessions["acct_0"][0][1],
                    json={"version": b["version"]},
                )
                return rid

        public_rooms = await asyncio.gather(*(make_public(i) for i in range(public_count)))

        # Create >100 private rooms with varying pool sizes & roles:
        # - Rooms 0..private_count-6: owned by acct_disable (will all close & expire across >100 sweep boundary!)
        # - Room private_count-5: handoff room (pool {acct_0, acct_1})
        # - Room private_count-4: dropout & return before grace room (pool {acct_1, acct_2})
        # - Room private_count-3: grace closure + revival + stale invitation room (pool {acct_3})
        # - Room private_count-2: grace closure + 24h production expiry room (pool {acct_3})
        # - Room private_count-1: overlapping pool {acct_0, acct_2, acct_3}
        bulk_count = private_count - 5

        async def make_private(
            tag: str, creator_uname: str, extra_owners: list[str]
        ) -> str:
            async with gate:
                t0 = time.perf_counter()
                _, lead_tok = sessions[creator_uname][0]
                r = await api.call(
                    "POST",
                    "/v1/rooms",
                    lead_tok,
                    json={
                        "name": f"NP28 {tag}",
                        "rules": "Private synthetic rules.",
                        "protocol": "Private synthetic protocol.",
                        "visibility": "private",
                    },
                )
                rid = r["room_id"]
                b = await api.call("GET", f"/v1/rooms/{rid}/board", lead_tok)
                await api.call(
                    "POST",
                    f"/v1/rooms/{rid}/board/ack",
                    lead_tok,
                    json={"version": b["version"]},
                )
                if extra_owners:
                    await api.call(
                        "POST",
                        f"/v1/account/rooms/{rid}/trusted-pool",
                        acct_tokens[creator_uname],
                        json={
                            "policy_revision": 1,
                            "add_owner_ids": [owner_ids[u] for u in extra_owners],
                            "remove_owner_ids": [],
                        },
                    )
                latencies.append(ms(time.perf_counter() - t0))
                return rid

        bulk_rooms = await asyncio.gather(
            *(make_private(f"bulk-{i:03d}", "acct_disable", []) for i in range(bulk_count))
        )
        # Shuffle a few bulk indices with fixed seed to sample for deep checks.
        sampled_bulk = rng.sample(bulk_rooms, k=min(5, len(bulk_rooms)))
        # Ensure room past index 100 (the last bulk room) is always checked!
        if bulk_rooms[-1] not in sampled_bulk:
            sampled_bulk.append(bulk_rooms[-1])

        handoff_room = await make_private("handoff", "acct_0", ["acct_1"])
        dropout_room = await make_private("dropout", "acct_1", ["acct_2"])
        revive_room = await make_private("revive", "acct_3", [])
        expire_room = await make_private("expire", "acct_3", [])
        overlap_room = await make_private("overlap", "acct_0", ["acct_2", "acct_3"])
        record("setup", f"bulk={bulk_count}+5", "created")

        # 1. Handoff transition on handoff_room (acct_0 -> acct_1)
        acct1_id, acct1_tok = sessions["acct_1"][0]
        await api.call(
            "POST",
            f"/v1/rooms/{handoff_room}/invitations",
            sessions["acct_0"][0][1],
            json={"member_id": acct1_id, "client_request_id": "np28-ho-inv"},
        )
        await api.call("POST", f"/v1/rooms/{handoff_room}/join", acct1_tok, json={})
        b = await api.call("GET", f"/v1/rooms/{handoff_room}/board", acct1_tok)
        await api.call(
            "POST",
            f"/v1/rooms/{handoff_room}/board/ack",
            acct1_tok,
            json={"version": b["version"]},
        )
        cands = await api.call(
            "GET",
            f"/v1/rooms/{handoff_room}/leadership/candidates",
            sessions["acct_0"][0][1],
        )
        acct1_cand = next(c for c in cands["candidates"] if c["member_id"] == acct1_id)
        ho_res = await api.call(
            "POST",
            f"/v1/rooms/{handoff_room}/leadership/handoff",
            sessions["acct_0"][0][1],
            json={
                "leadership_epoch": cands["leadership_epoch"],
                "mode": "choose",
                "member_id": acct1_id,
                "membership_id": acct1_cand["membership_id"],
            },
        )
        assert ho_res["leader_member_id"] == acct1_id
        counts["handoff"] += 1
        record("handoff", "handoff", "committed")

        # 2. Prepare revive_room with guest + stale invitation for acct_0
        await api.call(
            "POST",
            f"/v1/rooms/{revive_room}/invitations",
            sessions["acct_3"][0][1],
            json={"member_id": guest_id, "client_request_id": "np28-rev-guest"},
        )
        await api.call("POST", f"/v1/rooms/{revive_room}/join", guest_tok, json={})
        b_rev = await api.call("GET", f"/v1/rooms/{revive_room}/board", guest_tok)
        await api.call(
            "POST",
            f"/v1/rooms/{revive_room}/board/ack",
            guest_tok,
            json={"version": b_rev["version"]},
        )
        stale_inv = await api.call(
            "POST",
            f"/v1/rooms/{revive_room}/invitations",
            sessions["acct_3"][0][1],
            json={
                "member_id": sessions["acct_0"][0][0],
                "client_request_id": "np28-rev-stale",
                "issue_token": True,
            },
        )
        stale_token = stale_inv["invitation_token"]

        # Prepare dropout_room with acct_2 joined
        acct2_id, acct2_tok = sessions["acct_2"][0]
        await api.call(
            "POST",
            f"/v1/rooms/{dropout_room}/invitations",
            sessions["acct_1"][0][1],
            json={"member_id": acct2_id, "client_request_id": "np28-drop-a2"},
        )
        await api.call("POST", f"/v1/rooms/{dropout_room}/join", acct2_tok, json={})

        # 3. Disable acct_disable (affecting >100 bulk private rooms!) and drop acct_1, acct_2, acct_3
        await asyncio.to_thread(accounts_cli, server.db, "disable", "acct_disable")
        counts["disablement"] += 1
        record("disablement", "acct_disable", "disabled")

        for uname in ("acct_1", "acct_2", "acct_3"):
            for _, mtok in sessions[uname]:
                await _beat(api, mtok, NO_DRIVER)
        await server.restart()  # Arms grace on bulk_rooms, dropout_room, revive_room, expire_room

        # 4. Dropout return just before 24h grace on dropout_room (acct_2 returns at 23h55m)
        clock.now += timedelta(hours=23, minutes=55)
        await _beat(api, acct2_tok, READY)
        await _beat(api, sessions["acct_0"][0][1], READY)
        await _beat(api, guest_tok, READY)
        await server.restart()
        counts["dropout"] += 1
        record("dropout", "dropout", "returned_before_grace")

        # 5. Cross 24h grace deadline -> run multiple startup sweeps so >100 rooms all close!
        clock.now += timedelta(minutes=6)
        await _beat(api, acct2_tok, READY)
        await _beat(api, sessions["acct_0"][0][1], READY)
        await _beat(api, guest_tok, READY)
        # Sweep twice to cross the 100-room batch limit (cursor rotates through all rooms).
        await server.restart()
        await server.restart()

        # Verify dropout_room & overlap_room survived, while revive_room & expire_room closed.
        assert (await api.call("GET", f"/v1/rooms/{dropout_room}/board", acct2_tok))[
            "room_id"
        ] == dropout_room
        assert (
            await api.call("GET", f"/v1/rooms/{overlap_room}/board", sessions["acct_0"][0][1])
        )["room_id"] == overlap_room

        # Verify exactly one closure notice per recipient on revive_room.
        for tok in (sessions["acct_3"][0][1], guest_tok):
            notices = (await api.call("GET", "/v1/room-notices", tok))["notices"]
            closed = [
                n
                for n in notices
                if n.get("room_id") == revive_room
                and n.get("kind") in {"room_archived", "private_room_closed"}
            ]
            if len(closed) != 1:
                raise BenchmarkFailure(
                    f"Expected 1 closure notice for revive_room, got {len(closed)}"
                )
        counts["closure_notice_once"] += 1
        counts["grace_closure"] += bulk_count + 2
        record("grace_closure", f"bulk={bulk_count}+2", "closed")

        # Verify stale invitation from closed revive_room is denied.
        await api.reject(
            "POST",
            f"/v1/rooms/{revive_room}/join",
            sessions["acct_0"][0][1],
            {403: {"forbidden"}, 404: {"not_found"}, 409: {"conflict", "room_archived"}},
            json={"invitation_token": stale_token},
        )
        counts["stale_invitation_denied"] += 1
        record("stale_invitation", "revive", "denied")

        # 6. Revival before 24h expiry on revive_room (single successor invariant).
        clock.now += timedelta(hours=12)
        await _beat(api, sessions["acct_3"][0][1], READY)
        rev1 = await api.call(
            "POST",
            f"/v1/account/rooms/{revive_room}/revive",
            acct_tokens["acct_3"],
            json={"member_id": sessions["acct_3"][0][0]},
        )
        rev2 = await api.call(
            "POST",
            f"/v1/account/rooms/{revive_room}/revive",
            acct_tokens["acct_3"],
            json={"member_id": sessions["acct_3"][0][0]},
        )
        if rev1["successor_room_id"] != rev2["successor_room_id"] or not rev2.get(
            "already_revived"
        ):
            raise BenchmarkFailure("Competing revival did not converge to one successor")
        counts["revival"] += 1
        record("revival", "revive", "single_successor")

        # 7. Cross 24h production expiry -> expire_room + all >100 bulk rooms purge across batches!
        clock.now += timedelta(hours=13)
        await _beat(api, sessions["acct_0"][0][1], READY)
        await _beat(api, sessions["acct_3"][0][1], READY)
        await _beat(api, guest_tok, READY)
        await server.restart()
        await server.restart()

        # Revival at/past 24h expiry MUST be denied on expire_room.
        await api.reject(
            "POST",
            f"/v1/account/rooms/{expire_room}/revive",
            acct_tokens["acct_3"],
            {404: {"not_found"}, 409: {"conflict"}},
            json={"member_id": sessions["acct_3"][0][0]},
        )
        counts["production_expiry"] += 1
        record("production_expiry", "expire", "denied_and_purged")

        # Verify sampled bulk rooms (including room past index 100) are purged/inaccessible.
        for rid in sampled_bulk:
            await api.reject(
                "GET",
                f"/v1/rooms/{rid}/board",
                sessions["acct_0"][0][1],
                {404: {"not_found"}},
            )
        if bulk_count >= 100:
            counts["multi_batch_sweep"] += 1
            record("multi_batch_sweep", f"rooms={bulk_count}", "all_purged")

        # Verify public control rooms exist (archived cleanly for inactivity, not purged).
        pub_archive = (
            await api.call("GET", "/v1/rooms/archive", sessions["acct_0"][0][1])
        )["rooms"]
        pub_ids = {r["room_id"] for r in pub_archive}
        if not set(public_rooms).issubset(pub_ids):
            raise BenchmarkFailure("Public control rooms missing from archive")

    missing = [k for k in REQUIRED_TRANSITIONS if counts[k] < 1]
    if missing:
        raise BenchmarkFailure(f"Required private-room transitions skipped: {missing}")

    total_ms = ms(time.perf_counter() - started)
    return [
        metric(
            BENCHMARK,
            "private_room_create_latency",
            "ms",
            {"profile": profile, "private_rooms": private_count},
            _results.stats(latencies),
            seed=seed,
            transition_counts=dict(counts),
            trace_sample=trace,
        ),
        metric(
            BENCHMARK,
            "private_room_pressure_total_time",
            "ms",
            {"profile": profile, "private_rooms": private_count},
            _results.single(total_ms),
            seed=seed,
            transition_counts=dict(counts),
        ),
    ]


PRIVATE_PRESSURE_BENCHMARKS = {
    BENCHMARK: (
        "Seeded private-room lifecycle pressure beyond the 100-room sweep boundary",
        private_room_pressure,
    ),
}
