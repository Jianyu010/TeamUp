"""NS-39 to NS-44: hidden rooms (docs/modules/room-visibility.md) on a real Server.

- NS-39: a hidden room does not exist for an account that is not listed. Every HTTP
  route that names a room, taken from the published route list, and every MCP tool
  that takes a room, or only a member, DM or event ID, taken from the real Client's tool
  list, answers the same for the
  hidden room and for an unused ID. A member of a listed account finds and joins the
  room through its real Client. A revoked account is back to the unused-ID answers.
- NS-40: seeded random histories of grants, revokes, joins, departures, removals,
  retirements, enrollments, trust changes, revivals and Server restarts, checked against a
  model after every step: a member sees the room exactly when its account is listed, and
  an agent's grant gives a revoked account no trust back in a closed child and lifts no
  fence. One fixed history opens the room and hides it again.
- NS-41: a database written by the release before hidden rooms is served by this
  Server: its old members get the answers that release gave, a real Client signs in
  to an old account and reads old history, and a hidden room made afterwards is hidden.
- NS-42: real Clients create, read and widen a hidden room through their MCP tools.
- NS-43: a real Client against a Server that runs without its reconciliation ledger
  refuses hidden-room requests in plain words, sends nothing and creates no room.
- NS-45: a person creates, widens and narrows a hidden room with `teamup-client rooms`, and
  the revoked account's real Client deletes what it stored about the room.
- NS-44: the same comparison as NS-39 for hidden rooms in every state (open, closed,
  lease expired, waiting for the purge, stopped in the middle of it, purged, revived) and for every kind of outsider
  (two members of a never-listed account, a member without an account, a revoked account
  and its members), over room IDs in bodies and under other names, durable commands,
  event, notice and reminder IDs, wrong tokens and every list.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager, closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from teamup_client._console_cache import open_console_cache
from teamup_core import collaboration
from teamup_server.collaboration import Collaboration

from tests._private import private_data_dir
from tests.fixtures.room_visibility import make_main_database as main_fixture
from tests.scenarios._focused_rooms import (
    MAINTENANCE_CADENCE,
    FocusedApi,
    FocusedServer,
    RoomClock,
)
from tests.scenarios._leadership import Crew
from tests.scenarios._stack import Developer, allow, clean_env, command, tool
from tests.scenarios._wake import wake_harnesses
from tests.server.src.teamup_server.visibility_sweep import (
    Unused,
    furnish,
    lists_naming_rooms,
    own_room,
    sweep,
    sweep_commands,
    sweep_other_names,
    sweep_retired_archive,
    sweep_server_ids,
    sweep_through_own_room,
    sweep_wrong_tokens,
)
from tests.server.src.teamup_server.visibility_world import (
    ACCOUNT_SESSION_ROUTES,
    FIXED_HISTORIES,
    GHOST,
    MEMBERSHIP,
    OPERATOR_PREFIXES,
    PASSWORD,
    TIME,
    Account,
    HiddenRoomModel,
    Member,
    World,
    room_requests,
    room_rows,
    run_history,
    run_script,
    unexercised,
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
            human = template.startswith("/v1/account/") or route in ACCOUNT_SESSION_ROUTES
            token = account_token if human else member_token
            member_id = caller["self"] if route in ACCOUNT_SESSION_ROUTES else target["member_id"]
            for query, body in table[route]:
                answers = []
                for room_id in (str(uuid4()), hidden_id):
                    path = template.format(
                        room_id=room_id, task_id=target["task_id"], member_id=member_id,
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
                assert status not in (401, 422), (
                    f"{route} {query} was rejected for its token or shape, not for the room: {content!r}"
                )
                assert status != 200 or route.endswith("/leave"), (route, content)
                assert target["name"].encode() not in content and SECRET_TEXT.encode() not in content
                compared += 1
    return compared


def _tool_arguments(name: str, schema: dict, room_id: str, target: dict) -> dict:
    """Well-formed arguments for an MCP tool that takes a room, built from its schema."""
    arguments: dict = {}
    properties = schema.get("properties", {})
    for key in [*schema.get("required", []), *(
        k for k in properties if k.endswith("room_id") or k == "add_owner_ids"  # a change needs one
    )]:
        prop = properties[key]
        if key in arguments:
            continue
        if key.endswith("room_id"):
            arguments[key] = room_id
        elif key in ("member_id", "receiver_member_id", "task_id", "invitation_id", "offer_id"):
            arguments[key] = target[key]
        elif key == "membership_id":
            arguments[key] = MEMBERSHIP
        elif key == "add_owner_ids":
            arguments[key] = [GHOST]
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
            assert "invalid_request" not in answers[1][1], (
                f"{item.name} was rejected for its shape, not for the room: {answers[1]}"
            )
            assert target["name"] not in answers[1][1] and SECRET_TEXT not in answers[1][1]
            compared += 1
    return compared


async def _mcp_sweep_other_ids(agent, target: dict, own_room_id: str, event_id: int) -> int:
    """The tools that take a member, DM or event ID and no room, and a reply to an event."""
    unused_event = 2**40
    probes: list[tuple[str, tuple, dict]] = []
    for hidden_id in (target["room_id"], target["child_id"]):
        values = (str(uuid4()), hidden_id)
        probes += [
            ("open_dm", values, {"member_id": "<value>"}),
            ("connect_binding", values, {"member_id": "<value>"}),
            ("read_dm", values, {"dm_id": "<value>"}),
            ("send_dm", values, {"dm_id": "<value>", "client_message_id": str(uuid4()), "text": "probe"}),
        ]
    events = (unused_event, event_id)
    probes += [
        ("notifications", events, {"complete_event_ids": ["<value>"]}),
        ("send_message", events, {
            "room_id": own_room_id, "client_message_id": "wake-<value>", "text": "done", "wake_event_id": "<value>",
        }),
    ]
    tools = {item.name.removeprefix("teamup_"): item for item in (await agent.list_tools()).tools}
    ids = {"member_id", "dm_id", "complete_event_ids", "wake_event_id"}
    takes_an_id = {
        name for name, item in tools.items()
        if "wake_event_id" in item.inputSchema.get("properties", {})
        or (ids & set(item.inputSchema.get("properties", {}))
            and not any(key.endswith("room_id") for key in item.inputSchema["properties"]))
    }
    assert takes_an_id == {name for name, *_ in probes}, "Give the sweep a request for each such tool."

    def fill(template, value):
        if template == "<value>":
            return value
        if template == ["<value>"]:
            return [value]
        return template.replace("<value>", str(value)) if isinstance(template, str) else template

    for name, values, template in probes:
        answers = []
        for value in values:
            response = await agent.call_tool(
                f"teamup_{name}", {key: fill(part, value) for key, part in template.items()}
            )
            text = json.dumps([getattr(part, "text", None) for part in response.content], sort_keys=True)
            answers.append((response.isError, text.replace(str(value), "<value>")))
        assert answers[0] == answers[1], (name, answers)
        assert "invalid_request" not in answers[1][1], (name, answers[1])
        assert answers[1][0], (name, answers[1])
        assert target["name"] not in answers[1][1] and SECRET_TEXT not in answers[1][1]
    return len(probes)


async def _mcp_lists(agent) -> str:
    """Everything a real Client's agent can list without naming a room."""
    seen = []
    for operation in ("list_joinable_rooms", "list_rooms", "list_archived_rooms", "list_my_invitations", "notifications"):
        seen.append(json.dumps(await tool(agent, operation), sort_keys=True))
    return "\n".join(seen)


