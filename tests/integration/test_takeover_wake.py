"""What a Claude Code chat receives when it takes a member over from an offline one (#1076).

mcp-client-v1.md, "An ended turn never blocks later mentions": an event proven untaken is
delivered normally, and an event without proof is check-first. Both run through the real Server,
two Clients and two MCP processes; the chats are stand-ins (on Windows, DSH sessions).
"""

import asyncio

import httpx
import pytest

from tests.scenarios._binding_handoff import Installation
from tests.scenarios._focused_rooms import FocusedApi
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import (
    Server,
    Workspace,
    allow,
    new_secret,
    wait_for,
    wake_prompts,
)
from tests.scenarios._wake import (
    assert_check_first,
    check_first_notices,
    receiving_harness,
)


@pytest.fixture
def ws():
    workspace = Workspace()
    yield workspace
    workspace.close()


def mentions(harness):
    return wake_prompts(harness, "TeamUp mention")


def test_mentions_sent_while_the_old_chat_was_offline_arrive_as_ordinary_ones(ws):
    server = Server(ws, {})
    password = new_secret()
    account_cli(server, "create", "releaseowner", password=password)
    server.start()
    try:
        asyncio.run(asyncio.wait_for(take_over(ws, server, password), allow(100)))
    finally:
        server.stop()


async def take_over(ws, server, password):
    async with httpx.AsyncClient(base_url=server.url, trust_env=False) as http:
        api = FocusedApi(http)

        async def login():
            response = await http.post(
                "/v1/auth/login",
                json={"username": "releaseowner", "password": password},
            )
            response.raise_for_status()
            return response.json()["access_token"]

        owner = await login()
        sender = await api.enroll(owner, "Requester")
        created = await api.call(
            "POST", "/v1/rooms", sender.token, json={"name": "Release"}
        )
        room = created["room_id"]
        await api.acknowledge(f"/v1/rooms/{room}", sender.token)
        old = Installation(ws, "old-claude", server, owner)
        new = Installation(ws, "new-claude", server, await login())

        # The harnesses run before the Clients start: on Windows the Client builds its DSH
        # driver from the receiver's state file.
        async with (
            receiving_harness(old, "old-claude") as old_chat,
            receiving_harness(new, "new-claude") as new_chat,
        ):
            try:
                await asyncio.to_thread(old.start)
                await asyncio.to_thread(new.start)
                async with (
                    old.session(claude=old_chat) as before,
                    new.session(claude=new_chat) as after,
                ):
                    member = (
                        await before(
                            "register",
                            name="Release lead",
                            description="Handles releases.",
                        )
                    )["member_id"]
                    await before("join_room", room_id=room)
                    await before("get_board", room_id=room)
                    await before("ack_board", room_id=room, version=1)
                    await old.owner(
                        "wake", old.name, old_chat.session_id, "--room", room
                    )

                    async def ping(number):
                        return await api.call(
                            "POST",
                            f"/v1/rooms/{room}/messages",
                            sender.token,
                            json={
                                "client_message_id": f"ping-{number}",
                                "text": f"Release check {number}",
                                "mention_member_id": member,
                            },
                        )

                    shown = await ping(1)
                    await asyncio.to_thread(
                        wait_for,
                        lambda: mentions(old_chat),
                        old.proc,
                        20,
                        "the first mention",
                    )
                    seen = await asyncio.to_thread(
                        old.wait_for_notice, shown["message_id"]
                    )
                    await asyncio.to_thread(old.power_off)
                    offline = [await ping(2), await ping(3)]

                    await after(
                        "connect_binding",
                        member_id=member,
                        force=True,
                        connect_wake=False,
                    )
                    await new.owner(
                        "wake", new.name, new_chat.session_id, "--room", room
                    )
                    await after("connect_wake")
                    await asyncio.to_thread(
                        wait_for,
                        lambda: (
                            check_first_notices(new_chat)
                            and len(mentions(new_chat)) >= 2
                        ),
                        new.proc,
                        20,
                        "all three mentions at the new chat",
                    )

                    # The old chat was given the first one and may have acted on it.
                    [notice] = check_first_notices(new_chat)
                    assert_check_first(
                        notice,
                        [{**shown, "event_id": seen["event_id"]}],
                        ending="It is unknown whether a turn took this mention.",
                        takeover=True,
                    )
                    # Nobody was ever given the other two: new work, with its text, once each.
                    for message, prompt in zip(
                        offline, mentions(new_chat), strict=True
                    ):
                        assert f"message msg-{message['message_id']}\n" in prompt
                        assert f"\n{message['text']}\n" in prompt
                        assert "Re-delivered after binding switch" not in prompt
            finally:
                await asyncio.to_thread(old.stop)
                await asyncio.to_thread(new.stop)
