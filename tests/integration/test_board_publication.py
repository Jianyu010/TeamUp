"""Agents publish the Board through MCP (docs/modules/mcp-client-v1.md#board-publication-590).

The MCP adapter, Client coordinator, durable command store and Server Gateway run
in one process with a controlled clock. The only seam is the HTTP transport, which
can act just before a room command reaches the Server or lose its reply afterwards.
"""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from teamup_client._config import Binding
from teamup_client._notices import open_store
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import open_room_store
from teamup_client._upstream import Upstream
from teamup_client.main import build_coordinator
from teamup_mcp import main as mcp_main
from teamup_server.main import create_app

PASSWORD = "a sufficiently long password"
EDIT = {"rules": "New rules", "protocol": "New protocol"}


class Transport(httpx.AsyncBaseTransport):
    def __init__(self, app):
        self._server = httpx.ASGITransport(app=app)
        self.writes = []  # Every POST that could publish a Board.
        self.before_command = None
        self.lose_reply = False
        self.hidden_kind = None

    async def handle_async_request(self, request):
        path = request.url.path
        command = request.method == "POST" and path == "/v1/room-commands"
        if command and self.before_command is not None:
            action, self.before_command = self.before_command, None
            await action()
        response = await self._server.handle_async_request(request)
        if command or (request.method == "POST" and path.endswith("/board")):
            self.writes.append((path, json.loads(request.content)))
        if command and self.lose_reply:
            assert response.status_code == 200
            self.lose_reply = False
            raise httpx.ReadError("reply lost")
        if self.hidden_kind is not None and path == "/v1/sync/capabilities":
            body = json.loads(await response.aread())
            body["commands"].remove(self.hidden_kind)
            return httpx.Response(200, json=body)
        return response


