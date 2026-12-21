"""Short-lived Native service, real client and stdio MCP behind a fault relay."""

import asyncio
import json
from contextlib import closing, contextmanager

from teamup_core import Collaboration

from tests.scenarios._room_sync import LoopbackRelay
from tests.scenarios._stack import (
    Api,
    Developer,
    Member,
    Server,
    Workspace,
    new_secret,
    tool,
)


def terminate(proc):
    """Cut power to a disposable test process without its graceful exit handler."""
    proc.child.kill()
    assert proc.child.wait(timeout=10) != 0


class NativeDeployment:
    def __init__(self, server, relay, api, client):
        self.server = server
        self.relay = relay
        self.api = api
        self.client = client

    async def prepare(self, agent):
        registered = await tool(
            agent, "register", name="Lead", description="Owns the room"
        )
        self.lead = Member(
            registered["member_id"], self.client.bindings[0]["member_token"], "Lead"
        )
        self.peer = self.api.enroll(self.server.keys["peer"], "Peer")
        self.room = (await tool(agent, "create_room", name="Release", rules="Review"))[
            "room_id"
        ]
        board = await tool(agent, "get_board", room_id=self.room)
        await tool(agent, "ack_board", room_id=self.room, version=board["version"])
        self.api.join(self.peer, self.room)
        self.api.read_and_ack_board(self.peer, self.room)

    def tasks(self):
        return self.api.call("GET", f"/v1/rooms/{self.room}/tasks", self.lead.token)[
            "tasks"
        ]

    def restart_client(self, *, accept=()):
        self.client.stop()
        self.client.socket_path.unlink(missing_ok=True)
        self.client.start(accept=accept)


@contextmanager
def native_deployment():
    with closing(Workspace()) as ws:
        server = Server(ws, {"peer": new_secret()})
        password = new_secret()
        Collaboration(server.db, server.keys).create_account("lead", password)
        server.start()
        with (
            LoopbackRelay(server) as relay,
            closing(Api(server.url, trust_env=False)) as api,
        ):
            client = Developer(ws, "lead", relay, credentials=False, notify=False)
            profile = json.loads(client.config_path.read_text())
            profile["account_token"] = api.call(
                "POST",
                "/v1/auth/login",
                json={"username": "lead", "password": password},
            )["access_token"]
            client.config_path.write_text(json.dumps(profile))
            client.start()
            try:
                yield NativeDeployment(server, relay, api, client)
            finally:
                client.stop()


def exercise(provider, run):
    assert provider == "native"
    with native_deployment() as deployment:
        asyncio.run(asyncio.wait_for(run(deployment), timeout=90))


def exercise_external(provider, run):
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from .authority_peers import authority_peers

    async def scenario(root):
        async with authority_peers(provider, root) as peers:
            members = []
            for label, agent in (("Lead", peers.a), ("Peer", peers.b)):
                member = await tool(
                    agent, "register", name=label, description="Projection test"
                )
                members.append(member["member_id"])
                room = peers.room_id
                await tool(agent, "join_room", room_id=room)
                board = await tool(agent, "get_board", room_id=room)
                await tool(agent, "ack_board", room_id=room, version=board["version"])
            assert len(set(members)) == 2
            await run(peers, *members)

    with TemporaryDirectory(dir="/tmp") as directory:
        asyncio.run(asyncio.wait_for(scenario(Path(directory) / "profile"), timeout=90))


async def post(peers, key):
    return await tool(
        peers.a, "send_message", room_id=peers.room_id, client_message_id=key, text=key
    )


async def texts(peers):
    page = await tool(peers.b, "read_messages", room_id=peers.room_id)
    return [row["text"] for row in page["messages"] if "system" not in row]
