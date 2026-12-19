"""Exercise participant-only reads and private rooms with real stdio MCP peers."""

import asyncio
from uuid import uuid4

import pytest

from .private_release_helpers import (
    accept,
    invite,
    peers_for,
    private_room,
    public_baseline,
    register,
    share_console,
    tool,
)


async def exchange(provider):
    async with peers_for(provider) as peers:
        lead, peer = peers.a, peers.b
        actor = await register(lead, "Lead")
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
            guest = await register(peers.c, "Guest")
            await shares(peers, room, actor, other, guest)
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


async def shares(peers, room, lead, other, guest):
    async with share_console(peers, room) as request:

        async def issue():
            result = await request(lead, body={"client_request_id": str(uuid4())})
            assert result["state"] == "ready"
            return result

        async def claim(member, share):
            return (
                await request(member, "/redeem", {"share_token": share["share_token"]})
            )["state"]

        old = await issue()
        members = (await tool(peers.a, "list_room_members", room_id=room))["members"]
        membership = next(
            m["membership_id"] for m in members if m["member_id"] == other
        )
        await tool(
            peers.a,
            "remove_room_member",
            room_id=room,
            member_id=other,
            membership_id=membership,
        )
        assert await claim(other, old) == "forbidden"
        assert await claim(guest, old) == "forbidden"
        race = await issue()
        listing = await request(lead)
        assert {item["share_id"] for item in listing["shares"]} == {
            race["share_id"],
            old["share_id"],
        }
        assert all("share_token" not in item for item in listing["shares"])
        revoked, claimed = await asyncio.gather(
            request(lead, "/revoke", {"share_id": race["share_id"]}),
            claim(guest, race),
        )
        assert (revoked["state"], claimed) in {
            ("ready", "forbidden"),
            ("conflict", "ready"),
        }
        if claimed != "ready":
            assert await claim(guest, await issue()) == "ready"
