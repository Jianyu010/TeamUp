"""A group connection must never stand in for a missing private path."""

import asyncio
from uuid import uuid4

import pytest

from .private_release_helpers import (
    peers_for,
    public_baseline,
    register,
    share_console,
    tool,
)


async def denied(agent, peers, actor, offline):
    room, member, dm, invitation = (str(uuid4()) for _ in range(4))
    async with share_console(peers, room) as request:
        if hasattr(peers, "authority"):
            peers.authority.offline = offline
        for suffix, body in (
            ("", None),
            ("", {"client_request_id": str(uuid4())}),
            ("/revoke", {"share_id": invitation}),
            ("/redeem", {"share_token": f"tu1.{room}." + "a" * 43}),
        ):
            assert (await request(actor, suffix, body))[
                "state"
            ] == "private_transport_unavailable"
    requests = {
        "open_dm": {"member_id": member},
        "read_dm": {"dm_id": dm},
        "send_dm": {
            "dm_id": dm,
            "text": "never forward",
            "client_message_id": "private",
        },
        "create_room": {
            "name": "Private",
            "visibility": "private",
            "retention_choice": "ordinary_backups",
        },
        "create_linked_room": {
            "parent_room_id": room,
            "name": "Private",
            "visibility": "private",
            "client_request_id": "nested",
            "retention_choice": "ordinary_backups",
        },
        "invite_to_room": {
            "room_id": room,
            "member_id": member,
            "client_request_id": "invite",
        },
        "revoke_room_invitation": {"room_id": room, "invitation_id": invitation},
        "list_room_invitations": {"room_id": room},
        "list_my_invitations": {},
        "private_retention_policy": {},
        "join_room": {"room_id": room, "invitation_id": invitation},
    }
    for method, params in requests.items():
        await tool(agent, method, error="private_transport_unavailable", **params)


async def check(provider, offline):
    async with peers_for(provider, secure_private=False) as peers:
        lead = peers.a
        actor = await register(lead, "Lead")
        status = await tool(lead, "binding_status")
        assert status["secure_private"] is False
        if provider != "native":
            before = await public_baseline(peers)
            peers.wire.offline = offline
            await denied(lead, peers, actor, offline)
            assert peers.wire.requests == before
            return
        authority = peers.authority
        assert ("GET", "/v1/members/me") in authority.requests
        await denied(lead, peers, actor, offline)
        # Ignore background heartbeat and inbox synchronization, but never
        # permit a private request or a room command on this connection.
        assert not [
            (method, path)
            for method, path in authority.requests
            if path.startswith(("/v1/dms", "/v1/invitations", "/v1/room-commands"))
            or "/invitations" in path
            or "/share-tokens" in path
            or "retention-policy" in path
            or (method == "POST" and path.startswith("/v1/rooms"))
        ]


@pytest.mark.parametrize("case", ["private_denied"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    asyncio.run(check(provider, offline=False))


@pytest.mark.parametrize("case", ["private_denied"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    asyncio.run(check(provider, offline=True))