@asynccontextmanager
async def _hints(server: FocusedServer, token: str):
    """The change hints a member's open ``GET /v1/events`` stream receives, as they come."""
    received: list[str] = []
    ready = asyncio.Event()

    async def listen() -> None:
        headers = {**_auth(token), "Accept": "text/event-stream"}
        async with server.client.stream("GET", "/v1/events", headers=headers, timeout=None) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line == ": ready":
                    ready.set()
                elif line and not line.startswith(":"):
                    received.append(line)

    listener = asyncio.create_task(listen())
    try:
        await asyncio.wait_for(ready.wait(), allow(15))
        yield received
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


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
        server.allow_room_hiding = True
        server.maintenance_cadence = None  # the sweep compares stored rows; a leadership pass would change them
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        insider_dev = Developer(ws, "insider", stand_in, notify=False)
        outsider_dev = Developer(ws, "outsider", stand_in, notify=False)
        async with server:
            api = FocusedApi(server.client)
            crew = Crew(api, server, clock, keys)
            lead = await crew.enroll("Release Lead", "lead")
            friend = await crew.enroll("Friend", "friend")
            former = await crew.enroll("Former", "former")
            listener = await crew.enroll("Listener", "outsider")
            for index in range(2):  # ordinary rooms, so lists are not trivially empty
                room = await api.call("POST", "/v1/rooms", lead.token, json={"name": f"Open {index}"})
                await _ack(api, lead.token, room["room_id"])
            listed = [server.username("friend"), server.username("former")]

            async with AsyncExitStack() as stack:
                outsider_agent, outsider_id, outsider_token = await _start_client(
                    stack, crew, outsider_dev, "outsider", "Outsider"
                )
                own = (await tool(outsider_agent, "create_room", name="Outsider's room"))["room_id"]
                board = await tool(outsider_agent, "get_board", room_id=own)
                await tool(outsider_agent, "ack_board", room_id=own, version=board["version"])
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

                # The outsider's change stream stays silent while the hidden room is made and used,
                # and reports the first thing that does concern the outsider. A hint names
                # nothing, so it is identified by what the listener finds: one hint, one DM.
                dm = await api.call("POST", "/v1/dms", lead.token, json={"member_id": listener.member_id})
                every_event = "/v1/inbox?kinds=message,mention,dm"
                async with _hints(server, listener.token) as hints:
                    target = await _furnish(api, lead, friend, listed, "Launch plan")
                    await asyncio.sleep(allow(2))
                    assert not hints, hints
                    assert (await api.call("GET", every_event, listener.token))["events"] == []
                    sent = await api.call(
                        "POST", f"/v1/dms/{dm['dm_id']}/messages", lead.token,
                        json={"client_message_id": str(uuid4()), "text": "about something else"},
                    )
                    async with asyncio.timeout(allow(15)):
                        while len(hints) < 2:
                            await asyncio.sleep(0.05)
                    (event,) = (await api.call("GET", every_event, listener.token))["events"]
                    assert event["message"]["message_id"] == sent["message_id"], event
                    await asyncio.sleep(allow(2))
                    assert hints == ["event: inbox_changed", "data: {}"], hints
                family = [target["room_id"], target["child_id"]]

                # 1. Never listed: nothing in any list changed, byte for byte.
                assert await lists(outsider_token) == lists_before
                assert await _mcp_lists(outsider_agent) == mcp_before
                stored = room_rows(server.db, family)
                compared = await _http_sweep(server, outsider_token, keys["outsider"], caller, target)
                # A worker tool checks that the receiver is on the caller's own account before it
                # names the room to the Server, so any other member would end the probe too early.
                worker = {"receiver_member_id": listener.member_id, "offer_id": GHOST}
                compared += await _mcp_sweep(outsider_agent, target | worker)
                with closing(sqlite3.connect(server.db)) as connection:
                    ((event_id,),) = connection.execute(
                        "SELECT MIN(e.event_id) FROM inbox_events AS e JOIN messages AS m USING (message_id) "
                        "WHERE m.room_id = ?", (target["room_id"],),
                    ).fetchall()
                compared += await _mcp_sweep_other_ids(outsider_agent, target, own, event_id)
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


