"""NS-39 to NS-41: hidden rooms (docs/modules/room-visibility.md) on a real Server.

- NS-39: a hidden room does not exist for an account that is not listed. Every HTTP
  route that names a room, taken from the published route list, and every MCP tool
  that takes a room, taken from the real Client's tool list, answers the same for the
  hidden room and for an unused ID. A member of a listed account finds and joins the
  room through its real Client. A revoked account is back to the unused-ID answers.
- NS-40: seeded random histories of grants, revokes, joins, departures, removals,
  retirements, enrollments, trust changes and Server restarts, checked against a model
  after every step: a member sees the room exactly when its account is listed.
- NS-41: a database written by the release before hidden rooms is served by this
  Server: its old members get the answers that release gave, a real Client signs in
  to an old account and reads old history, and a hidden room made afterwards is hidden.
- NS-42: real Clients create, read and widen a hidden room through their MCP tools.
- NS-43: a real Client against a Server that runs without its reconciliation ledger
  refuses hidden-room requests in plain words, sends nothing and creates no room.
"""

from __future__ import annotations

import asyncio
import json
import random
import secrets
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from teamup_server.collaboration import Collaboration

from tests.fixtures.room_visibility import make_main_database as main_fixture
from tests.scenarios._focused_rooms import FocusedApi, FocusedServer, RoomClock
from tests.scenarios._leadership import Crew
from tests.scenarios._stack import Developer, allow, tool
from tests.scenarios._wake import wake_harnesses
from tests.server.src.teamup_server.visibility_world import (
    GHOST,
    MEMBERSHIP,
    OPERATOR_PREFIXES,
    PASSWORD,
    TIME,
    WEIGHTED_STEPS,
    Account,
    HiddenRoomModel,
    Member,
    World,
    room_requests,
    room_rows,
)

ROOT = Path(__file__).resolve().parents[3]
SECRET_TEXT = "the launch date is the ninth"


