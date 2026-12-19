"""Exercise participant-only reads and private rooms with real stdio MCP peers."""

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


async def exchange(provider):
    async with peers_for(provider) as peers:
        lead, peer = peers.a, peers.b
        await register(lead, "Lead")
        other = await register(peer, "Reader")
        if provider != "native":
            before = await public_baseline(peers)
            peers.wire.offline = True
        assert (await tool(lead, "binding_status"))["secure_private"] is True
        dm = (await tool(lead, "open_dm", member_id=other))["dm_id"]
        for sender, text in ((lead, "ping"), (peer, "pong")):
            args = {"dm_id": dm, "client_message_id": text, "text": text}
            sent = await tool(sender, "send_dm", **args)
            assert sent == await tool(sender, "send_dm", **args)
        for reader in (lead, peer):
            transcript = await tool(reader, "read_dm", dm_id=dm)
            assert [m["text"] for m in transcript["messages"]] == ["ping", "pong"]
        if provider == "native":
            authority = peers.authority
            assert ("POST", f"/v1/dms/{dm}/messages") in authority.requests
            assert not any(
                "/rooms/" in p and p.endswith("/messages")
                for _, p in authority.requests
            )
        room = await private_room(lead)
        await accept(peer, room, await invite(lead, room, other, "invite"))
        await tool(
            lead, "send_message", room_id=room, client_message_id="id", text="Private"
        )
        history = await tool(peer, "read_messages", room_id=room)
        assert [m["text"] for m in history["messages"]].count("Private") == 1
        if provider != "native":
            assert peers.wire.requests == before
            peers.kill()
            await peers.process.wait()
            await tool(peer, "read_dm", error="unavailable", dm_id=dm)
            assert peers.wire.requests == before


async def forbidden(provider):
    async with peers_for(provider) as peers:
        lead, peer, observer = peers.a, peers.b, peers.c
        await register(lead, "Lead")
        other = await register(peer, "Reader")
        await register(observer, "Observer")
        if provider != "native":
            before = await public_baseline(peers)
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
        if provider == "native":
            authority = peers.authority
            authority.offline = True
            await tool(peer, "read_dm", error="unavailable", dm_id=dm)
            await tool(
                peer,
                "send_dm",
                error="unavailable",
                dm_id=dm,
                client_message_id="down",
                text="Hidden",
            )
        else:
            assert peers.wire.requests == before


@pytest.mark.parametrize("case", ["secure_private"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    asyncio.run(exchange(provider))


@pytest.mark.parametrize("case", ["secure_private"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    asyncio.run(forbidden(provider))
