"""Loopback TeamUp authority with real account, Client, IPC and MCP boundaries."""

import asyncio
import json
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import uvicorn
from teamup_server.main import create_app

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH, ROOT
from tests.integration.test_loop import (
    Developer,
    available_port,
    provision_private_root,
    seed_accounts,
    tool,
    wait_for,
)


class Authority:
    """Observe HTTP operations without recording credentials or private messages."""

    def __init__(self, root, port):
        self.now = datetime.now(UTC)
        self.requests = []
        self.offline = False
        self.app = create_app(root / "server.db", clock=lambda: self.now)
        self.server = uvicorn.Server(
            uvicorn.Config(
                self,
                host="127.0.0.1",
                port=port,
                access_log=False,
                log_level="error",
                timeout_graceful_shutdown=2,
            )
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self.requests.append((scope["method"], scope["path"]))
            if self.offline:
                await send(
                    {"type": "http.response.start", "status": 503, "headers": []}
                )
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)

    def advance_hours(self, hours):
        self.now += timedelta(hours=hours)

    @contextmanager
    def running(self):
        thread = threading.Thread(target=self.server.run, daemon=True)
        thread.start()
        try:
            wait_for(lambda: self.server.started)
            yield self
        finally:
            self.server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


@contextmanager
def installation(*names):
    with tempfile.TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp"
    ) as directory:
        root = Path(directory)
        port = available_port()
        peers = [Developer(root, name, port) for name in names]
        storage = (
            provision_private_root(root / "data")
            if sys.platform == "win32"
            else root
        )
        seed_accounts(storage / "server.db", *peers)
        with Authority(storage, port).running() as authority:
            yield authority, peers


async def register(agent, name):
    member = await tool(agent, "register", name=name, description="Synthetic test peer")
    return member["member_id"]


async def board(agent, room):
    version = (await tool(agent, "get_board", room_id=room))["version"]
    await tool(agent, "ack_board", room_id=room, version=version)


async def private_room(lead):
    room = await tool(
        lead,
        "create_room",
        name="Test room",
        visibility="private",
        retention_choice="ordinary_backups",
        rules="Test",
        protocol="Test",
    )
    await board(lead, room["room_id"])
    return room["room_id"]


async def invite(lead, room, recipient, key):
    fields = {"room_id": room, "member_id": recipient, "client_request_id": key}
    receipt = await tool(lead, "invite_to_room", **fields)
    assert receipt == await tool(lead, "invite_to_room", **fields)
    return receipt["invitation_id"]


async def accept(agent, room, invitation):
    fields = {
        "room_id": room,
        "invitation_id": invitation,
        "client_request_id": "accept",
    }
    await tool(agent, "join_room", **fields)
    await board(agent, room)
    assert (await tool(agent, "binding_status"))["pending_invitations"] == 0


class Harness:
    """A disposable Claude Code receiver, with no model calls."""

    def __init__(self, developer):
        self.path = developer.config_path.parent / "receiver.sock"
        self.session_id = secrets.token_hex(8)
        self.token = secrets.token_urlsafe(24)
        self.received = []
        config = json.loads(developer.config_path.read_text())
        config["bindings"][0].update(session_key=self.session_id, harness="claude-code")
        developer.config_path.write_text(json.dumps(config))
        developer.harness = self

    async def receive(self, reader, writer):
        frames = [json.loads(line) async for line in reader]
        self.received.append(frames)
        writer.close()
        await writer.wait_closed()

    @asynccontextmanager
    async def listening(self):
        server = await asyncio.start_unix_server(self.receive, self.path)
        self.path.chmod(0o600)
        async with server:
            yield {
                "CLAUDE_CODE_SESSION_ID": self.session_id,
                "CLAUDE_CODE_MESSAGING_SOCKET": str(self.path),
                "CLAUDE_CODE_MESSAGING_TOKEN": self.token,
            }