def _published_room_routes() -> list[str]:
    routes = json.loads((ROOT / "tests/contract/golden/http_routes.json").read_text(encoding="utf-8"))
    return sorted(
        route for route in routes
        if "{room_id}" in route and not route.split(" ", 1)[1].startswith(OPERATOR_PREFIXES)
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _ack(api: FocusedApi, token: str, room_id: str) -> None:
    board = await api.call("GET", f"/v1/rooms/{room_id}/board", token)
    await api.call("POST", f"/v1/rooms/{room_id}/board/ack", token, json={"version": board["version"]})


async def _furnish(api: FocusedApi, lead, friend, visible_to: list[str], name: str) -> dict:
    """A hidden room and child with a message, a task, an invitation and a proposal."""
    room = await api.call("POST", "/v1/rooms", lead.token, json={"name": name, "visible_to": visible_to})
    assert room["visible_to_enabled"] is True and room["visibility"] == "private"
    room_id = room["room_id"]
    await _ack(api, lead.token, room_id)
    await api.call("POST", f"/v1/rooms/{room_id}/join", friend.token)
    await _ack(api, friend.token, room_id)
    await api.call(
        "POST", f"/v1/rooms/{room_id}/messages", lead.token,
        json={"client_message_id": str(uuid4()), "text": SECRET_TEXT, "mention_member_id": friend.member_id},
    )
    task = await api.call(
        "POST", f"/v1/rooms/{room_id}/tasks", lead.token,
        json={"client_task_id": str(uuid4()), "title": "Launch", "addressed_member_ids": [friend.member_id]},
    )
    child = await api.call(
        "POST", f"/v1/rooms/{room_id}/children", lead.token,
        json={"name": f"{name} side room", "client_request_id": str(uuid4())},
    )
    await _ack(api, lead.token, child["room_id"])
    return {
        "room_id": room_id, "child_id": child["room_id"], "task_id": task["task_id"],
        "member_id": friend.member_id, "invitation_id": GHOST, "proposal_id": GHOST, "name": name,
    }


async def _http_sweep(server: FocusedServer, member_token: str, account_token: str, caller: dict, target: dict) -> int:
    """Each published room route, for the hidden room and for an unused ID: same answer."""
    table = room_requests({**target, **caller})
    routes = _published_room_routes()
    assert set(routes) == set(table), (
        "Every published route that names a room needs a request in the leak sweep. "
        f"Missing: {sorted(set(routes) - set(table))}; stale: {sorted(set(table) - set(routes))}"
    )
    compared = 0
    for hidden_id in (target["room_id"], target["child_id"]):
        for route in routes:
            method, template = route.split(" ", 1)
            token = account_token if template.startswith("/v1/account/") else member_token
            for query, body in table[route]:
                answers = []
                for room_id in (str(uuid4()), hidden_id):
                    path = template.format(
                        room_id=room_id, task_id=target["task_id"], member_id=target["member_id"],
                        invitation_id=target["invitation_id"], proposal_id=target["proposal_id"],
                        share_id=GHOST,
                    ) + query
                    response = await server.client.request(method, path, headers=_auth(token), json=body)
                    headers = {
                        key: value.replace(room_id, "<room>")
                        for key, value in response.headers.items() if key.lower() != "date"
                    }
                    answers.append(
                        (response.status_code, headers, response.content.replace(room_id.encode(), b"<room>"))
                    )
                assert answers[0] == answers[1], (route, query, body, answers)
                status, _, content = answers[1]
                assert status != 422, f"{route} {query} was rejected for its shape: {content!r}"
                assert status != 200 or route.endswith("/leave"), (route, content)
                assert target["name"].encode() not in content and SECRET_TEXT.encode() not in content
                compared += 1
    return compared


def _tool_arguments(name: str, schema: dict, room_id: str, target: dict) -> dict:
    """Well-formed arguments for an MCP tool that takes a room, built from its schema."""
    arguments: dict = {}
    properties = schema.get("properties", {})
    for key in [*schema.get("required", []), *(k for k in properties if k.endswith("room_id"))]:
        prop = properties[key]
        if key in arguments:
            continue
        if key.endswith("room_id"):
            arguments[key] = room_id
        elif key in ("member_id", "task_id", "invitation_id"):
            arguments[key] = target[key]
        elif key == "membership_id":
            arguments[key] = MEMBERSHIP
        elif key == "expected_expires_at":
            arguments[key] = TIME
        elif "enum" in prop:
            arguments[key] = "auto" if "auto" in prop["enum"] else prop["enum"][0]
        elif prop.get("type") == "integer":
            arguments[key] = max(1, prop.get("minimum", 1))
        elif key.startswith("client_"):
            arguments[key] = str(uuid4())
        elif prop.get("type") == "string":
            arguments[key] = "probe"
        else:
            raise AssertionError(f"Give the leak sweep a value for {name}.{key}: {prop}")
    return arguments


async def _mcp_sweep(agent, target: dict) -> int:
    """Each MCP tool that takes a room, for the hidden room and for an unused ID."""
    tools = [
        item for item in (await agent.list_tools()).tools
        if any(key.endswith("room_id") for key in item.inputSchema.get("properties", {}))
    ]
    assert len(tools) >= 25, [item.name for item in tools]
    compared = 0
    for hidden_id in (target["room_id"], target["child_id"]):
        for item in tools:
            answers = []
            for room_id in (str(uuid4()), hidden_id):
                response = await agent.call_tool(
                    item.name, _tool_arguments(item.name, item.inputSchema, room_id, target)
                )
                text = json.dumps(
                    [getattr(part, "text", None) for part in response.content], sort_keys=True
                ) + json.dumps(response.structuredContent, sort_keys=True)
                answers.append((response.isError, text.replace(room_id, "<room>")))
            assert answers[0] == answers[1], (item.name, answers)
            assert answers[1][0] or item.name == "teamup_leave_room", (item.name, answers[1])
            assert target["name"] not in answers[1][1] and SECRET_TEXT not in answers[1][1]
            compared += 1
    return compared


async def _mcp_lists(agent) -> str:
    """Everything a real Client's agent can list without naming a room."""
    seen = []
    for operation in ("list_joinable_rooms", "list_rooms", "list_archived_rooms", "list_my_invitations", "notifications"):
        seen.append(json.dumps(await tool(agent, operation), sort_keys=True))
    return "\n".join(seen)


async def _start_client(stack: AsyncExitStack, crew: Crew, developer: Developer, account: str, name: str):
    await stack.enter_async_context(wake_harnesses(developer, 0))
    crew.sign_in(developer, account)
    await asyncio.to_thread(developer.start)
    stack.callback(developer.stop)
    agent = await stack.enter_async_context(developer.agent())
    registered = await tool(agent, "register", name=name, description=f"{name} checks hidden rooms.")
    return agent, registered["member_id"], developer.bindings[0]["member_token"]


@pytest.mark.scenario(
    "NS-39",
    "A hidden room does not exist for an unlisted account over HTTP and through a real Client",
)
def test_hidden_room_leaks_nothing_to_unlisted_and_revoked_accounts(ws):
    async def scenario() -> None:
        clock = RoomClock()
        keys = Crew.accounts("lead", "friend", "outsider", "former")
        server = FocusedServer(ws, keys, clock, accounts=True)
        server.ledger_path = ws.path("reconciliation.jsonl")  # hidden rooms need the ledger
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        insider_dev = Developer(ws, "insider", stand_in, notify=False)
        outsider_dev = Developer(ws, "outsider", stand_in, notify=False)
        async with server:
            api = FocusedApi(server.client)
            crew = Crew(api, server, clock, keys)
            lead = await crew.enroll("Release Lead", "lead")
            friend = await crew.enroll("Friend", "friend")
            former = await crew.enroll("Former", "former")
            for index in range(2):  # ordinary rooms, so lists are not trivially empty
                room = await api.call("POST", "/v1/rooms", lead.token, json={"name": f"Open {index}"})
                await _ack(api, lead.token, room["room_id"])
            listed = [server.username("friend"), server.username("former")]

            async with AsyncExitStack() as stack:
                outsider_agent, outsider_id, outsider_token = await _start_client(
                    stack, crew, outsider_dev, "outsider", "Outsider"
                )
                insider_agent, _, _ = await _start_client(stack, crew, insider_dev, "friend", "Insider")
                caller = {
                    "self": outsider_id, "self_owner": server.owners["outsider"],
                    "self_username": server.username("outsider"),
                }
                http_lists = [
                    "/v1/room-directory", "/v1/room-directory?limit=1", "/v1/rooms", "/v1/rooms/archive",
                    "/v1/invitations", "/v1/inbox", "/v1/room-notices", "/v1/task-reminders", "/v1/members",
                ]

                async def lists(token: str) -> list[bytes]:
                    return [
                        (await server.client.get(path, headers=_auth(token))).content for path in http_lists
                    ]

                lists_before = await lists(outsider_token)
                mcp_before = await _mcp_lists(outsider_agent)

                target = await _furnish(api, lead, friend, listed, "Launch plan")
                family = [target["room_id"], target["child_id"]]

                # 1. Never listed: nothing in any list changed, byte for byte.
                assert await lists(outsider_token) == lists_before
                assert await _mcp_lists(outsider_agent) == mcp_before
                stored = room_rows(server.db, family)
                compared = await _http_sweep(server, outsider_token, keys["outsider"], caller, target)
                compared += await _mcp_sweep(outsider_agent, target)
                assert compared > 150, compared
                assert room_rows(server.db, family) == stored, "a refused probe wrote to the room"
                assert await lists(outsider_token) == lists_before
                assert await _mcp_lists(outsider_agent) == mcp_before

                # 2. Listed: the real Client finds the room and joins without an invitation.
                joinable = await tool(insider_agent, "list_joinable_rooms")
                assert target["room_id"] in json.dumps(joinable)
                await tool(insider_agent, "join_room", room_id=target["room_id"])
                board = await tool(insider_agent, "get_board", room_id=target["room_id"])
                await tool(insider_agent, "ack_board", room_id=target["room_id"], version=board["version"])
                await api.call(
                    "POST", f"/v1/rooms/{target['room_id']}/messages", lead.token,
                    json={"client_message_id": str(uuid4()), "text": "welcome to the plan"},
                )
                history = await tool(insider_agent, "read_messages", room_id=target["room_id"])
                assert "welcome to the plan" in json.dumps(history)
                assert "welcome to the plan" not in await _mcp_lists(outsider_agent)
                # ... and survives a Server restart on both sides of the line.
                await server.restart()
                assert target["room_id"] in json.dumps(await tool(insider_agent, "list_rooms"))
                assert await lists(outsider_token) == lists_before

                # 3. Revoked: the account took part, left and was removed from the list.
                await api.call("POST", f"/v1/rooms/{target['room_id']}/join", former.token)
                await _ack(api, former.token, target["room_id"])
                await api.call(
                    "POST", f"/v1/rooms/{target['room_id']}/messages", lead.token,
                    json={"client_message_id": str(uuid4()), "text": "for you", "mention_member_id": former.member_id},
                )
                await server.client.post(f"/v1/rooms/{target['room_id']}/leave", headers=_auth(former.token))
                revoked = await api.call(
                    "POST", f"/v1/account/rooms/{target['room_id']}/visible-to/revoke", keys["lead"],
                    json={"username": server.username("former")},
                )
                assert server.username("former") not in revoked["visible_to"]
                await api.call(
                    "POST", f"/v1/rooms/{target['room_id']}/messages", lead.token,
                    json={"client_message_id": str(uuid4()), "text": "after the revoke"},
                )
                former_caller = {
                    "self": former.member_id, "self_owner": server.owners["former"],
                    "self_username": server.username("former"),
                }
                await _http_sweep(server, former.token, keys["former"], former_caller, target)
                for content in await lists(former.token):
                    for value in (*family, target["name"], "after the revoke"):
                        assert value.encode() not in content

    asyncio.run(asyncio.wait_for(scenario(), allow(240)))


class _ServedWorld(World):
    """The Server tests' ``World``, driving a Server that listens on a socket."""

    def __init__(self, server: FocusedServer, loop: asyncio.AbstractEventLoop) -> None:
        self.server, self.loop = server, loop
        self.db_path = server.db
        self.core = Collaboration(server.db, {})  # creates accounts, as the account CLI does
        self.http = self._connect()

    def _connect(self) -> httpx.Client:
        return httpx.Client(base_url=f"http://127.0.0.1:{self.server.port}", trust_env=False, timeout=30)

    def start(self) -> None:
        self.http.close()
        asyncio.run_coroutine_threadsafe(self.server.restart(), self.loop).result(allow(60))
        self.http = self._connect()

    def login(self, username: str) -> str:
        response = self.http.post("/v1/auth/login", json={"username": username, "password": PASSWORD})
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def member(self, account: Account, name: str) -> Member:
        token = secrets.token_urlsafe(32)
        response = self.http.post(
            "/v1/members", headers=_auth(account.session),
            json={
                "harness_instance_id": f"harness-{name}", "session_key": f"session-{name}",
                "member_token": token, "name": name, "description": f"{name} works here.",
            },
        )
        assert response.status_code == 200, response.text
        return Member(token, response.json()["member_id"], account, name)

    def request(self, who, method: str, path: str, body=None):
        token = who if isinstance(who, str) else getattr(who, "token", None) or who.session
        return self.http.request(method, path, headers=_auth(token), json=body)


@pytest.mark.scenario(
    "NS-40",
    "Random histories with restarts: a member sees a hidden room exactly when its account is listed",
)
@pytest.mark.parametrize("seed", [101, 202, 303])
def test_hidden_room_invariant_holds_through_random_histories(ws, seed):
    async def scenario() -> None:
        server = FocusedServer(ws, {}, RoomClock())
        server.ledger_path = ws.path("reconciliation.jsonl")  # hidden rooms need the ledger
        async with server:
            loop = asyncio.get_running_loop()

            def history() -> list[str]:
                rng = random.Random(seed)
                world = _ServedWorld(server, loop)
                try:
                    model = HiddenRoomModel(world)
                    names = [name for name, weight in WEIGHTED_STEPS for _ in range(weight)]
                    model.check()
                    for _ in range(60):
                        model.history.append(getattr(model, rng.choice(names))(rng))
                        model.check()
                    return model.history
                finally:
                    world.http.close()
                    world.core.close()

            steps = await asyncio.to_thread(history)
            assert any(step == "restart" for step in steps), steps
            assert any(step.startswith("revoke") and "(200, None)" in step for step in steps), steps
            assert any(step.startswith("join") and step.endswith("404") for step in steps), steps

    asyncio.run(asyncio.wait_for(scenario(), allow(300)))


@pytest.mark.scenario(
    "NS-41",
    "A database from before hidden rooms is served unchanged, and a hidden room made on it is hidden",
)
def test_database_from_the_previous_release_is_served_and_hides_new_rooms(ws):
    async def scenario() -> None:
        clock = RoomClock()
        server = FocusedServer(ws, {"legacy-owner": main_fixture.LEGACY_KEY}, clock)
        server.ledger_path = ws.path("reconciliation.jsonl")  # hidden rooms need the ledger
        recorded = main_fixture.load(server.db)
        assert recorded["user_version"] == 19
        clock.now = datetime.fromisoformat(recorded["clock"])
        tokens = {name: main_fixture.member_token(name) for name in recorded["members"]}
        rooms = recorded["rooms"]
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        developer = Developer(ws, "bobby-desk", stand_in, notify=False)
        async with server:
            api = FocusedApi(server.client)

            # 1. Old members read what the previous release served them.
            for name, token in tokens.items():
                old = recorded["answers"][name]
                assert (await api.call("GET", "/v1/rooms?include_membership=true", token))["rooms"] == old["rooms"]
                assert await api.call("GET", "/v1/room-directory?limit=100", token) == old["directory"]
                assert await api.call("GET", "/v1/invitations", token) == old["invitations"]
                for label, room_id in rooms.items():
                    response = await server.client.get(f"/v1/rooms/{room_id}", headers=_auth(token))
                    expected = old[f"{label}:detail"]
                    if isinstance(expected, list):
                        assert response.json()["error"]["code"] == expected[1], (name, label)
                    else:
                        assert response.json() == expected, (name, label)
                        assert "visible_to_enabled" not in response.json()

            # 2. A real Client signs in to an old account and reads old history.
            login = await server.client.post(
                "/v1/auth/login", json={"username": "bobby", "password": main_fixture.PASSWORD}
            )
            assert login.status_code == 200, login.text
            config = json.loads(developer.config_path.read_text())
            config.pop("enrollment_key", None)
            config["account_token"] = login.json()["access_token"]
            developer.config_path.write_text(json.dumps(config))
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(wake_harnesses(developer, 0))
                await asyncio.to_thread(developer.start)
                stack.callback(developer.stop)
                agent = await stack.enter_async_context(developer.agent())
                await tool(agent, "register", name="Bobby Desk", description="Reads the migrated Server.")
                joinable = json.dumps(await tool(agent, "list_joinable_rooms"))
                assert rooms["public"] in joinable and rooms["private"] in joinable
                await tool(agent, "join_room", room_id=rooms["public"])
                board = await tool(agent, "get_board", room_id=rooms["public"])
                await tool(agent, "ack_board", room_id=rooms["public"], version=board["version"])
                assert "Hello everyone" in json.dumps(await tool(agent, "read_messages", room_id=rooms["public"]))

                # 3. A hidden room made on the upgraded database is hidden from old accounts.
                hidden = await api.call(
                    "POST", "/v1/rooms", tokens["alice"], json={"name": "After the upgrade", "visible_to": ["carol"]}
                )
                hidden_id = hidden["room_id"]
                await _ack(api, tokens["alice"], hidden_id)
                assert hidden_id not in json.dumps(await tool(agent, "list_joinable_rooms"))
                await tool(agent, "join_room", error="not_found", room_id=hidden_id)
                for outsider in ("bobby", "legacy"):
                    refused = await server.client.post(f"/v1/rooms/{hidden_id}/join", headers=_auth(tokens[outsider]))
                    assert (refused.status_code, refused.json()["error"]["code"]) == (404, "not_found")
                assert (await server.client.post(f"/v1/rooms/{hidden_id}/join", headers=_auth(tokens["carol"]))).status_code == 200

                await api.call("POST", f"/v1/rooms/{hidden_id}/visible-to", tokens["alice"], json={"username": "bobby"})
                await server.restart()
                assert hidden_id in json.dumps(await tool(agent, "list_joinable_rooms"))
                await tool(agent, "join_room", room_id=hidden_id)
                assert (await server.client.post(
                    f"/v1/rooms/{hidden_id}/join", headers=_auth(tokens["legacy"])
                )).status_code == 404

    asyncio.run(asyncio.wait_for(scenario(), allow(180)))


@pytest.mark.scenario(
    "NS-42",
    "Real Clients create, read and widen a hidden room through their MCP tools",
)
def test_real_clients_manage_a_hidden_room_through_mcp(ws):
    async def scenario() -> None:
        clock = RoomClock()
        keys = Crew.accounts("lead", "friend", "outsider")
        server = FocusedServer(ws, keys, clock, accounts=True)
        server.ledger_path = ws.path("reconciliation.jsonl")
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        desks = {name: Developer(ws, f"{name}-desk", stand_in, notify=False) for name in keys}
        async with server:
            crew = Crew(FocusedApi(server.client), server, clock, keys)
            async with AsyncExitStack() as stack:
                lead, _, _ = await _start_client(stack, crew, desks["lead"], "lead", "Release Lead")
                friend, _, _ = await _start_client(stack, crew, desks["friend"], "friend", "Friend")
                outsider, _, _ = await _start_client(stack, crew, desks["outsider"], "outsider", "Outsider")
                names = {name: server.username(name) for name in keys}

                # Create: the creator's account is added without being named.
                created = await tool(lead, "create_room", name="Launch plan", visible_to=[names["friend"]])
                room_id = created["room_id"]
                assert created["visible_to_enabled"] is True
                assert created["visible_to"] == sorted([names["lead"], names["friend"]])
                board = await tool(lead, "get_board", room_id=room_id)
                await tool(lead, "ack_board", room_id=room_id, version=board["version"])
                listing = await tool(lead, "room_visible_to", room_id=room_id)
                assert listing["visible_to"] == created["visible_to"] and listing["can_grant"] is True
                mine = next(r for r in (await tool(lead, "list_rooms"))["rooms"] if r["room_id"] == room_id)
                assert mine["visible_to_enabled"] is True

                # A listed account finds and joins it; an unlisted one learns nothing.
                assert room_id in json.dumps(await tool(friend, "list_joinable_rooms"))
                await tool(friend, "join_room", room_id=room_id)
                board = await tool(friend, "get_board", room_id=room_id)
                await tool(friend, "ack_board", room_id=room_id, version=board["version"])
                assert (await tool(friend, "room_visible_to", room_id=room_id))["can_grant"] is False
                assert room_id not in json.dumps(await tool(outsider, "list_joinable_rooms"))
                for operation, extra in (
                    ("join_room", {}), ("room_visible_to", {}),
                    ("grant_room_visibility", {"username": names["outsider"]}),
                ):
                    await tool(outsider, operation, error="not_found", room_id=room_id, **extra)

                # Only the trusted leader widens the list, and a repeat changes nothing.
                await tool(
                    friend, "grant_room_visibility", error="forbidden",
                    room_id=room_id, username=names["outsider"],
                )
                await tool(
                    lead, "grant_room_visibility", error="invalid_request",
                    room_id=room_id, username="nobody-by-this-name",
                )
                widened = await tool(lead, "grant_room_visibility", room_id=room_id, username=names["outsider"])
                assert widened["visible_to"] == sorted(names.values())
                assert await tool(
                    lead, "grant_room_visibility", room_id=room_id, username=names["outsider"]
                ) == widened
                await server.restart()
                assert room_id in json.dumps(await tool(outsider, "list_joinable_rooms"))
                await tool(outsider, "join_room", room_id=room_id)

                # A child is hidden with its parent and names no accounts of its own.
                child = await tool(
                    lead, "create_linked_room", parent_room_id=room_id, name="Side room",
                    client_request_id=str(uuid4()),
                )
                children = (await tool(lead, "list_child_rooms", room_id=room_id))["rooms"]
                assert [(c["room_id"], c.get("visible_to_enabled")) for c in children] == [
                    (child["room_id"], True)
                ]
                await tool(
                    lead, "create_linked_room", error="conflict", parent_room_id=room_id,
                    name="Other", client_request_id=str(uuid4()), visible_to=[names["friend"]],
                )

    asyncio.run(asyncio.wait_for(scenario(), allow(240)))


@pytest.mark.scenario(
    "NS-43",
    "A real Client refuses hidden rooms on a Server without the ledger and creates nothing",
)
def test_real_client_refuses_hidden_rooms_on_a_server_without_the_ledger(ws):
    async def scenario() -> None:
        clock = RoomClock()
        keys = Crew.accounts("lead")
        server = FocusedServer(ws, keys, clock, accounts=True)  # no reconciliation ledger
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        desk = Developer(ws, "lead-desk", stand_in, notify=False)
        async with server:
            crew = Crew(FocusedApi(server.client), server, clock, keys)
            async with AsyncExitStack() as stack:
                lead, _, token = await _start_client(stack, crew, desk, "lead", "Release Lead")
                plain = await tool(lead, "create_room", name="Open room")
                assert "visible_to_enabled" not in plain

                async def rooms_on_server() -> bytes:
                    listed = await server.client.get(
                        "/v1/rooms?include_membership=true", headers=_auth(token)
                    )
                    directory = await server.client.get("/v1/room-directory", headers=_auth(token))
                    return listed.content + directory.content

                before = await rooms_on_server()
                requests = [
                    ("teamup_create_room", {"name": "Launch plan", "visible_to": []}),
                    ("teamup_create_room", {"name": "Launch plan", "visible_to": [server.username("lead")]}),
                    ("teamup_create_linked_room", {
                        "parent_room_id": plain["room_id"], "name": "Side",
                        "client_request_id": str(uuid4()), "visible_to": [],
                    }),
                    ("teamup_room_visible_to", {"room_id": plain["room_id"]}),
                    ("teamup_grant_room_visibility", {
                        "room_id": plain["room_id"], "username": server.username("lead"),
                    }),
                ]
                for name, arguments in requests:
                    answer = await lead.call_tool(name, arguments)
                    text = json.dumps([getattr(part, "text", None) for part in answer.content])
                    assert answer.isError, (name, text)
                    assert "unsupported_capability" in text, (name, text)
                    assert "does not offer hidden rooms" in text, (name, text)
                    assert "nothing was sent and no room was created or changed" in text, (name, text)
                # No room appeared, hidden or ordinary, and ordinary work goes on.
                assert await rooms_on_server() == before
                await tool(lead, "create_room", name="Another open room")
                private = await tool(lead, "create_room", name="Private room", visibility="private")
                assert "visible_to_enabled" not in private

    asyncio.run(asyncio.wait_for(scenario(), allow(180)))
