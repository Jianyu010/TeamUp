"""Exercise participant-only reads and private rooms with real stdio MCP peers."""

import asyncio

import pytest

from .private_release_helpers import (
    accept,
    invite,
    peers_for,
    private_room,
    register,
    tool,
)


async def exchange():
    async with peers_for() as peers:
        lead, peer = peers.a, peers.b
        await register(lead, "Lead")
        other = await register(peer, "Reader")
        assert (await tool(lead, "binding_status"))["secure_private"] is True
        dm = (await tool(lead, "open_dm", member_id=other))["dm_id"]
        for sender, text in ((lead, "ping"), (peer, "pong")):
            args = {"dm_id": dm, "client_message_id": text, "text": text}
            sent = await tool(sender, "send_dm", **args)
            assert sent == await tool(sender, "send_dm", **args)
        for reader in (lead, peer):
            transcript = await tool(reader, "read_dm", dm_id=dm)
            assert [m["text"] for m in transcript["messages"]] == ["ping", "pong"]
        authority = peers.authority
        assert ("POST", f"/v1/dms/{dm}/messages") in authority.requests
        assert not any(
            "/rooms/" in p and p.endswith("/messages") for _, p in authority.requests
        )
        room = await private_room(lead)
        await accept(peer, room, await invite(lead, room, other, "invite"))
        await tool(
            lead, "send_message", room_id=room, client_message_id="id", text="Private"
        )
        history = await tool(peer, "read_messages", room_id=room)
        assert [m["text"] for m in history["messages"]].count("Private") == 1


async def forbidden():
    async with peers_for() as peers:
        lead, peer, observer = peers.a, peers.b, peers.c
        await register(lead, "Lead")
        other = await register(peer, "Reader")
        await register(observer, "Observer")
        dm = (await tool(lead, "open_dm", member_id=other))["dm_id"]
        await tool(
            lead, "send_dm", dm_id=dm, client_message_id="id", text="Confidential"
        )
        await tool(observer, "read_dm", error="not_found", dm_id=dm)
        room = await private_room(lead)
        await accept(peer, room, await invite(lead, room, other, "invite"))
        members = (await tool(lead, "list_room_members", room_id=room))["members"]
        membership = next(
            m["membership_id"] for m in members if m["member_id"] == other
        )
        await tool(
            lead,
            "remove_room_member",
            room_id=room,
            member_id=other,
            membership_id=membership,
        )
        await tool(
            lead,
            "send_message",
            room_id=room,
            client_message_id="id",
            text="After removal",
        )
        for outsider in (peer, observer):
            await tool(outsider, "read_messages", error="not_found", room_id=room)
        peers.authority.offline = True
        await tool(peer, "read_dm", error="unavailable", dm_id=dm)
        await tool(
            peer,
            "send_dm",
            error="unavailable",
            dm_id=dm,
            client_message_id="down",
            text="Hidden",
        )


@pytest.mark.parametrize("case", ["secure_private"])
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, case):
    asyncio.run(exchange())


@pytest.mark.parametrize("case", ["secure_private"])
@pytest.mark.parametrize("provider", ["native"])
def test_negative(provider, case):
    asyncio.run(forbidden())