class NativePeers:
    """Use two distinct owners. The third session can take over Bob's binding."""

    def __init__(self, authority, bob, env, harness):
        self.authority = authority
        self.bob = bob
        self.env = env
        self.received = harness.received if harness else []

    async def disconnect_b(self):
        await self.reader.aclose()

    async def reconnect_b(self):
        self.reader.enter_context(self.bob.daemon())
        self.b = await self.reader.enter_async_context(self.bob.agent(self.env))

    async def grant_wake(self, *rooms):
        self.bob.grant_wake(*rooms)

    def advance_hours(self, hours):
        self.authority.advance_hours(hours)


@asynccontextmanager
async def peers_for(provider, *, harness=False, secure_private=True):
    if provider != "native":
        from .authority_peers import authority_peers

        with tempfile.TemporaryDirectory(
            dir=None if sys.platform == "win32" else "/tmp"
        ) as directory:
            async with authority_peers(
                provider,
                Path(directory) / "profile",
                secure_private=secure_private,
                harness=harness,
            ) as peers:
                yield peers
        return

    with installation("alice", "bob", "carol") as (authority, (alice, bob, carol)):
        receiver = Harness(bob) if harness else None
        if harness:
            config = json.loads(bob.config_path.read_text())
            config["bindings"] = []
            config["installs"] = [
                {
                    "binding_key": bob.binding_key,
                    "harness_instance_id": "desktop",
                    "auto_approve": True,
                }
            ]
            bob.config_path.write_text(json.dumps(config))
        if not secure_private:
            config = json.loads(alice.config_path.read_text())
            config["secure_private"] = False
            alice.config_path.write_text(json.dumps(config))
        async with AsyncExitStack() as stack:
            env = (
                await stack.enter_async_context(receiver.listening())
                if harness
                else None
            )
            peers = NativePeers(authority, bob, env, receiver)
            peers.alice = alice
            stack.enter_context(alice.daemon())
            peers.a = await stack.enter_async_context(alice.agent())
            if secure_private:
                if harness:
                    third = bob.agent({"CLAUDE_CODE_SESSION_ID": "replacement"})
                else:
                    stack.enter_context(carol.daemon())
                    third = carol.agent()
                peers.c = await stack.enter_async_context(third)
                peers.reader = await stack.enter_async_context(AsyncExitStack())
                await peers.reconnect_b()
            yield peers


async def public_baseline(peers):
    """First prove this profile can post. Private traffic must leave this trace unchanged."""
    await tool(peers.a, "join_room", room_id=peers.room_id)
    await board(peers.a, peers.room_id)
    await tool(
        peers.a,
        "send_message",
        room_id=peers.room_id,
        client_message_id="public-control",
        text="Public control",
    )
    assert len(peers.wire.posts) == 1
    assert peers.wire.posts[0].endswith("\nPublic control")
    assert peers.wire.requests
    return peers.wire.requests


async def native_endpoint(developer):
    # Request a private endpoint using the owner CLI of the already running Client.
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-m",
            "teamup_client.main",
            "console-endpoint",
            "--config",
            str(developer.config_path),
        ],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        cwd=ROOT,
    )
    return result.stdout.splitlines()[0]


@asynccontextmanager
async def share_console(peers, room):
    """Use the authenticated Workspace session selected by member ID."""
    endpoint = (
        await native_endpoint(peers.alice)
        if hasattr(peers, "alice")
        else peers.console_url
    )
    origin, token = endpoint.split("#")
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        timeout=20,
        headers={"Authorization": f"Bearer {token}", "Origin": origin.rstrip("/")},
    ) as client:
        workspace = (await client.get("/api/workspace")).json()
        sessions = workspace["sessions"]
        if hasattr(peers, "alice"):
            # Native hides all Console sessions on a private-disabled profile.
            assert sessions == []

        async def request(member, suffix="", body=None):
            if hasattr(peers, "alice"):
                identity = "b" * 64
            else:
                (identity,) = [
                    s["id"] for s in sessions if s.get("member_id") == member
                ]
            response = await client.request(
                "GET" if body is None else "POST",
                "/api/room-share-tokens" + suffix,
                params={"session": identity, "room": room, "expected_member": member},
                json=body,
            )
            assert response.status_code in (200, 403, 409, 503)
            if body and "share_token" in body:
                assert (
                    "share_token" not in response.text
                    and body["share_token"] not in response.text
                )
            return response.json()

        yield request