class _Advance:
    """The scenario clock with the ``advance`` of the Server tests' clock."""

    def __init__(self, clock: RoomClock) -> None:
        self._clock = clock

    def advance(self, **delta) -> None:
        self._clock.now += timedelta(**delta)


class _ServedWorld(World):
    """The Server tests' ``World``, driving a Server that listens on a socket."""

    def __init__(self, server: FocusedServer, loop: asyncio.AbstractEventLoop, clock: RoomClock) -> None:
        self.server, self.loop, self.clock = server, loop, _Advance(clock)
        self.db_path, self.prepared = server.db, {}
        # Creates accounts, as the account CLI does, and runs the private-room sweeps on
        # the scenario's clock without waiting for the Server's 15-second maintenance.
        self.core = Collaboration(
            server.db, {}, clock=lambda: clock.now, reconciliation_ledger_path=server.ledger_path
        )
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


@pytest.mark.parametrize(
    "history",
    [
        # One ID for each history: the nightly report refuses an ID that appears twice.
        pytest.param(history, id=str(history), marks=pytest.mark.scenario(
            f"NS-40.{number}",
            "Histories with restarts: a member sees a hidden room exactly when its account is listed"
            f" ({history})",
        ))
        for number, history in enumerate([102, 121, 137, *FIXED_HISTORIES], start=1)
    ],
)
def test_hidden_room_invariant_holds_through_random_histories(ws, history):
    async def scenario() -> None:
        clock = RoomClock()
        server = FocusedServer(ws, {}, clock)
        server.ledger_path = ws.path("reconciliation.jsonl")  # hidden rooms need the ledger
        server.allow_room_hiding = True
        server.maintenance_cadence = None  # the model moves the clock and runs the sweeps itself
        async with server:
            loop = asyncio.get_running_loop()

            def run() -> list[str]:
                world = _ServedWorld(server, loop, clock)
                try:
                    if isinstance(history, int):
                        return run_history(HiddenRoomModel(world), history, 60)
                    return run_script(HiddenRoomModel(world), FIXED_HISTORIES[history])
                finally:
                    world.http.close()
                    world.core.close()

            steps = await asyncio.to_thread(run)
            if isinstance(history, int):
                assert not unexercised(steps), (history, unexercised(steps), steps)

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
        server.allow_room_hiding = True
        server.maintenance_cadence = None  # the old answers are compared with nothing running in between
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
                server.maintenance_cadence = MAINTENANCE_CADENCE  # from here on as deployed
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


def _rooms_cli(developer: Developer, *arguments: str) -> tuple[int, dict]:
    """`teamup-client rooms`: its exit status, and its result or its error."""
    argv, env = command("client", developer.bin_dir)
    ran = subprocess.run(
        [*argv, "rooms", "--config", str(developer.config_path), *arguments],
        capture_output=True, text=True, env=clean_env() | env, cwd=ROOT, timeout=allow(60), check=False,
    )
    if ran.returncode:
        assert ran.stderr.startswith("{"), ran.stderr
        return ran.returncode, json.loads(ran.stderr)["error"]
    return 0, json.loads(ran.stdout)


