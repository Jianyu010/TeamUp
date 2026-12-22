"""Loopback TeamUp authority with real account, Client, IPC and MCP boundaries."""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import uvicorn
from teamup_server.main import create_app

from tests._env import PROCESS_START_TIMEOUT, assert_isolated_drivers, minimal_env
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
    """Observe HTTP operations without recording credentials or private messages.

    With ``manual_clock`` a test may move the Server's clock. Maintenance then runs
    only at startup, before any room exists. Otherwise a pass on a slow machine can
    start a private room's 24-hour countdown, which the moved clock then passes (#687).
    """

    def __init__(self, root, port, *, manual_clock=False):
        self.manual_clock = manual_clock
        self.now = datetime.now(UTC)
        self.requests = []
        self.offline = False
        cadence = {"maintenance_cadence": timedelta(days=1)} if manual_clock else {}
        self.app = create_app(root / "server.db", clock=lambda: self.now, **cadence)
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
        assert self.manual_clock, "Moving the clock needs manual_clock=True"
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


def fixture_directory():
    """Keep Unix socket paths short while using isolated Windows temp storage."""
    return tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp")


@contextmanager
def installation(*names, manual_clock=False):
    with fixture_directory() as directory:
        root = Path(directory)
        port = available_port()
        peers = [Developer(root, name, port) for name in names]
        storage = (
            provision_private_root(root / "data")
            if sys.platform == "win32"
            else root
        )
        seed_accounts(storage / "server.db", *peers)
        with Authority(storage, port, manual_clock=manual_clock).running() as authority:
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


class DshController:
    """Receive the production one-shot DSH driver on a private loopback port."""

    def __init__(self, directory):
        self.path = directory / "wake-state.json"
        self.session_id = secrets.token_hex(8)
        self.token = secrets.token_urlsafe(32)
        self.received = []
        self.attempts = 0
        self.wrong_session = False
        self.mismatched = 0

    @asynccontextmanager
    async def listening(self):
        target = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                target.attempts += 1
                # Unread POST data can cause a Windows reset that masks the 401.
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path != "/wake":
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != "Bearer " + target.token:
                    self.send_error(401)
                    return
                body = json.loads(raw)
                if body.get("sessionId") != target.session_id:
                    self.send_error(403)
                    return
                session = target.session_id
                if target.wrong_session:
                    target.mismatched += 1
                    session = "wrong"
                else:
                    target.received.append(body)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "sessionId": session}).encode())

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            state = {
                "version": 1,
                "lifecycleStatus": "running",
                "token": self.token,
                "port": server.server_port,
                "pid": os.getpid(),
                "url": f"http://127.0.0.1:{server.server_port}/wake",
            }
            self.path.write_text(json.dumps(state), encoding="utf-8")
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                yield {"TEAMUP_DSH_SESSION": self.session_id}
            finally:
                server.shutdown()
                thread.join()
                self.path.unlink()


async def check_dsh_refusals():
    """Prove that the driver rejects a stale bearer and a mismatched receipt."""
    from teamup_harnesses.dsh import dsh_driver

    with fixture_directory() as folder:
        receiver = DshController(Path(folder))
        async with receiver.listening():
            driver = dsh_driver(str(receiver.path))
            assert driver is not None
            receiver.token = secrets.token_urlsafe(32)
            assert await driver(receiver.session_id, None, "stale") is False
            assert receiver.attempts == 1 and not receiver.received
            state = json.loads(receiver.path.read_text(encoding="utf-8"))
            state["token"] = receiver.token
            receiver.path.write_text(json.dumps(state), encoding="utf-8")
            receiver.wrong_session = True
            assert await driver(receiver.session_id, None, "mismatch") is False
            assert receiver.attempts == 2 and not receiver.received
            assert receiver.mismatched == 1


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
        self.controller = harness if isinstance(harness, DshController) else None

    async def disconnect_b(self):
        await self.reader.aclose()

    async def reconnect_b(self):
        self.reader.enter_context(self.bob.daemon())
        self.mcp = await self.reader.enter_async_context(AsyncExitStack())
        await self.reconnect_mcp()

    async def disconnect_mcp(self):
        await self.mcp.aclose()

    async def reconnect_mcp(self):
        self.b = await self.mcp.enter_async_context(self.bob.agent(self.env))

    async def grant_wake(self, *rooms):
        self.bob.grant_wake(*rooms)

    def advance_hours(self, hours):
        self.authority.advance_hours(hours)


@asynccontextmanager
async def peers_for(*, harness=False, secure_private=True, manual_clock=False):
    with installation("alice", "bob", "carol", manual_clock=manual_clock) as (
        authority, (alice, bob, carol)
    ):
        receiver = None
        if harness:
            config = json.loads(bob.config_path.read_text())
            if sys.platform == "win32":
                receiver = DshController(bob.config_path.parent)
                bob.harness = receiver
                config["dsh_state"] = str(receiver.path)
                replacement = {"TEAMUP_DSH_SESSION": "replacement"}
            else:
                receiver = Harness(bob)
                replacement = {"CLAUDE_CODE_SESSION_ID": "replacement"}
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
            if isinstance(receiver, DshController):
                assert_isolated_drivers(
                    json.loads(bob.config_path.read_text()), ("claude-code", "dsh")
                )
            peers = NativePeers(authority, bob, env, receiver)
            peers.alice = alice
            stack.enter_context(alice.daemon())
            peers.a = await stack.enter_async_context(alice.agent())
            if secure_private:
                if harness:
                    third = bob.agent(replacement)
                else:
                    stack.enter_context(carol.daemon())
                    third = carol.agent()
                peers.c = await stack.enter_async_context(third)
                peers.reader = await stack.enter_async_context(AsyncExitStack())
                await peers.reconnect_b()
            yield peers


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
        timeout=PROCESS_START_TIMEOUT,
        cwd=ROOT,
    )
    return result.stdout.splitlines()[0]


@asynccontextmanager
async def share_console(peers, room):
    """Use the authenticated Console of a private-disabled profile."""
    endpoint = await native_endpoint(peers.alice)
    origin, token = endpoint.split("#")
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        timeout=20,
        headers={"Authorization": f"Bearer {token}", "Origin": origin.rstrip("/")},
    ) as client:
        workspace = (await client.get("/api/workspace")).json()
        # Native hides all Console sessions on a private-disabled profile.
        assert workspace["sessions"] == []

        async def request(member, suffix="", body=None):
            response = await client.request(
                "GET" if body is None else "POST",
                "/api/room-share-tokens" + suffix,
                params={"session": "b" * 64, "room": room, "expected_member": member},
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
