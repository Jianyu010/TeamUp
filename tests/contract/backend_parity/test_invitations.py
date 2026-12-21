"""Explicit private invitations without a wake driver."""

import asyncio

import pytest

from .private_release_helpers import (
    board,
    invite,
    peers_for,
    private_room,
    public_baseline,
    register,
    tool,
)


async def membership_count(peer, room):
    rooms = (await tool(peer, "list_rooms"))["rooms"]
    return sum(row["room_id"] == room for row in rooms)


async def accept_once(lead, peer, room, member):
    invitation = await invite(lead, room, member, "fresh")
    assert (await tool(peer, "binding_status"))["pending_invitations"] == 1
    pending = (await tool(peer, "list_my_invitations"))["invitations"]
    assert [item["invitation_id"] for item in pending] == [invitation]
    assert await membership_count(peer, room) == 0
    fields = {
        "room_id": room,
        "invitation_id": invitation,
        "client_request_id": "accept",
    }
    receipt = await tool(peer, "join_room", **fields)
    await board(peer, room)
    assert (await tool(peer, "binding_status"))["pending_invitations"] == 0
    assert await membership_count(peer, room) == 1
    replay = await tool(peer, "join_room", **fields)
    assert replay == receipt
    assert await membership_count(peer, room) == 1
    assert not (await tool(peer, "list_my_invitations"))["invitations"]


async def reject_invalid(peers, room, member):
    lead, peer = peers.a, peers.b
    revoked = await invite(lead, room, member, "revoke")
    await tool(lead, "revoke_room_invitation", room_id=room, invitation_id=revoked)
    await tool(
        peer, "join_room", room_id=room, invitation_id=revoked, error="forbidden"
    )
    assert await membership_count(peer, room) == 0

    expired = await invite(lead, room, member, "expire")
    # Keep the room active while crossing the invitation's 24-hour lifetime.
    peers.advance_hours(2)
    await tool(
        lead, "send_message", room_id=room, client_message_id="active", text="Hello"
    )
    peers.advance_hours(23)
    await tool(
        peer, "join_room", room_id=room, invitation_id=expired, error="forbidden"
    )
    assert await membership_count(peer, room) == 0


async def exercise(provider, *, negative):
    async with peers_for(provider, harness=False) as peers:
        await register(peers.a, "Lead")
        member = await register(peers.b, "Reader")
        if provider != "native":
            before = await public_baseline(peers)
        room = await private_room(peers.a)
        if negative:
            await reject_invalid(peers, room, member)
        await accept_once(peers.a, peers.b, room, member)
        if provider != "native":
            assert peers.wire.requests == before


@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_accept_replay(provider):
    asyncio.run(exercise(provider, negative=False))


@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_revoke_expire_and_recover(provider):
    asyncio.run(exercise(provider, negative=True))