def _stored(developer: Developer, text: str) -> set[str]:
    """The tables of the Client's databases that hold a value containing the text."""
    found = set()
    for path in sorted(developer.directory.glob("*.sqlite3")):
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                if any(text in str(value) for row in db.execute(f"SELECT * FROM {table}") for value in row):
                    found.add(table)
    return found


@pytest.mark.scenario(
    "NS-45",
    "A person manages a hidden room from the command line, and a revoked account's Client forgets it",
)
def test_the_command_line_manages_a_hidden_room_and_a_revoked_client_forgets_it(ws):
    async def scenario() -> None:
        clock = RoomClock()
        keys = Crew.accounts("lead", "friend")
        server = FocusedServer(ws, keys, clock, accounts=True)
        server.ledger_path = ws.path("reconciliation.jsonl")
        stand_in = SimpleNamespace(url=f"http://127.0.0.1:{server.port}", tls=None)
        desks = {name: Developer(ws, f"{name}-desk", stand_in, notify=False) for name in keys}
        async with server:
            crew = Crew(FocusedApi(server.client), server, clock, keys)
            async with AsyncExitStack() as stack:
                lead, _, _ = await _start_client(stack, crew, desks["lead"], "lead", "Release Lead")
                friend, friend_id, friend_token = await _start_client(
                    stack, crew, desks["friend"], "friend", "Friend"
                )
                names = {name: server.username(name) for name in keys}

                async def cli(who: str, *arguments: str) -> tuple[int, dict]:
                    return await asyncio.to_thread(_rooms_cli, desks[who], *arguments)

                binding = desks["lead"].bindings[0]
                session = (binding["harness_instance_id"], binding["session_key"])
                status, created = await cli("lead", "create-hidden", *session, "Launch plan")
                assert status == 0 and created["visible_to_enabled"] is True, created
                assert created["visible_to"] == [names["lead"]]
                room_id = created["room_id"]
                assert room_id not in json.dumps(await tool(friend, "list_joinable_rooms"))

                # Only a trusted human changes the list, and nobody else learns of the room.
                status, refused = await cli("friend", "grant", room_id, names["friend"])
                assert status == 1 and refused["code"] == "not_found", refused
                status, granted = await cli("lead", "grant", room_id, names["friend"])
                assert status == 0 and granted["visible_to"] == sorted(names.values()), granted
                status, listing = await cli("lead", "visible-to", *session, room_id)
                assert status == 0 and listing["visible_to"] == granted["visible_to"], listing

                # The friend's Client stores what a member's Client stores.
                other = (await tool(friend, "create_room", name="Own room"))["room_id"]
                await tool(friend, "join_room", room_id=room_id)
                for agent in (lead, friend):
                    board = await tool(agent, "get_board", room_id=room_id)
                    await tool(agent, "ack_board", room_id=room_id, version=board["version"])
                await asyncio.to_thread(desks["friend"].grant_wake, 0, room_id, other)
                await tool(
                    lead, "send_message", room_id=room_id, text=SECRET_TEXT,
                    client_message_id=str(uuid4()), mention_member_id=friend_id,
                )
                kept = {"notices", "room_names", "room_kinds", "member_wake_permissions"}
                await _until(lambda: kept <= _stored(desks["friend"], room_id))
                assert _stored(desks["friend"], "Launch plan")
                await _until(lambda: _stored(desks["friend"], SECRET_TEXT))
                # What the macOS Console had saved for offline use, with no Console open now.
                with open_console_cache(desks["friend"].socket_path) as cache:
                    cache.issue("scope", names["friend"])
                    cache.save("/api/workspace", "", {"rooms": [{"id": room_id, "name": "Launch plan"}]})
                    cache.save("/api/room", f"room={room_id}&session=s1", {"messages": [SECRET_TEXT]})
                assert "views" in _stored(desks["friend"], "Launch plan")

                status, refused = await cli("lead", "revoke", room_id, names["friend"])
                assert status == 1 and refused["code"] == "conflict", refused
                assert "still has a member in the room" in refused["message"]
                await tool(friend, "leave_room", room_id=room_id)
                status, revoked = await cli("lead", "revoke", room_id, names["friend"])
                assert status == 0 and revoked["visible_to"] == [names["lead"]], revoked

                # One refused read makes the Client check, and then it forgets the room.
                await tool(friend, "get_board", error="not_found", room_id=room_id)
                ids_only = {"room_departure_notices", "room_commands"}
                await _until(lambda: _stored(desks["friend"], room_id) <= ids_only)
                for content in ("Launch plan", SECRET_TEXT):
                    assert _stored(desks["friend"], content) == set()
                assert "member_wake_permissions" in _stored(desks["friend"], other)
                assert room_id not in json.dumps(await tool(friend, "list_joinable_rooms"))
                gone = await server.client.get(f"/v1/rooms/{room_id}", headers=_auth(friend_token))
                assert gone.status_code == 404
                assert "room_kinds" in _stored(desks["lead"], room_id)  # still a member

    asyncio.run(asyncio.wait_for(scenario(), allow(240)))


