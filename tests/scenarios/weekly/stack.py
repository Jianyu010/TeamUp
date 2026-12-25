"""Server, Client daemons and MCP sessions for one scenario.

Each weekly scenario owns its processes and state. It exercises the server and
client command lines, the Client socket and the stdio MCP server.
"""

import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client.ipc import ClientError, attach
from teamup_client.ipc import call as ipc_call

from tests._cleanup import remove_folder
from tests._dsh_receiver import DshReceiver
from tests._env import (
    PROCESS_START_TIMEOUT,
    assert_isolated_drivers,
    isolated_client_config,
    minimal_env,
)
from tests._recorder import RECORDER
from tests._source import (
    CLIENT_PYTHONPATH,
    CLIENT_SOURCES,
    MCP_PYTHONPATH,
    SERVER_SOURCES,
)
from tests.scenarios._leadership import accounts_cli

ROOT = Path(__file__).resolve().parents[3]


class StackError(RuntimeError):
    pass


def available_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def tcp_is_ready(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
            return True
    except OSError:
        return False


async def wait_until(predicate, what: str, timeout: float = 20, child=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            raise StackError(f"{what}: process exited with status {child.returncode}")
        if value := predicate():
            return value
        await asyncio.sleep(0.05)
    raise StackError(f"Timed out waiting for {what}")


class Daemon:
    """One long-running TeamUp process (server or client) with a log file."""

    def __init__(self, module: str, sources: tuple[str, ...], args, log: Path, env=None):
        self.module, self.sources, self.args = module, sources, [*map(str, args)]
        self.log, self.env = log, env or {}
        self.child: subprocess.Popen | None = None

    def start(self) -> subprocess.Popen:
        paths = [str(ROOT / source) for source in self.sources]
        if existing := os.environ.get("PYTHONPATH"):
            paths.append(existing)
        env = minimal_env({"PYTHONPATH": os.pathsep.join(paths)} | self.env)
        with self.log.open("ab") as output:
            self.child = subprocess.Popen(
                [sys.executable, "-m", self.module, *self.args],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
            )
        return self.child

    def stop(self) -> None:
        child, self.child = self.child, None
        if child is None or child.poll() is not None:
            return
        child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    def tail(self, lines: int = 20) -> str:
        if not self.log.exists():
            return ""
        return "\n".join(self.log.read_text(errors="replace").splitlines()[-lines:])


class WakeEndpoint:
    """Receive Client wakes for a weekly OpenCode session.

    The harness records every frame for scenario verdicts. A DM frame supplies
    the exact input for the next OpenCode turn. Room deliveries are recorded only.
    """

    MENTION = "[TeamUp mention"
    NOTICE = "TeamUp room "
    DM = "[TeamUp DM"

    def __init__(self, directory: Path):
        self.socket_path = directory / "wake.sock"
        self.session_id = f"weekly-{secrets.token_hex(8)}"
        self.token = secrets.token_urlsafe(24)
        self._socket_server: asyncio.AbstractServer | None = None
        self.wakes: list[dict] = []
        self.dm_prompts: asyncio.Queue[str] = asyncio.Queue()
        self.dsh = (
            DshReceiver(directory / "wake-state.json", {self.session_id: self._prompt})
            if sys.platform == "win32" else None
        )

    @property
    def server(self):
        return self.dsh.server if self.dsh else self._socket_server

    def _prompt(self, text):
        self._record(_classify_prompt(text))

    def _record(self, frame):
        self.wakes.append(frame)
        if frame["kind"] == "dm":
            self.dm_prompts.put_nowait(frame["text"])

    async def start(self) -> None:
        if self.dsh:
            self.dsh.start()
            return
        self._socket_server = await asyncio.start_unix_server(self._accept, self.socket_path)
        self.socket_path.chmod(0o600)

    async def stop(self) -> None:
        if self.dsh:
            await asyncio.to_thread(self.dsh.stop)
            return
        if self._socket_server is None:
            return
        self._socket_server.close()
        await self._socket_server.wait_closed()
        self._socket_server = None
        self.socket_path.unlink(missing_ok=True)

    async def _accept(self, reader, writer) -> None:
        try:
            while line := await reader.readline():
                frame = _decode_frame(line)
                if frame is not None:
                    self._record(frame)
        except OSError:
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


def _decode_frame(line: bytes) -> dict | None:
    """Classify one user frame from the Client driver."""
    try:
        payload = json.loads(line)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        # A valid-JSON non-object is not a driver frame we understand; record it so a
        # scenario can see it instead of silently dropping later lines on the socket.
        return {"kind": "other", "text": line.decode(errors="replace")[:400]}
    message = payload.get("message")
    text = message.get("content") if isinstance(message, dict) else None
    if payload.get("type") != "user" or not isinstance(text, str):
        return None
    return _classify_prompt(text)


def _classify_prompt(text):
    for prefix, kind in (
        (WakeEndpoint.MENTION, "mention"),
        (WakeEndpoint.NOTICE, "notice"),
        (WakeEndpoint.DM, "dm"),
    ):
        if text.startswith(prefix):
            return {"kind": kind, "text": text}
    return {"kind": "other", "text": text}


class Developer:
    """One agent's private Client: config, socket, binding key, notice recorder."""

    def __init__(self, root: Path, name: str, port: int):
        directory = root / name
        directory.mkdir(mode=0o700)
        self.name = name
        self.config_path = directory / "client.json"
        self.socket_path = directory / "client.sock"
        self.desktop = directory / "desktop.jsonl"
        self.enrollment_key = secrets.token_urlsafe(32)
        self.binding_key = secrets.token_urlsafe(32)
        self.member_token = secrets.token_urlsafe(32)
        self.account_token = None
        self.install_id = "weekly"
        self.endpoint = WakeEndpoint(directory)
        self.attachment: asyncio.Task | None = None
        self.attached = asyncio.Event()
        self.config_path.touch(mode=0o600)
        config = isolated_client_config(
            {
                    "server_url": f"http://127.0.0.1:{port}",
                    "socket_path": str(self.socket_path),
                    "enrollment_key": self.enrollment_key,
                    "notify_command": [
                        sys.executable,
                        "-c",
                        RECORDER,
                        str(self.desktop),
                    ],
                    "bindings": [
                        {
                            "harness_instance_id": "weekly",
                            "session_key": self.endpoint.session_id,
                            "binding_key": self.binding_key,
                            "member_token": self.member_token,
                        }
                    ],
            }
        )
        assert_isolated_drivers(config)
        if self.endpoint.dsh:
            config["bindings"][0]["harness"] = "dsh"
            config["dsh_state"] = str(self.endpoint.dsh.path)
        self.config_path.write_text(json.dumps(config))
        self.client = Daemon(
            "teamup_client.main",
            CLIENT_SOURCES,
            ["serve", "--config", self.config_path],
            directory / "client.log",
        )

    @property
    def secrets(self) -> list[str]:
        return [self.enrollment_key, self.binding_key, self.member_token] + (
            [self.account_token] if self.account_token else []
        )

    def sign_in_static(self, account_token: str) -> None:
        """Register the static binding under a human account, keeping its known
        member token (the Client prefers account_token for registration)."""
        self.account_token = account_token
        config = json.loads(self.config_path.read_text())
        del config["enrollment_key"]
        config["account_token"] = account_token
        self.config_path.write_text(json.dumps(config))

    def sign_in_installation(self, account_token: str) -> None:
        self.account_token = account_token
        self.install_id = f"weekly-{self.name}"
        config = json.loads(self.config_path.read_text())
        del config["enrollment_key"]
        config.update(
            account_token=account_token,
            bindings=[],
            installs=[{
                "harness_instance_id": self.install_id,
                "binding_key": self.binding_key,
                "auto_approve": True,
            }],
        )
        self.config_path.write_text(json.dumps(config))

    async def start_client(self) -> None:
        from tests.integration.test_loop import client_is_ready, endpoint_snapshot

        previous = endpoint_snapshot(self.socket_path) if sys.platform == "win32" else None
        try:
            # The Client selects the DSH driver at startup from the live state file.
            if self.endpoint.dsh:
                await self.endpoint.start()
                assert_isolated_drivers(
                    json.loads(self.config_path.read_text()), ("claude-code", "dsh")
                )
            child = self.client.start()
            child.previous_endpoint = previous
            await wait_until(
                lambda: client_is_ready(self.socket_path, child),
                f"{self.name} client socket",
                PROCESS_START_TIMEOUT,
                child,
            )
            await self.hold_attachment()
        except BaseException:
            # No Run.__aexit__ runs when Stack.start fails: clean up here.
            await self.stop_client()
            raise

    async def stop_client(self) -> None:
        self.attached.clear()
        if self.attachment is not None:
            self.attachment.cancel()
            await asyncio.gather(self.attachment, return_exceptions=True)
            self.attachment = None
        try:
            await asyncio.to_thread(self.client.stop)
        finally:
            await self.endpoint.stop()
            self.socket_path.unlink(missing_ok=True)

    async def hold_attachment(self) -> None:
        """Hold a live harness lease so the Client can report reachability.

        The lease makes the session wake-capable; it stays disabled until
        ``grant_wake`` permits a room. Reconnecting mirrors a harness that
        outlives a Client restart.
        """
        if self.attachment is not None:
            self.attachment.cancel()
            await asyncio.gather(self.attachment, return_exceptions=True)
            self.attachment = None
        if self.endpoint.dsh:
            # DSH uses a persisted session lease instead of a Claude socket attachment.
            session = {"id": self.endpoint.session_id, "kind": "dsh"}
            status = await ipc_call(self.socket_path, self.binding_key, "binding_status", {}, session)
            if (
                not status["wake_capable"]
                or status["session"]["session_key"] != session["id"]
                or status["session"]["harness"] != "dsh"
            ):
                raise StackError(f"{self.name} DSH session did not attach")
            self.attached.set()
            return
        if self.endpoint.server is None:
            await self.endpoint.start()
        self.attached.clear()
        self.attachment = asyncio.create_task(self._hold_attachment())
        await wait_until(
            self.attached.is_set, f"{self.name} harness attachment", timeout=30
        )

    async def _hold_attachment(self) -> None:
        session = {"id": self.endpoint.session_id, "kind": "claude-code"}
        delay = 0.25
        while True:
            try:
                async with attach(
                    self.socket_path,
                    self.binding_key,
                    session,
                    str(self.endpoint.socket_path),
                    self.endpoint.token,
                ) as closed:
                    delay = 0.25
                    self.attached.set()
                    await closed.wait()
            except (ClientError, OSError):
                self.attached.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)

    def wakes(self) -> list[dict]:
        """Wake frames the Client handed to the stand-in harness for this session."""
        return list(self.endpoint.wakes)

    async def grant_wake(self, *room_ids: str) -> None:
        """Permit this session to be woken in these rooms (the Client owner CLI).

        Reachability stays `disabled` until a room is permitted, so the Server
        only ranks this member as available in the rooms the scenario works in.
        """
        await self._set_wake("wake", *(f"--room={room}" for room in room_ids))

    async def set_dm_wake(self, *sender_ids: str) -> None:
        await self._set_wake("dm-wake", *(f"--sender={sender}" for sender in sender_ids))

    async def _set_wake(self, command: str, *options: str) -> None:
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                [
                    sys.executable,
                    "-m",
                    "teamup_client.main",
                    command,
                    "--config",
                    str(self.config_path),
                    self.install_id,
                    self.endpoint.session_id,
                    *options,
                ],
                capture_output=True,
                check=False,
                text=True,
                env=minimal_env(
                    {
                        "PYTHONPATH": os.pathsep.join(
                            [
                                CLIENT_PYTHONPATH,
                                os.environ.get("PYTHONPATH", ""),
                            ]
                        ).strip(os.pathsep)
                    }
                ),
                cwd=ROOT,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            raise StackError(f"{command} for {self.name} timed out") from None
        if result.returncode != 0:
            raise StackError(
                f"{command} failed for {self.name}: "
                f"{result.stderr.strip()[-400:] or result.stdout.strip()[-400:]}"
            )

    def notices(self) -> list[list]:
        """Desktop notices the Client has handed to the recorder, oldest first."""
        if not self.desktop.exists():
            return []
        lines = self.desktop.read_text().splitlines()
        return [json.loads(line) for line in lines if line.endswith("]")]

    def installed(self) -> bool:
        """Whether the profile, as written, holds an installation secret."""
        return bool(json.loads(self.config_path.read_text()).get("installs"))

    def mcp_args(self) -> list[str]:
        """Launch arguments a real install of this kind uses (docs/modules/mcp-client-v1.md).

        A static binding is a scripted peer. An installation secret serves every session
        of one Claude Code install, so its MCP must declare that harness and carry the
        session ID; the Client refuses a call from an install without one.
        """
        command = ["-m", "teamup_mcp.main"]
        if self.endpoint.dsh:
            return command
        source = "claude-code" if self.installed() else "standalone"
        return [*command, "--identity-source", source]

    def mcp_environment(self) -> dict[str, str]:
        if self.endpoint.dsh:
            identity = {"TEAMUP_DSH_SESSION": self.endpoint.session_id}
        elif self.installed():
            identity = {"CLAUDE_CODE_SESSION_ID": self.endpoint.session_id}
        else:
            identity = {}
        return {
            "PYTHONPATH": MCP_PYTHONPATH,
            "TEAMUP_SOCKET": str(self.socket_path),
            "TEAMUP_BINDING_KEY": self.binding_key,
        } | identity

    @asynccontextmanager
    async def session(self):
        """A direct stdio MCP session, as a harness would open it."""
        launch = StdioServerParameters(
            command=sys.executable,
            args=self.mcp_args(),
            env=self.mcp_environment(),
        )
        async with (
            stdio_client(launch) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session


async def call(session, operation: str, **arguments):
    """Call one TeamUp MCP tool. Returns (is_error, structured result or text)."""
    response = await session.call_tool(f"teamup_{operation}", arguments)
    if response.isError:
        return True, response.content[0].text
    return False, response.structuredContent


class Stack:
    """A loopback Server plus one Developer per agent, in a private temp dir."""

    def __init__(
        self,
        names: list[str],
        accounts: tuple[tuple[str, ...], ...] = (),
        *,
        static_accounts: bool = False,
    ):
        self.accounts = accounts
        self.static_accounts = static_accounts
        from tests.scenarios._stack import scenario_temp_dir

        self.root = scenario_temp_dir("tuw-")
        if sys.platform != "win32":
            self.root.chmod(0o700)
        self.port = available_port()
        self.developers = {
            name: Developer(self.root, name, self.port) for name in names
        }
        keys = {name: dev.enrollment_key for name, dev in self.developers.items()}
        self.server = Daemon(
            "teamup_server.main",
            SERVER_SOURCES,
            ["--db", self.root / "server.db", "--port", self.port],
            self.root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": json.dumps(keys)},
        )

    @property
    def secrets(self) -> list[str]:
        return [secret for dev in self.developers.values() for secret in dev.secrets]

    async def start(self) -> None:
        child = self.server.start()
        await wait_until(
            lambda: tcp_is_ready(self.port), "server port", PROCESS_START_TIMEOUT, child
        )
        if self.accounts:
            async with httpx.AsyncClient(trust_env=False) as api:
                for index, names in enumerate(self.accounts, start=1):
                    username = f"weekly-owner-{index}"
                    password = secrets.token_urlsafe(32)
                    await asyncio.to_thread(
                        accounts_cli, self.root / "server.db", "create", username,
                        password=password,
                    )
                    for name in names:
                        reply = await api.post(
                            f"http://127.0.0.1:{self.port}/v1/auth/login",
                            json={"username": username, "password": password},
                        )
                        reply.raise_for_status()
                        developer = self.developers[name]
                        sign_in = (
                            developer.sign_in_static
                            if self.static_accounts
                            else developer.sign_in_installation
                        )
                        sign_in(reply.json()["access_token"])
        for dev in self.developers.values():
            await dev.start_client()

    async def stop(self) -> None:
        """Release everything, best effort.

        No step may skip the ones after it, and this call never raises: it also
        runs while a startup error unwinds, and that error must stay the one the
        caller sees.
        """
        try:
            await asyncio.gather(
                *(dev.stop_client() for dev in self.developers.values()),
                return_exceptions=True,
            )
        finally:
            with suppress(Exception):
                await asyncio.to_thread(self.server.stop)
            await asyncio.to_thread(remove_folder, self.root)
