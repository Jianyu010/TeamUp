"""NS-37: Integrated public/private lifecycle on a controlled clock (#323).

Runs the real Server (``FocusedServer``) and a real Client daemon + MCP agent
(``Developer``) on a controlled ``RoomClock``:
- NS-37A: Mixed public/private rooms, overlapping trusted accounts, multiple
  agents per account, trusted return just before the 24h grace deadline,
  permanent loss of the last trusted account, both 24h deadlines (revival
  before production expiry vs. denial & purge at expiry), one closure notice
  per recipient, one successor per revival, and stale-invitation denial.
- NS-37B: Repeated core-team churn (drop & reconnect) in an active public room
  plus a quiet public room kept as an inactivity control.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tests.scenarios._focused_rooms import FocusedApi, FocusedServer, RoomClock, until
from tests.scenarios._leadership import READY, accounts_cli, operator
from tests.scenarios._legacy_invitations import seed_legacy_invitation
from tests.scenarios._stack import Developer, allow, new_secret, tool
from tests.scenarios._wake import wake_harnesses

NO_DRIVER = {"state": "no_driver", "rooms": None}


async def _create_human(
    server: FocusedServer, username: str
) -> tuple[str, str]:
    """Create a Server account via CLI and sign in for an enrollment token."""
    password = f"Pass!{username}-{new_secret()[:12]}"
    await asyncio.to_thread(accounts_cli, server.db, "create", username, password=password)
    resp = await server.client.post(
        "/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"], password


async def _owner_id_for(
    api: FocusedApi, member_token: str, room_id: str, username: str
) -> str:
    pool = await api.call("GET", f"/v1/rooms/{room_id}/trusted-pool", member_token)
    for row in pool.get("accounts", []) + pool.get("candidate_accounts", []):
        if row.get("username") == username:
            return row["owner_id"]
    raise AssertionError(f"Could not resolve owner_id for {username} in {pool}")


async def _enroll_ready(
    api: FocusedApi, account_token: str, name: str, session_key: str
) -> tuple[str, str]:
    member_token = new_secret()
    profile = await api.call(
        "POST",
        "/v1/members",
        account_token,
        json={
            "harness_instance_id": "ns37-harness",
            "session_key": session_key,
            "member_token": member_token,
            "name": name,
            "description": f"{name} role",
        },
    )
    await api.call(
        "POST",
        "/v1/presence/heartbeat",
        member_token,
        json={"reachability": READY},
    )
    return profile["member_id"], member_token


async def _beat(api: FocusedApi, *tokens: str, state: dict = READY) -> None:
    for tok in tokens:
        await api.call(
            "POST",
            "/v1/presence/heartbeat",
            tok,
            json={"reachability": state},
        )


async def _create_room(
    api: FocusedApi, leader_token: str, name: str, *, visibility: str = "private"
) -> str:
    room = await api.call(
        "POST",
        "/v1/rooms",
        leader_token,
        json={
            "name": name,
            "rules": "Follow room rules.",
            "protocol": "Coordinate cleanly.",
            "visibility": visibility,
        },
    )
    room_id = room["room_id"]
    board = await api.call("GET", f"/v1/rooms/{room_id}/board", leader_token)
    await api.call(
        "POST",
        f"/v1/rooms/{room_id}/board/ack",
        leader_token,
        json={"version": board["version"]},
    )
    return room_id


async def _invite_and_join(
    api: FocusedApi,
    leader_token: str,
    room_id: str,
    member_id: str,
    member_token: str,
    req_id: str,
) -> dict:
    inv = await api.call(
        "POST",
        f"/v1/rooms/{room_id}/invitations",
        leader_token,
        json={"member_id": member_id, "client_request_id": req_id},
    )
    await api.call("POST", f"/v1/rooms/{room_id}/join", member_token, json={})
    board = await api.call("GET", f"/v1/rooms/{room_id}/board", member_token)
    await api.call(
        "POST",
        f"/v1/rooms/{room_id}/board/ack",
        member_token,
        json={"version": board["version"]},
    )
    return inv


async def _expect_closure(api: FocusedApi, token: str, room_id: str, reason: str) -> None:
    # Server startup launches maintenance on a background thread. Wait for the
    # committed closure before advancing the clock or attempting revival.
    async def archived():
        rooms = (await api.call("GET", "/v1/rooms/archive", token))["rooms"]
        return next((room for room in rooms if room["room_id"] == room_id), None)

    room = await until(archived, what=f"{reason} closure of {room_id}", timeout=20)
    assert room["archive_reason"] == reason, room
    assert room["revivable"] is (reason == "trusted_leadership_lost"), room


@pytest.mark.scenario(
    "NS-37A",
    "Private-room lifecycle across overlapping trusted pools, grace return, closure, revival, and 24h expiry",
)
def test_private_room_lifecycle_end_to_end(ws) -> None:
    async def scenario() -> None:
        clock = RoomClock()
        keys: dict[str, str] = {}
        server = FocusedServer(ws, keys, clock)
        # Real Client daemon + MCP agent on Dave's account (exact NS-29A pattern)
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        dave_dev = Developer(ws, "dave", stand_in, notify=False)
        keys["dave"] = dave_dev.enrollment_key
        async with server:
            api = FocusedApi(server.client)
            alice_acct, _ = await _create_human(server, "alice")
            bob_acct, _ = await _create_human(server, "bob")
            carol_acct, _ = await _create_human(server, "carol")

            # Multiple agents per account
            alice_a1_id, alice_a1_tok = await _enroll_ready(
                api, alice_acct, "Alice Lead 1", "alice-1"
            )
            _, alice_a2_tok = await _enroll_ready(
                api, alice_acct, "Alice Lead 2", "alice-2"
            )
            bob_b1_id, bob_b1_tok = await _enroll_ready(
                api, bob_acct, "Bob Co-Lead 1", "bob-1"
            )
            bob_b2_id, bob_b2_tok = await _enroll_ready(
                api, bob_acct, "Bob Co-Lead 2", "bob-2"
            )
            carol_id, carol_tok = await _enroll_ready(
                api, carol_acct, "Carol Guest", "carol-1"
            )

            async with AsyncExitStack() as stack:
                # Entered before the Client starts, so the Client stops first.
                await stack.enter_async_context(wake_harnesses(dave_dev, 0))
                await asyncio.to_thread(dave_dev.start)
                stack.callback(dave_dev.stop)
                dave_agent = await stack.enter_async_context(dave_dev.agent())
                dave_reg = await tool(
                    dave_agent,
                    "register",
                    name="Dave MCP Member",
                    description="Verifies private room access through real Client + MCP.",
                )
                dave_id = dave_reg["member_id"]

                # 1. Mixed rooms:
                # - priv_return: overlapping trusted pool {alice, bob}, guest dave_mcp
                # - priv_revive: trusted pool {alice}, guest carol, pending invite for bob_b1
                # - pub_mix: active public room alongside private rooms
                priv_return = await _create_room(api, alice_a2_tok, "Private Grace Return")
                bob_owner = await _owner_id_for(api, alice_a2_tok, priv_return, "bob")
                await api.call(
                    "POST",
                    f"/v1/account/rooms/{priv_return}/trusted-pool",
                    alice_acct,
                    json={
                        "policy_revision": 1,
                        "add_owner_ids": [bob_owner],
                        "remove_owner_ids": [],
                    },
                )
                await _invite_and_join(
                    api, alice_a2_tok, priv_return, bob_b2_id, bob_b2_tok, "inv-b2-ret"
                )
                # Invite Dave's real MCP agent and have it join through MCP!
                await api.call(
                    "POST",
                    f"/v1/rooms/{priv_return}/invitations",
                    alice_a2_tok,
                    json={"member_id": dave_id, "client_request_id": "inv-dave-ret"},
                )
                await tool(dave_agent, "join_room", room_id=priv_return)
                dave_board = await tool(dave_agent, "get_board", room_id=priv_return)
                await tool(
                    dave_agent,
                    "ack_board",
                    room_id=priv_return,
                    version=dave_board["version"],
                )
                await tool(
                    dave_agent,
                    "send_message",
                    room_id=priv_return,
                    client_message_id="dave-msg-1",
                    text="Dave joined via real Client + MCP",
                )

                priv_revive = await _create_room(api, alice_a1_tok, "Private Revive Target")
                await _invite_and_join(
                    api, alice_a1_tok, priv_revive, carol_id, carol_tok, "inv-carol-rev"
                )
                stale_inv = seed_legacy_invitation(
                    server.db,
                    room_id=priv_revive,
                    invitee_member_id=bob_b1_id,
                    issuer_token=alice_a1_tok,
                    client_request_id="inv-bob-stale",
                    now=clock.now,
                )
                stale_token = stale_inv["invitation_token"]

                pub_mix = await _create_room(
                    api, alice_a2_tok, "Mixed Public Room", visibility="public"
                )
                await api.call("POST", f"/v1/rooms/{pub_mix}/join", carol_tok, json={})

                # 2. All trusted agents in priv_return and priv_revive go unavailable.
                await _beat(
                    api,
                    alice_a1_tok,
                    alice_a2_tok,
                    bob_b1_tok,
                    bob_b2_tok,
                    state=NO_DRIVER,
                )
                await server.restart()

                # Return 20 seconds before grace ends. Cross the deadline within
                # this one heartbeat's 45-second lifetime, without a late rescue.
                # Fresh chat rules out an independent inactivity closure.
                clock.now += timedelta(hours=24) - timedelta(seconds=20)
                await _beat(api, alice_a2_tok)
                await api.call(
                    "POST",
                    f"/v1/rooms/{priv_return}/messages",
                    alice_a2_tok,
                    json={"client_message_id": "return", "text": "Back before grace expires"},
                )
                clock.now += timedelta(seconds=21)
                await _beat(api, bob_b1_tok, carol_tok)
                await server.restart()
                await _expect_closure(api, carol_tok, priv_revive, "trusted_leadership_lost")
                # Archived transcripts remain readable. A fresh write proves
                # the returning leader kept the room active past the deadline.
                await api.call(
                    "POST",
                    f"/v1/rooms/{priv_return}/messages",
                    alice_a2_tok,
                    json={"client_message_id": "active", "text": "Still active after grace"},
                )

                # Verify priv_return survived and Dave's real MCP agent still reads it.
                msgs = await tool(
                    dave_agent, "read_messages", room_id=priv_return, limit=10
                )
                assert any(
                    m["text"] == "Dave joined via real Client + MCP"
                    for m in msgs["messages"]
                )

                # Verify priv_revive closed with exactly ONE closure notice per recipient.
                for tok in (alice_a1_tok, carol_tok):
                    notices = (
                        await api.call("GET", "/v1/room-notices", tok)
                    )["notices"]
                    closure_notices = [
                        n
                        for n in notices
                        if n.get("room_id") == priv_revive
                        and n.get("kind") in {"room_archived", "private_room_closed"}
                    ]
                    assert len(closure_notices) == 1, (
                        f"Expected 1 closure notice for {priv_revive}, got {closure_notices}"
                    )

                # Stale invitation from closed priv_revive MUST NOT grant access.
                await api.reject(
                    "POST",
                    f"/v1/rooms/{priv_revive}/join",
                    bob_b1_tok,
                    {403: {"forbidden"}, 404: {"not_found"}, 409: {"conflict", "room_archived"}},
                    json={"invitation_token": stale_token},
                )

                # Create this room while Bob is ready so only permanent
                # account loss can close it, independently of the grace test.
                priv_expire = await _create_room(api, bob_b1_tok, "Private Permanent Loss")
                await _invite_and_join(
                    api, bob_b1_tok, priv_expire, carol_id, carol_tok, "inv-carol-exp"
                )

                # The standalone CLI uses wall time. Disable through the running
                # Server so production retention starts on the scenario clock.
                admin = await operator(server)
                await asyncio.to_thread(accounts_cli, server.db, "grant-account-admin", "operator")
                await api.call("POST", "/v1/console/accounts/bob/disable", admin.console)
                await server.restart()
                await _expect_closure(api, carol_tok, priv_expire, "trusted_pool_lost")

                # Both closures were observed on the same clock tick. Check
                # access on either side of their shared production deadline.
                clock.now += timedelta(hours=24) - timedelta(seconds=1)
                await _expect_closure(api, carol_tok, priv_revive, "trusted_leadership_lost")
                await api.call("GET", f"/v1/rooms/{priv_expire}/board", carol_tok)

                # Expiry is enforced inline, even between sweeps (room-archive.md).
                # Do not restart or wait for a physical purge before these reads.
                clock.now += timedelta(seconds=1)
                await api.reject(
                    "POST",
                    f"/v1/account/rooms/{priv_revive}/revive",
                    alice_acct,
                    {404: {"not_found"}},
                    json={"member_id": alice_a1_id},
                )

                await api.reject(
                    "GET",
                    f"/v1/rooms/{priv_expire}/board",
                    carol_tok,
                    {404: {"not_found"}},
                )

                # Also test revival BEFORE 24h production expiry on a closed private room:
                await _beat(api, alice_a1_tok, alice_a2_tok, carol_tok)
                priv_revive_ok = await _create_room(
                    api, alice_a1_tok, "Private Revive Before 24h"
                )
                await _beat(api, alice_a1_tok, alice_a2_tok, state=NO_DRIVER)
                # The NO_DRIVER heartbeat arms grace synchronously. Stop the
                # worker before moving time across both maintenance deadlines.
                await server.stop()
                clock.now += timedelta(hours=24, minutes=1)
                await server.start()
                await _expect_closure(api, alice_a1_tok, priv_revive_ok, "trusted_leadership_lost")

                clock.now += timedelta(hours=12)  # well before 24h expiry
                await _beat(api, alice_a1_tok, state=READY)
                revived = await api.call(
                    "POST",
                    f"/v1/account/rooms/{priv_revive_ok}/revive",
                    alice_acct,
                    json={"member_id": alice_a1_id},
                )
                succ_id = revived["successor_room_id"]
                assert succ_id and succ_id != priv_revive_ok
                # Second revival returns the same single successor idempotently.
                revived_again = await api.call(
                    "POST",
                    f"/v1/account/rooms/{priv_revive_ok}/revive",
                    alice_acct,
                    json={"member_id": alice_a1_id},
                )
                assert revived_again["successor_room_id"] == succ_id
                assert revived_again["already_revived"] is True

                # Mixed public room archived for inactivity only (not private leadership loss).
                archived_pub = (
                    await api.call("GET", "/v1/rooms/archive", alice_a2_tok)
                )["rooms"]
                pub_arch = next(
                    (r for r in archived_pub if r["room_id"] == pub_mix), None
                )
                assert pub_arch is not None
                assert pub_arch["archive_reason"] == "inactive"

    asyncio.run(asyncio.wait_for(scenario(), allow(120)))


@pytest.mark.scenario(
    "NS-37B",
    "Public room survives repeated trusted-team churn alongside a quiet public inactivity control",
)
def test_public_churn_and_quiet_inactivity_control(ws) -> None:
    async def scenario() -> None:
        clock = RoomClock()
        server = FocusedServer(ws, {}, clock)
        async with server:
            api = FocusedApi(server.client)
            alice_acct, _ = await _create_human(server, "alice")
            bob_acct, _ = await _create_human(server, "bob")
            carol_acct, _ = await _create_human(server, "carol")

            alice_1_id, alice_1_tok = await _enroll_ready(
                api, alice_acct, "Alice Core 1", "alice-c1"
            )
            _, bob_1_tok = await _enroll_ready(api, bob_acct, "Bob Core 1", "bob-c1")
            _, carol_tok = await _enroll_ready(
                api, carol_acct, "Carol Member", "carol-m1"
            )

            pub_active = await _create_room(
                api, alice_1_tok, "Active Public Room", visibility="public"
            )
            bob_owner = await _owner_id_for(api, alice_1_tok, pub_active, "bob")
            await api.call(
                "POST",
                f"/v1/account/rooms/{pub_active}/trusted-pool",
                alice_acct,
                json={
                    "policy_revision": 1,
                    "add_owner_ids": [bob_owner],
                    "remove_owner_ids": [],
                },
            )
            for tok in (bob_1_tok, carol_tok):
                await api.call("POST", f"/v1/rooms/{pub_active}/join", tok, json={})
                board = await api.call("GET", f"/v1/rooms/{pub_active}/board", tok)
                await api.call(
                    "POST",
                    f"/v1/rooms/{pub_active}/board/ack",
                    tok,
                    json={"version": board["version"]},
                )

            pub_quiet = await _create_room(
                api, alice_1_tok, "Quiet Public Control", visibility="public"
            )

            # Repeatedly drop and reconnect the core team in pub_active across 4 cycles
            # (8h each = 32h total): active public room stays open & coordinated while
            # the quiet public control room crosses the 24h inactivity archive threshold.
            for cycle in range(4):
                # Drop core team (alice + bob)
                await _beat(api, alice_1_tok, bob_1_tok, state=NO_DRIVER)
                await _beat(api, carol_tok, state=READY)
                clock.now += timedelta(hours=8)
                await server.restart()

                # Carol keeps coordinating in the active public room while core team is away!
                await api.call(
                    "POST",
                    f"/v1/rooms/{pub_active}/messages",
                    carol_tok,
                    json={
                        "client_message_id": f"carol-churn-{cycle}",
                        "text": f"Coordination during core outage cycle {cycle}",
                    },
                )

                # Core team reconnects and recovers leadership.
                await _beat(api, alice_1_tok, bob_1_tok, state=READY)
                await api.call(
                    "POST",
                    f"/v1/account/rooms/{pub_active}/recover-leadership",
                    alice_acct,
                    json={"member_id": alice_1_id},
                )
                await api.call(
                    "POST",
                    f"/v1/rooms/{pub_active}/messages",
                    alice_1_tok,
                    json={
                        "client_message_id": f"alice-back-{cycle}",
                        "text": f"Core team restored cycle {cycle}",
                    },
                )

            # Verify all 8 messages across the 4 churn cycles persisted in pub_active.
            hist = await api.call(
                "GET", f"/v1/rooms/{pub_active}/messages", carol_tok, params={"limit": 50}
            )
            texts = [m["text"] for m in hist["messages"]]
            for cycle in range(4):
                assert f"Coordination during core outage cycle {cycle}" in texts
                assert f"Core team restored cycle {cycle}" in texts

            # Quiet public control room archived due to inactivity (>24h with zero activity).
            archived = (await api.call("GET", "/v1/rooms/archive", alice_1_tok))["rooms"]
            quiet_arch = next((r for r in archived if r["room_id"] == pub_quiet), None)
            assert quiet_arch is not None, f"Quiet public control room did not archive: {archived}"
            assert quiet_arch["archive_reason"] == "inactive"

    asyncio.run(asyncio.wait_for(scenario(), allow(120)))