async def _until(condition) -> None:
    async with asyncio.timeout(allow(30)):
        while not await asyncio.to_thread(condition):
            await asyncio.sleep(0.1)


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


class _Matrix:
    """Hidden rooms in every state, and the members they must not exist for.

    alice leads and stays. The rooms led by bobby and erin close when their agents go
    away: bobby's first, so it is purged while erin's still wait in their last 24 hours.
    dave is listed everywhere, takes part, and is then revoked everywhere.
    """

    def __init__(self, root: Path) -> None:
        legacy_key = secrets.token_urlsafe(32)
        self.world = world = World(
            root, composed=True, legacy_keys={"legacy-owner": legacy_key}, stall_after=3600
        )
        accounts = {name: world.account(name) for name in ("alice", "bobby", "carol", "dave", "erin", "frank", "grace")}
        self.lead = world.member(accounts["alice"], "Lead")
        self.purge_lead = world.member(accounts["bobby"], "Purge Lead")
        self.close_lead = world.member(accounts["erin"], "Close Lead")
        self.child_lead = world.member(accounts["erin"], "Child Lead")
        self.reviver = world.member(accounts["erin"], "Reviver")  # joins no room
        # Listed in one family only, and revoked there after that family was revived.
        self.follower = world.member(accounts["grace"], "Follower")
        self.follower_two = world.member(accounts["grace"], "Follower Two")
        self.friend = world.member(accounts["frank"], "Friend")
        self.friend_two = world.member(accounts["frank"], "Friend Two")
        self.outsider = world.member(accounts["carol"], "Outsider")
        self.outsider_two = world.member(accounts["carol"], "Outsider Two")
        self.outsider_retired = world.member(accounts["carol"], "Outsider Retired")
        self.legacy = world.member(Account("", "", legacy_key), "Legacy")
        self.legacy.account = Account("", "", "")
        self.former = world.member(accounts["dave"], "Former")
        self.former_two = world.member(accounts["dave"], "Former Two")  # joins no room
        self.former_retired = world.member(accounts["dave"], "Former Retired")
        self.never_listed = (self.outsider, self.outsider_two, self.legacy)
        self.own = {
            member.member_id: own_room(world, member)
            for member in (*self.never_listed, self.former, self.former_two)
        }
        room = world.ok(self.lead, "POST", "/v1/rooms", {"name": "Open"})
        self.open_room = room["room_id"]
        world.ack(self.lead, self.open_room)
        self.rooms: dict[str, dict] = {}

    def stay(self, *members: Member, half_hours: int, leases: bool = True) -> None:
        for _ in range(half_hours):
            self.world.clock.advance(minutes=30)
            for member in members:
                self.world.core.record_leadership_heartbeat(member.token)
            # Not the inactivity sweep: these rooms close for the reason they are here for.
            self.world.core.sweep_private_rooms()
            if leases:
                self.world.core.sweep_child_rooms()

    def add_family(self, label: str, lead: Member, child_lead: Member, guest: Member) -> dict:
        """A hidden family whose child has its own leader and trusts ``guest``'s account."""
        world = self.world
        target = self.rooms[label] = furnish(
            world, lead, self.friend, self.friend_two, f"Secret {label}", child_lead
        )
        root, child = target["room_id"], target["child_id"]
        world.ok(lead, "POST", f"/v1/rooms/{root}/visible-to", {"username": guest.account.username})
        for member in (guest, self.friend):
            if member is guest:
                world.join(guest, root)
            world.join(member, child)
        pool = world.ok(child_lead, "GET", f"/v1/rooms/{child}/trusted-pool")
        world.ok(child_lead.account, "POST", f"/v1/account/rooms/{child}/trusted-pool", {
            "policy_revision": pool["policy_revision"], "add_owner_ids": [guest.account.owner_id],
        })
        return target

    def revive(self, label: str, room_id: str, reviver: Member) -> dict:
        """Revive a closed room as ``label``. The successor gives nothing to a held-out account."""
        world = self.world
        revived = world.ok(
            reviver.account, "POST", f"/v1/account/rooms/{room_id}/revive", {"member_id": reviver.member_id}
        )
        (family,) = (
            target for target in self.rooms.values() if room_id in (target["room_id"], target.get("child_id"))
        )
        self.rooms[label] = {**family, "room_id": revived["successor_room_id"]}
        del self.rooms[label]["child_id"]
        return revived

    def assert_nothing_for(self, account: Account, room_id: str) -> None:
        """No list row, trust or invitation of ``account`` in a room that a revival made."""
        for table in ("room_visible_to", "room_trusted_pool"):
            assert self.world.rows(
                f"SELECT 1 FROM {table} WHERE room_id = ? AND owner_id = ?", room_id, account.owner_id
            ) == [], table
        assert self.world.rows(
            "SELECT 1 FROM room_invitations AS i JOIN members AS m ON m.member_id = i.invitee_member_id "
            "WHERE i.room_id = ? AND m.owner_id = ?", room_id, account.owner_id,
        ) == []

    def add(self, label: str, lead: Member) -> dict:
        """A furnished hidden family that dave takes part in, revoked afterwards."""
        world, name = self.world, f"Secret {label}"
        target = self.rooms[label] = furnish(world, lead, self.friend, self.friend_two, name)
        root, child = target["room_id"], target["child_id"]
        world.ok(lead, "POST", f"/v1/rooms/{root}/visible-to", {"username": "dave"})
        world.join(self.former, root)
        world.join(self.former, child)
        world.ok(lead, "POST", f"/v1/rooms/{root}/messages", {
            "client_message_id": str(uuid4()), "text": f"{name} for you",
            "mention_member_id": self.former.member_id,
        })
        task = world.ok(lead, "POST", f"/v1/rooms/{root}/tasks", {
            "client_task_id": str(uuid4()), "title": f"{name} task",
            "addressed_member_ids": [self.former.member_id, self.friend.member_id],
        })
        for member in (self.former, self.friend):
            world.ok(member, "POST", f"/v1/rooms/{root}/tasks/{task['task_id']}/join")
        return target

    def revoke(self, label: str, lead: Member, username: str = "dave") -> None:
        self.world.ok(
            lead.account, "POST", f"/v1/account/rooms/{self.rooms[label]['room_id']}/visible-to/revoke",
            {"username": username},
        )

    def state(self, room_id: str) -> tuple:
        return self.world.rows(
            "SELECT archive_reason, purged_at IS NOT NULL FROM rooms WHERE room_id = ?", room_id
        )[0]


