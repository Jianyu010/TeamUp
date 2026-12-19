"""Real invitation acceptance and harness wake across a Client restart."""

import asyncio

import pytest

from .private_release_helpers import (
    accept,
    invite,
    peers_for,
    private_room,
    public_baseline,
    register,
    tool,
)


async def mention(lead, room, recipient, key):
    return await tool(
        lead,
        "send_message",
        room_id=room,
        mention_member_id=recipient,
        client_message_id=key,
        text=f"Review {key}",
    )


async def run_wake(provider):
    async with peers_for(provider, harness=True) as peers:
        lead = peers.a
        await register(lead, "Lead")
        member = await register(peers.b, "Reader")
        if provider != "native":
            before = await public_baseline(peers)
        room = await private_room(lead)
        invitation = await invite(lead, room, member, "invite")
        assert (await tool(peers.b, "binding_status"))["pending_invitations"] == 1
        assert room not in {
            r["room_id"] for r in (await tool(peers.b, "list_rooms"))["rooms"]
        }
        await accept(peers.b, room, invitation)
        await tool(
            peers.b,
            "join_room",
            room_id=room,
            invitation_id=invitation,
            client_request_id="accept",
        )
        rooms = (await tool(peers.b, "list_rooms"))["rooms"]
        assert sum(r["room_id"] == room for r in rooms) == 1
        await peers.grant_wake(room)
        await peers.disconnect_b()
        ping = await mention(lead, room, member, "offline")
        assert await mention(lead, room, member, "offline") == ping
        assert not peers.received
        await peers.reconnect_b()
        assert await register(peers.b, "Reader") == member
        async with asyncio.timeout(15):
            while not peers.received:
                await asyncio.sleep(0.05)
        (frames,) = peers.received
        assert frames[0]["type"] == "auth"
        assert f"msg-{ping['message_id']}" in frames[1]["message"]["content"]
        (event,) = [
            n["event_id"]
            for n in (await tool(peers.b, "notifications"))["notifications"]
            if n.get("message_id") == ping["message_id"]
        ]
        reply = {
            "room_id": room,
            "wake_event_id": event,
            "client_message_id": f"wake-{event}",
            "text": "Reviewed",
        }
        receipt = await tool(peers.b, "send_message", **reply)
        assert await tool(peers.b, "send_message", **reply) == receipt
        await peers.disconnect_b()
        await peers.reconnect_b()
        history = (await tool(peers.b, "read_messages", room_id=room))["messages"]
        assert [row["text"] for row in history].count("Reviewed") == 1
        assert len(peers.received) == 1
        if provider != "native":
            assert peers.wire.requests == before


async def reject(provider):
    async with peers_for(provider, harness=True) as peers:
        lead, peer, successor = peers.a, peers.b, peers.c
        await register(lead, "Lead")
        member = await register(peer, "Reader")
        if provider != "native":
            before = await public_baseline(peers)
        room = await private_room(lead)
        revoked = await invite(lead, room, member, "revoke")
        await tool(lead, "revoke_room_invitation", room_id=room, invitation_id=revoked)
        await tool(
            peer, "join_room", room_id=room, invitation_id=revoked, error="forbidden"
        )
        expired = await invite(lead, room, member, "expire")
        # The room also expires after a day idle. Keep it active so only
        # the invitation expires and a fresh invitation still works.
        peers.advance_hours(2)
        await tool(
            lead, "send_message", room_id=room, client_message_id="active", text="Hello"
        )
        peers.advance_hours(23)
        await tool(
            peer, "join_room", room_id=room, invitation_id=expired, error="forbidden"
        )
        assert room not in {
            r["room_id"] for r in (await tool(peer, "list_rooms"))["rooms"]
        }
        await accept(peer, room, await invite(lead, room, member, "valid"))
        await peers.grant_wake()
        ping = await mention(lead, room, member, "permission-denied")
        async with asyncio.timeout(10):
            while not any(
                n.get("message_id") == ping["message_id"]
                for n in (await tool(peer, "notifications"))["notifications"]
            ):
                await asyncio.sleep(0.05)
        assert not peers.received
        status = await tool(
            successor,
            "connect_binding",
            member_id=member,
            force=True,
            connect_wake=False,
        )
        assert status["displaced"] and not status["wake_connected"]
        await tool(peer, "list_rooms", error="binding_displaced")
        next_ping = await mention(lead, room, member, "after-handoff")
        async with asyncio.timeout(10):
            while not any(
                n.get("message_id") == next_ping["message_id"]
                for n in (await tool(successor, "notifications"))["notifications"]
            ):
                await asyncio.sleep(0.05)
        for row in peers.received:
            assert "permission-denied" not in str(row)
            assert "after-handoff" not in str(row)
        if provider != "native":
            assert peers.wire.requests == before


@pytest.mark.parametrize("case", ["wake_and_invitations"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    asyncio.run(run_wake(provider))


@pytest.mark.parametrize("case", ["wake_and_invitations"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    asyncio.run(reject(provider))
