"""Focused rooms through real Server, Client and bound MCP processes."""

import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timedelta

from _stack import allow, deploy, tool

from tests.scenarios._wake import assert_wake_session, wake_harnesses


async def registered(session, name):
    return (
        await tool(session, "register", name=name, description="Verifies focused work.")
    )["member_id"]


async def acknowledge(session, room):
    board = await tool(session, "get_board", room_id=room)
    await tool(session, "ack_board", room_id=room, version=board["version"])


async def wait_for_notification(session, matches):
    async with asyncio.timeout(allow(20)):
        while True:
            feed = (await tool(session, "notifications"))["notifications"]
            found = [notice for notice in feed if matches(notice)]
            if found:
                [notice] = found
                return notice
            await asyncio.sleep(0.1)


async def ranked_candidates(session, room, expected):
    async with asyncio.timeout(allow(20)):
        while True:
            result = await tool(session, "room_leadership_candidates", room_id=room)
            if {row["member_id"] for row in result["candidates"]} == set(expected):
                assert [row["member_id"] for row in result["candidates"]] == expected
                return result
            await asyncio.sleep(0.1)


async def exercise_focused_room(server, accounts, creator, supervisor, reviewer):
    import httpx

    async def trust(room_id, leader_agent, lead_account_token, *usernames):
        pool = await tool(leader_agent, "room_trusted_pool", room_id=room_id)
        add_ids = [
            next(
                c["owner_id"]
                for c in pool["candidate_accounts"]
                if c["username"] == name
            )
            for name in usernames
        ]
        prop = await tool(
            leader_agent,
            "propose_trusted_pool_change",
            room_id=room_id,
            policy_revision=pool["policy_revision"],
            add_owner_ids=add_ids,
        )
        async with httpx.AsyncClient(base_url=server.url, trust_env=False) as client:
            resp = await client.post(
                f"/v1/account/rooms/{room_id}/trusted-pool/proposals/{prop['proposal_id']}/confirm",
                headers={"Authorization": f"Bearer {lead_account_token}"},
                json={
                    "policy_revision": prop["policy_revision"],
                    "add_owner_ids": add_ids,
                    "remove_owner_ids": [],
                },
            )
            assert resp.status_code == 200, resp.text

    async with AsyncExitStack() as stack:
        owner, lead, peer = [
            await stack.enter_async_context(dev.agent())
            for dev in (creator, supervisor, reviewer)
        ]
        owner_id = await registered(owner, "Coordinator")
        lead_id = await registered(lead, "Release Lead")
        peer_id = await registered(peer, "Reviewer")
        parent = (await tool(owner, "create_room", name="Release"))["room_id"]
        await tool(lead, "join_room", room_id=parent)
        for agent in (owner, lead):
            await acknowledge(agent, parent)

        create = {
            "parent_room_id": parent,
            "client_request_id": "prep-child",
            "name": "Focused preparation",
        }
        child = await tool(owner, "create_linked_room", **create)
        room = child["room_id"]
        await trust(room, owner, accounts[creator.name], supervisor.name, reviewer.name)
        assert await tool(owner, "create_linked_room", **create) == child
        assert child["parent_room_id"] == parent
        assert datetime.fromisoformat(child["expires_at"]) - datetime.fromisoformat(
            child["created_at"]
        ) == timedelta(hours=5)
        directory = await tool(lead, "list_child_rooms", room_id=parent)
        assert [entry["room_id"] for entry in directory["rooms"]] == [room]
        await tool(
            owner,
            "create_linked_room",
            parent_room_id=room,
            name="Grandchild",
            client_request_id="grandchild",
            error="conflict",
        )
        await tool(lead, "get_board", room_id=room, error="not_found")

        found = await tool(owner, "find_members", q="Release Lead")
        assert [member["member_id"] for member in found["members"]] == [lead_id]
        invitation = {
            "room_id": room,
            "member_id": lead_id,
            "client_request_id": "lead-invitation",
        }
        delivered = await tool(owner, "invite_to_room", **invitation)
        assert await tool(owner, "invite_to_room", **invitation) == delivered
        await tool(
            owner,
            "invite_to_room",
            room_id=parent,
            member_id=lead_id,
            client_request_id="lead-invitation",
            error="conflict",
        )
        dm = delivered["dm_id"]
        notified = await wait_for_notification(
            lead, lambda notice: notice.get("message_id") == delivered["message_id"]
        )
        assert notified["kind"] == "dm" and notified["sender_member_id"] == owner_id
        [message] = (await tool(lead, "read_dm", dm_id=dm))["messages"]
        assert message.pop("same_account") is False and "same_account" not in delivered
        assert message == {key: delivered[key] for key in message}
        assert {"invitation_id", "expires_at", "status"} <= set(delivered)
        assert room in message["text"] and child["name"] in message["text"]
        assert "board" in message["text"].lower()
        await tool(peer, "read_dm", dm_id=dm, error="not_found")
        await tool(lead, "get_board", room_id=room, error="not_found")

        for agent in (lead, peer):
            await tool(agent, "join_room", room_id=room)
        for agent in (owner, lead, peer):
            await acknowledge(agent, room)
        # Only reachable members are available successors (leadership.md#availability).
        for dev, agent in ((supervisor, lead), (reviewer, peer)):
            dev.grant_wake(0, room)
            assert_wake_session(await tool(agent, "binding_status"), dev.harnesses[0])

        work = await tool(
            owner,
            "create_task",
            room_id=room,
            client_task_id="prep-task",
            title="Verify the release configuration",
        )
        await tool(
            owner, "archive_room", room_id=parent, error="room_has_live_children"
        )

        ranking = await ranked_candidates(owner, room, [lead_id, peer_id])
        handoff = await tool(
            owner,
            "handoff_room_leadership",
            room_id=room,
            mode="auto",
            leadership_epoch=ranking["leadership_epoch"],
        )
        assert handoff["leader_member_id"] == lead_id
        assert handoff["leadership_epoch"] > ranking["leadership_epoch"]
        assert not handoff["pending"] and not handoff["left"]
        notice = await wait_for_notification(
            lead,
            lambda row: (
                row.get("kind") == "leadership_assigned" and row.get("room_id") == room
            ),
        )
        assert notice["leadership_epoch"] == handoff["leadership_epoch"]
        assert "board" in notice["text"].lower()
        await tool(owner, "archive_room", room_id=room, error="forbidden")

        edit = {"room_id": room, "rules": "Release rules", "protocol": "Release protocol"}
        await tool(owner, "publish_board", expected_version=1, **edit, error="forbidden")
        published = await tool(lead, "publish_board", expected_version=1, **edit)
        assert published == {**edit, "version": 2, "can_edit": True}
        for agent in (owner, lead, peer):
            await acknowledge(agent, room)

        # Lease renewal follows the HTTP contract: members only, the leader only,
        # the notice window only, and the published bounds.
        lease = {"room_id": room, "expected_expires_at": child["expires_at"]}
        for member in (owner, peer):
            await tool(
                member, "extend_room_lease", seconds=600, **lease, error="forbidden"
            )
        await tool(
            lead, "extend_room_lease", seconds=0, **lease, error="invalid_request"
        )
        await tool(
            lead, "extend_room_lease", seconds=3601, **lease, error="invalid_request"
        )
        await tool(lead, "extend_room_lease", seconds=600, **lease, error="conflict")

        await tool(lead, "archive_room", room_id=room)
        await tool(lead, "archive_room", room_id=room)
        rolled = await wait_for_notification(
            owner,
            lambda row: (
                row.get("kind") == "child_tasks_rolled_up"
                and row.get("room_id") == parent
            ),
        )
        assert parent in rolled["text"] and room in rolled["text"]
        [continuation] = (await tool(owner, "list_tasks", room_id=parent))["tasks"]
        assert continuation["title"] == work["title"]
        assert continuation["origin"] == {"room_id": room, "task_id": work["task_id"]}
        assert (
            await tool(owner, "get_task", room_id=room, task_id=work["task_id"])
        ) == work
        await tool(owner, "archive_room", room_id=parent)