@pytest.mark.scenario(
    "NS-44",
    "Hidden rooms in every state do not exist for any kind of outsider, on any route",
    last=True,  # by far the longest
)
def test_hidden_rooms_in_every_state_leak_nothing_to_any_outsider(ws, progress):
    m = _Matrix(private_data_dir(ws.root, "matrix"))
    world, lead, former = m.world, m.lead, m.former
    retiring = (m.former_retired, m.outsider_retired)
    before = {member.member_id: lists_naming_rooms(world, member, retiring) for member in m.never_listed}

    # 1. Rooms that close because their trusted agents go away.
    m.add("purged", m.purge_lead)
    for label in ("closed", "revived"):
        m.add(label, m.close_lead)
    for label, leader in (("purged", m.purge_lead), ("closed", m.close_lead), ("revived", m.close_lead)):
        root = m.rooms[label]["room_id"]
        world.ok(former, "POST", f"/v1/rooms/{m.rooms[label]['child_id']}/leave")
        world.remove(leader, root, former)  # leaves a departure and a fence, then
        m.revoke(label, leader)  # the account is revoked while the room is open
    # ... and children that close while dave is still trusted in them.
    m.add_family("lost child", lead, m.close_lead, former)
    m.add_family("lost sibling", lead, m.close_lead, former)
    m.add_family("lost family", m.close_lead, m.child_lead, m.follower)
    for member in (lead, m.purge_lead, m.close_lead, m.child_lead):
        world.core.record_leadership_heartbeat(member.token)
    m.stay(lead, m.close_lead, m.child_lead, half_hours=51, leases=False)
    m.stay(lead, m.close_lead, half_hours=1, leases=False)
    m.stay(lead, half_hours=51, leases=False)
    lost = "trusted_leadership_lost"
    assert m.state(m.rooms["purged"]["room_id"]) == (lost, 1)
    assert m.state(m.rooms["closed"]["room_id"]) == (lost, 0)
    m.revive("successor", m.rooms["revived"]["room_id"], m.close_lead)
    _revive_children(m)

    # 2. Rooms closed by hand or by their lease, and rooms still open.
    m.add("lease expired", lead)
    m.stay(lead, half_hours=11)
    world.core.scan_task_reminders()  # dave is silent on the task it joined
    assert m.state(m.rooms["lease expired"]["child_id"]) == ("lease_expired", 0)
    for label in ("open", "child closed", "archived"):
        m.add(label, lead)
    command = ("leave_room", {"membership_id": _membership(m, "open", "child_id")})
    replayed = str(uuid4())
    left = world.command(former, replayed, *command, room_id=m.rooms["open"]["child_id"])
    assert left.status_code == 200, left.text
    for label in ("child closed", "archived"):
        world.ok(lead, "POST", f"/v1/rooms/{m.rooms[label]['child_id']}/archive")
    invitation = world.ok(lead, "POST", f"/v1/rooms/{m.rooms['open']['room_id']}/invitations", {
        "member_id": m.former_two.member_id, "client_request_id": str(uuid4()),
    })
    assert invitation["invitation_id"]
    world.join(m.former_retired, m.rooms["open"]["room_id"])
    for member in retiring:
        world.ok(member, "POST", "/v1/members/me/retire")
    held = _server_ids(m, former)
    assert all(held.values()), held
    for label in ("lease expired", "open", "child closed", "archived"):
        world.ok(former, "POST", f"/v1/rooms/{m.rooms[label]['room_id']}/leave")
        m.revoke(label, lead)
    world.ok(lead, "POST", f"/v1/rooms/{m.rooms['archived']['room_id']}/archive")
    # dave's membership in the child that closed first is still stored, and opens nothing.
    assert _membership(m, "child closed", "child_id")

    # Nobody sees him through it either, whatever his Client reports.
    kept = m.rooms["child closed"]["child_id"]
    world.ok(former, "POST", "/v1/presence/heartbeat", {"reachability": {"state": "ready", "rooms": [kept]}})
    for member in (lead, m.friend):
        seen = {row["member_id"] for row in world.ok(member, "GET", "/v1/presence")["members"]}
        assert former.member_id not in seen, member.name
        assert member.member_id in seen
    own = world.ok(former, "GET", "/v1/presence")["members"]
    assert {row["member_id"] for row in own} == {former.member_id}

    _stop_in_mid_purge(m)

    # 3. Every room, for every outsider: the answer for an ID that was never used.
    hidden = [
        (label, target, target[key]) for label, target in m.rooms.items()
        for key in ("room_id", "child_id") if key in target
    ]
    assert len(hidden) == 27
    stored = room_rows(world.db_path, [room_id for *_, room_id in hidden])
    ids = _server_ids(m)
    assert all(ids.values()), {kind: len(found) for kind, found in ids.items()}
    progress("prepared the rooms")
    compared = noted = 0
    for caller in (*m.never_listed, former, m.former_two):
        unused = Unused(world)  # one per caller: what a sweep sends is the caller's own
        for _, target, room_id in hidden:
            compared += sweep(world, caller, room_id, target, unused)
            compared += sweep_other_names(world, caller, room_id, m.open_room)
            if compared - noted >= 1000:
                progress(f"compared {compared}")
                noted = compared
        for label in ("open", "child closed", "closed", "purging", "purged"):
            target = m.rooms[label]
            for key in ("room_id", "child_id"):
                compared += sweep_commands(world, caller, target[key], target)
            if caller.account.session:
                compared += sweep_wrong_tokens(world, caller, target["room_id"], target)
        assert unused.recheck() > 50
        compared += sweep_server_ids(world, caller, ids)
        for label in ("open", "closed", "purging"):
            compared += sweep_through_own_room(
                world, caller, m.own[caller.member_id], m.rooms[label], ids["events"] if label == "open" else set()
            )
        progress(f"compared {compared}, all for {caller.name},")
    # The follower may read the family it took part in for its last day. It was revoked in
    # the revived root, so neither successor exists for it.
    for caller in (m.follower, m.follower_two):
        for label in ("lost family revived", "followed child"):
            target = m.rooms[label]
            compared += sweep(world, caller, target["room_id"], target)
            compared += sweep_other_names(world, caller, target["room_id"], m.open_room)
            compared += sweep_commands(world, caller, target["room_id"], target)
            for path, content in lists_naming_rooms(world, caller).items():
                assert target["room_id"].encode() not in content, (label, path, content)
    progress(f"compared {compared}")
    assert compared > 5000, compared
    assert room_rows(world.db_path, [room_id for *_, room_id in hidden]) == stored

    # 4. No list of a never-listed account changed, byte for byte.
    for member in m.never_listed:
        assert lists_naming_rooms(world, member, retiring) == before[member.member_id], member.name

    # 5. A revoked account keeps the text of its invitation DM and the receipt of its own
    #    earlier command, and nothing else.
    secrets_ = [value.encode() for *_, value in hidden] + [b"Secret "]
    for member in (former, m.former_two):
        for path, content in lists_naming_rooms(world, member).items():
            assert not [value for value in secrets_ if value in content], (member.name, path, content)
    for member in retiring:
        compared += sweep_retired_archive(world, member, [room_id for *_, room_id in hidden])
        assert b"Secret " not in world.get(member.account.session, f"/v1/members/{member.member_id}/archive").content
    (dm,) = world.ok(m.former_two, "GET", "/v1/dms")["dms"]
    assert "Secret open" in world.get(m.former_two, f"/v1/dms/{dm['dm_id']}/messages").text
    again = world.command(former, replayed, *command, room_id=m.rooms["open"]["child_id"])
    assert (again.status_code, again.json()) == (200, left.json())
    world.core.close()


