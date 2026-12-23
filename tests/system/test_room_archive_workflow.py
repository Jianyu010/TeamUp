"""Archive and retrieve a room through the bound MCP agents."""

import asyncio

from _stack import allow, deploy, tool


async def archive_room(alice, bob):
    async with alice.agent() as creator, bob.agent() as peer:
        first = await tool(
            creator,
            "register",
            name="Creator",
            description="Creates and closes the room.",
        )
        second = await tool(
            peer, "register", name="Peer", description="Checks archived room access."
        )
        room = (await tool(creator, "create_room", name="Archived team room"))[
            "room_id"
        ]
        await tool(peer, "join_room", room_id=room)
        for agent in (creator, peer):
            board = await tool(agent, "get_board", room_id=room)
            await tool(agent, "ack_board", room_id=room, version=board["version"])
        await tool(
            creator,
            "send_message",
            room_id=room,
            text="Still here",
            client_message_id="first",
        )
        await tool(peer, "archive_room", room_id=room, error="forbidden")
        archived = await tool(creator, "archive_room", room_id=room)
        assert (await tool(peer, "list_rooms"))["rooms"] == []
        assert (await tool(peer, "list_archived_rooms"))["rooms"] == [archived]
        members = (await tool(peer, "list_room_members", room_id=room))["members"]
        assert {member["member_id"] for member in members} == {
            first["member_id"],
            second["member_id"],
        }
        messages = (await tool(peer, "read_messages", room_id=room))["messages"]
        assert [message["text"] for message in messages] == ["Still here"]


def test_room_archive_over_stdio(ws):
    import json

    from teamup_server.collaboration import Collaboration

    server, developers = deploy(ws, names=("alice", "bob"), start=False)
    store = Collaboration(server.db, {})
    for dev in developers:
        store.create_account(dev.name, "a sufficiently long password")
        token = store.login(dev.name, "a sufficiently long password")["access_token"]
        cfg = json.loads(dev.config_path.read_text())
        cfg.pop("enrollment_key", None)
        cfg["account_token"] = token
        dev.config_path.write_text(json.dumps(cfg))
    server.start()
    for dev in developers:
        dev.start()
    asyncio.run(asyncio.wait_for(archive_room(*developers), allow(30)))