class World:
    def __init__(self, root, monkeypatch):
        self.root = root
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.app = create_app(
            root / "server.sqlite3", clock=lambda: self.now, leadership_deaf_grace=0
        )
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://teamup.test/v1"
        )
        self.coordinators = {}
        self.accounts = {}
        self.tokens = {}

        async def call(socket_path, binding_key, method, params, session=None):
            return await self.coordinators[socket_path].execute(
                binding_key, method, params, session
            )

        monkeypatch.setattr(mcp_main, "call", call)

    def sign_up(self, name):
        from teamup_server.collaboration import Collaboration

        store = Collaboration(self.root / "server.sqlite3", {}, clock=lambda: self.now)
        store.create_account(name, PASSWORD)
        self.accounts[name] = store.login(name, PASSWORD)["access_token"]
        self.tokens[name] = secrets.token_urlsafe(32)

    async def api(self, method, path, token, body=None, query=None):
        response = await self.http.request(
            method, path, headers={"Authorization": f"Bearer {token}"}, json=body, params=query
        )
        assert response.status_code == 200, response.text
        return response.json()

    @asynccontextmanager
    async def agent(self, name):
        """One Client with one session, over its own persistent stores."""
        if name not in self.accounts:
            self.sign_up(name)
        home = self.root / name
        home.mkdir(mode=0o700, exist_ok=True)
        socket_path = home / "client.sock"
        config = SimpleNamespace(
            server_url="http://teamup.test", account_token=self.accounts[name],
            enrollment_key=None, installs=(),
            bindings=(Binding("key", self.tokens[name], "install", name),),
        )
        transport = Transport(self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://teamup.test") as http:
            upstream = Upstream([http], http)
            with open_store(socket_path) as notices, open_room_store(socket_path) as rooms:
                client = build_coordinator(config, upstream, notices, None, None, {})
                client.set_room_commands(
                    RoomCommands(rooms, upstream.request, client.binding_current)
                )
                self.coordinators[str(socket_path)] = client
                server = mcp_main.create_mcp(
                    str(socket_path), "key", identity_source="standalone"
                )
                async with create_connected_server_and_client_session(server) as session:
                    yield Agent(self, name, session, transport)

    async def beat(self, *agents):
        for agent in agents:
            await self.api("POST", "/presence/heartbeat", agent.token)

    async def room(self, leader, *members):
        """A public room whose trusted pool holds every member's account."""
        for agent in (leader, *members):
            agent.member_id = (
                await agent.tool("register", name=agent.name, description="Tests the Board.")
            )["member_id"]
        await self.beat(leader, *members)
        room_id = (await leader.tool("create_room", name="Board", rules="Old rules",
                                     protocol="Old protocol"))["room_id"]
        pool = await self.api("GET", f"/rooms/{room_id}/trusted-pool", leader.token)
        owners = [
            (await self.api("GET", "/auth/capabilities", self.accounts[agent.name],
                            query={"include_owner": "true"}))["owner_id"]
            for agent in members
        ]
        if owners:
            await self.api(
                "POST", f"/account/rooms/{room_id}/trusted-pool", self.accounts[leader.name],
                {"policy_revision": pool["policy_revision"], "add_owner_ids": owners,
                 "remove_owner_ids": []},
            )
        for agent in members:
            await agent.tool("join_room", room_id=room_id)
        for agent in (leader, *members):
            assert await agent.acknowledge(room_id) == 1
        return room_id

    async def handoff(self, room_id, source, target):
        """Move leadership between two members directly on the Server."""
        await self.beat(source, target)
        [row] = [
            row for row in (await self.api(
                "GET", f"/rooms/{room_id}/members", source.token,
                query={"include_membership": "true"},
            ))["members"] if row["member_id"] == target.member_id
        ]
        epoch = (await self.api(
            "GET", f"/rooms/{room_id}/leadership/candidates", source.token
        ))["leadership_epoch"]
        await self.api(
            "POST", f"/rooms/{room_id}/leadership/handoff", source.token,
            {"leadership_epoch": epoch, "mode": "choose", "member_id": target.member_id,
             "membership_id": row["membership_id"]},
        )

    async def board(self, room_id, agent):
        view = await self.api("GET", f"/rooms/{room_id}/board/view", agent.token)
        return view["version"], view["rules"], view["protocol"]


class Agent:
    def __init__(self, world, name, session, transport):
        self.name, self.session, self.transport = name, session, transport
        self.token = world.tokens[name]
        self.member_id = None

    async def tool(self, method, error=None, **arguments):
        response = await self.session.call_tool(f"teamup_{method}", arguments)
        if error is not None:
            assert response.isError, response.content
            assert response.content[0].text.split(":")[0] == error
            return None
        assert not response.isError, response.content
        return response.structuredContent

    async def acknowledge(self, room_id):
        board = await self.tool("get_board", room_id=room_id)
        await self.tool("ack_board", room_id=room_id, version=board["version"])
        return board["version"]


OLD = (1, "Old rules", "Old protocol")
NEW = (2, *EDIT.values())


@pytest.fixture
def run(tmp_path, monkeypatch):
    def start(scenario):
        async def main():
            world = World(tmp_path, monkeypatch)
            async with world.http:
                await scenario(world)

        asyncio.run(asyncio.wait_for(main(), 30))

    return start


def test_leader_publishes_and_members_must_acknowledge_the_new_version(run):
    async def scenario(world):
        async with world.agent("leader") as leader, world.agent("worker") as worker:
            room = await world.room(leader, worker)
            published = await leader.tool(
                "publish_board", room_id=room, expected_version=1, **EDIT
            )
            assert published == {"room_id": room, "version": 2, **EDIT, "can_edit": True}
            assert await world.board(room, worker) == NEW
            # It went through the durable command alone.
            path, body = leader.transport.writes[-1]
            assert (path, body["kind"]) == ("/v1/room-commands", "publish_board")
            assert not [path for path, _ in leader.transport.writes if path.endswith("/board")]
            # Publishing acknowledges for nobody, including the publisher.
            for agent in (leader, worker):
                await agent.tool("read_messages", error="board_ack_required", room_id=room)
                assert await agent.acknowledge(room) == 2
            messages = (await worker.tool("read_messages", room_id=room))["messages"]
            [line] = [
                row for row in messages
                if (row.get("system") or {}).get("kind") == "board_published"
            ]
            assert line["system"] == {
                "kind": "board_published", "version": 2, "member_id": leader.member_id
            }
            assert "Board version 2 published by leader. Read and acknowledge it." in line["text"]

    run(scenario)


def test_an_ordinary_member_is_refused_by_the_server(run):
    async def scenario(world):
        async with world.agent("leader") as leader, world.agent("worker") as worker:
            room = await world.room(leader, worker)
            sent = len(worker.transport.writes)
            await worker.tool(
                "publish_board", error="forbidden", room_id=room, expected_version=1, **EDIT
            )
            # The refusal is the Server's answer, not a local guess.
            assert [body["kind"] for _, body in worker.transport.writes[sent:]] == ["publish_board"]
            assert await world.board(room, leader) == OLD

    run(scenario)


def test_a_deputy_publishes_only_while_acting_for_the_leader(run):
    async def scenario(world):
        async with world.agent("leader") as leader, world.agent("deputy") as deputy:
            room = await world.room(leader, deputy)
            [row] = [
                row for row in (await leader.tool("list_room_members", room_id=room))["members"]
                if row["member_id"] == deputy.member_id
            ]
            await leader.tool(
                "appoint_room_deputy", room_id=room, leadership_epoch=1,
                member_id=deputy.member_id, membership_id=row["membership_id"],
            )
            await deputy.tool(
                "publish_board", error="forbidden", room_id=room, expected_version=1, **EDIT
            )
            assert await world.board(room, leader) == OLD

            world.now += timedelta(seconds=46)  # Past heartbeat freshness.
            await world.beat(deputy)
            assert (await deputy.tool(
                "publish_board", room_id=room, expected_version=1, **EDIT
            ))["version"] == 2

            await world.beat(leader)
            await deputy.tool(
                "publish_board", error="forbidden", room_id=room, expected_version=2,
                rules="Later", protocol="Later",
            )
            assert await world.board(room, leader) == NEW

    run(scenario)


def test_a_stale_version_changes_nothing(run):
    async def scenario(world):
        async with world.agent("leader") as leader:
            room = await world.room(leader)
            await leader.tool("publish_board", room_id=room, expected_version=1, **EDIT)
            for version in (1, 3):
                await leader.tool(
                    "publish_board", error="conflict", room_id=room,
                    expected_version=version, rules="Stale", protocol="Stale",
                )
            assert await world.board(room, leader) == NEW

    run(scenario)


@pytest.mark.parametrize("returns, code", [(False, "forbidden"), (True, "conflict")])
def test_a_leadership_change_before_the_write_changes_nothing(run, returns, code):
    async def scenario(world):
        async with world.agent("leader") as leader, world.agent("peer") as peer:
            room = await world.room(leader, peer)

            async def change_leader():
                # The Client has already captured the command under epoch 1.
                await world.handoff(room, leader, peer)
                if returns:
                    await world.handoff(room, peer, leader)

            leader.transport.before_command = change_leader
            await leader.tool(
                "publish_board", error=code, room_id=room, expected_version=1, **EDIT
            )
            assert leader.transport.before_command is None
            assert await world.board(room, leader) == OLD

    run(scenario)


@pytest.mark.parametrize("restart", [False, True], ids=["same-client", "restarted-client"])
def test_a_lost_reply_then_a_retry_leaves_one_new_version(run, restart):
    async def scenario(world):
        async def retry(leader):
            result = await leader.tool(
                "publish_board", room_id=room, expected_version=1, **EDIT
            )
            assert result["version"] == 2
            return leader.transport.writes[-1]

        async with world.agent("leader") as leader:
            room = await world.room(leader)
            leader.transport.lose_reply = True
            await leader.tool(
                "publish_board", error="command_outcome_unknown", room_id=room,
                expected_version=1, **EDIT,
            )
            first = leader.transport.writes[-1]
            assert await world.board(room, leader) == NEW  # Committed despite the lost reply.
            if not restart:
                second = await retry(leader)
        if restart:
            async with world.agent("leader") as leader:
                second = await retry(leader)
        assert second == first  # The same operation, not a new one.
        assert await world.board(room, leader) == NEW

    run(scenario)


def test_a_server_without_the_durable_command_is_never_written_to(run):
    async def scenario(world):
        async with world.agent("leader") as leader:
            room = await world.room(leader)
            leader.transport.hidden_kind = "publish_board"
            sent = len(leader.transport.writes)
            await leader.tool(
                "publish_board", error="unsupported_capability", room_id=room,
                expected_version=1, **EDIT,
            )
            assert leader.transport.writes[sent:] == []
            assert await world.board(room, leader) == OLD

    run(scenario)