def _stop_in_mid_purge(m: _Matrix) -> None:
    """A family whose 24 hours are over, and whose purge has removed a part of each room."""
    world, lead, former = m.world, m.lead, m.former
    target = m.add("purging", lead)
    rooms = (target["child_id"], target["room_id"])
    for room_id in rooms:
        for number in range(3):
            world.ok(lead, "POST", f"/v1/rooms/{room_id}/messages", {
                "client_message_id": str(uuid4()), "text": f"Secret purging {number}",
            })
    world.ok(former, "POST", f"/v1/rooms/{target['child_id']}/leave")
    world.remove(lead, target["room_id"], former)
    m.revoke("purging", lead)
    for room_id in rooms:
        world.ok(lead, "POST", f"/v1/rooms/{room_id}/archive")
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        # Their day is over now, without a sweep that would also purge the other rooms.
        connection.execute(
            "UPDATE rooms SET production_expires_us = ? WHERE room_id IN (?, ?)",
            (int(world.clock.now.timestamp() * 1_000_000) - 1, *rooms),
        )
    held = "SELECT COUNT(*) FROM messages WHERE room_id = ?"
    full = {room_id: world.rows(held, room_id)[0][0] for room_id in rooms}
    with patch.object(collaboration, "_PURGE_BATCH_ROWS", 1):
        for room_id in rooms:
            while world.rows(held, room_id)[0][0] == full[room_id]:
                with world.core._transaction(write=True) as connection:
                    assert not world.core._purge_private_room_batch(connection, room_id, world.clock.now)
    for room_id in rooms:
        assert world.rows(held, room_id)[0][0] > 0
        assert world.rows(
            "SELECT production_expires_us < 0, purged_at, frozen_visible_to IS NOT NULL FROM rooms WHERE room_id = ?",
            room_id,
        ) == [(1, None, 1)]
    world.start()  # as after a crash