def test_invite_handoff_and_child_close_over_stdio(ws):
    import json

    from teamup_server.collaboration import Collaboration

    server, developers = deploy(
        ws, names=("creator", "lead", "reviewer"), notify=False, start=False
    )
    store = Collaboration(server.db, {})
    accounts = {}
    for dev in developers:
        store.create_account(dev.name, "a sufficiently long password")
        token = store.login(dev.name, "a sufficiently long password")["access_token"]
        cfg = json.loads(dev.config_path.read_text())
        cfg.pop("enrollment_key", None)
        cfg["account_token"] = token
        dev.config_path.write_text(json.dumps(cfg))
        accounts[dev.name] = token

    async def run():
        async with AsyncExitStack() as stack:
            for dev in developers[1:]:
                await stack.enter_async_context(wake_harnesses(dev, 0))
            server.start()
            for dev in developers:
                dev.start()
            await asyncio.wait_for(exercise_focused_room(server, accounts, *developers), allow(65))

    asyncio.run(run())


FOCUSED_TOOLS = {
    "teamup_create_linked_room": {"parent_room_id", "name", "client_request_id"},
    "teamup_list_child_rooms": {"room_id"},
    "teamup_invite_to_room": {"room_id", "member_id", "client_request_id"},
    "teamup_extend_room_lease": {"room_id", "seconds", "expected_expires_at"},
    "teamup_room_leadership_candidates": {"room_id"},
    "teamup_handoff_room_leadership": {"room_id", "leadership_epoch", "mode"},
    "teamup_confirm_room_leadership": {"room_id", "leadership_epoch"},
    "teamup_appoint_room_deputy": {
        "room_id",
        "leadership_epoch",
        "member_id",
        "membership_id",
    },
}


async def check_focused_tools(developer):
    """The daemon's stdio server publishes the focused-room contract: closed schemas
    with the documented required fields, bounds and modes."""
    async with developer.agent() as session:
        tools = {
            tool.name: tool.inputSchema for tool in (await session.list_tools()).tools
        }
    for name, required in FOCUSED_TOOLS.items():
        schema = tools[name]
        assert set(schema["required"]) == required, (name, schema["required"])
        assert schema["additionalProperties"] is False, name
        assert required <= schema["properties"].keys(), name
    lease = tools["teamup_extend_room_lease"]["properties"]
    assert lease["seconds"] == {"type": "integer", "minimum": 1, "maximum": 3600}
    assert lease["expected_expires_at"] == {"type": "string", "format": "date-time"}
    handoff = tools["teamup_handoff_room_leadership"]["properties"]
    assert handoff["mode"]["enum"] == ["choose", "auto", "defer"]
    assert handoff["leave"] == {"type": "boolean", "default": False}
    assert tools["teamup_create_linked_room"]["properties"]["history_policy"][
        "enum"
    ] == [
        "retained",
        "since_joining",
    ]


def test_focused_tools_publish_the_contract_schema(ws):
    _, (developer,) = deploy(ws, names=("solo",), notify=False)
    asyncio.run(asyncio.wait_for(check_focused_tools(developer), allow(30)))