def _revive_children(m: _Matrix) -> None:
    """Children revived after their root, or its successor, decided against an account."""
    world, former = m.world, m.former
    for label in ("lost child", "lost sibling"):
        assert m.state(m.rooms[label]["child_id"]) == ("trusted_leadership_lost", 0)
        assert m.state(m.rooms[label]["room_id"]) == (None, 0)
    # dave leaves one root and is removed from the other; both revoke him.
    world.ok(former, "POST", f"/v1/rooms/{m.rooms['lost child']['room_id']}/leave")
    world.remove(m.lead, m.rooms["lost sibling"]["room_id"], former)
    for label in ("lost child", "lost sibling"):
        m.revoke(label, m.lead)
        root, child = m.rooms[label]["room_id"], m.rooms[label]["child_id"]
        # One comes back as a root room, the other under its parent.
        reviver = m.reviver if label == "lost child" else m.close_lead
        revived = m.revive(f"{label} revived", child, reviver)
        assert revived["parent_room_id"] == (None if reviver is m.reviver else root)
        m.assert_nothing_for(former.account, revived["successor_room_id"])
        assert m.friend.member_id in revived["invited_member_ids"]

    # The whole family closed. The root is revived first, and its successor decides.
    family = m.rooms["lost family"]
    root_two = m.revive("lost family revived", family["room_id"], m.close_lead)["successor_room_id"]
    world.ack(m.close_lead, root_two)
    world.join(m.follower, root_two)
    world.remove(m.close_lead, root_two, m.follower)
    m.revoke("lost family revived", m.close_lead, "grace")
    child_two = m.revive("followed child", family["child_id"], m.reviver)["successor_room_id"]
    m.assert_nothing_for(m.follower.account, child_two)
    assert world.rows("SELECT owner_id FROM room_visible_to_fences WHERE room_id = ?", child_two) == [
        (m.follower.account.owner_id,)
    ]


def _membership(m: _Matrix, label: str, key: str) -> str:
    ((membership_id,),) = m.world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        m.rooms[label][key], m.former.member_id,
    )
    return membership_id


def _server_ids(m: _Matrix, owner: Member | None = None) -> dict[str, set[int]]:
    """Stored event, notice and reminder IDs that belong to hidden rooms."""
    queries = {
        "events": """
            SELECT e.event_id, e.member_id FROM inbox_events AS e JOIN messages AS m USING (message_id)
            JOIN rooms AS r ON r.room_id = m.room_id WHERE r.visible_to_enabled = 1
            UNION SELECT d.event_id, d.member_id FROM room_departures AS d
            JOIN rooms AS r USING (room_id) WHERE r.visible_to_enabled = 1
        """,
        "notices": """
            SELECT n.notice_id, n.member_id FROM room_control_notices AS n
            JOIN rooms AS r USING (room_id) WHERE r.visible_to_enabled = 1
        """,
        "reminders": """
            SELECT m.reminder_id, m.member_id FROM task_reminders AS m JOIN tasks AS t USING (task_id)
            JOIN rooms AS r ON r.room_id = t.room_id WHERE r.visible_to_enabled = 1
        """,
    }
    return {
        kind: {
            number for number, member_id in m.world.rows(sql)
            if owner is None or member_id == owner.member_id
        }
        for kind, sql in queries.items()
    }
