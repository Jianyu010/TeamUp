"""Shared fixtures must not inherit a harness identity or reach a live sidecar.

The parent environment is deliberately poisoned with harness identity and
delivery variables. Offline recorders stand in for every sidecar, so no live
harness is contacted. See ``docs/modules/harness-delivery.md`` ("Test
isolation").
"""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._dsh_receiver import DshReceiver, DshSession
from tests._env import (
    AMBIENT_DENY,
    BASE_KEYS,
    HOME_KEYS,
    ISOLATED_DRIVERS,
    assert_isolated_drivers,
    client_driver_kinds,
    minimal_env,
    real_home_values,
)
from tests._private import private_data_dir
from tests._source import CLIENT_PYTHONPATH, ROOT
from tests.integration.test_loop import (
    Developer,
    available_port,
    process,
    tcp_is_ready,
    tool,
    wait_for,
    wait_for_start,
)

DSH_INSTANCE = "isolation-dsh"
DSH_SESSION = "fixture-dsh-session"
POISON_DSH_SESSION = "session-poisoned-0001"
POISON_ANTIGRAVITY = "00000000-0000-4000-8000-0000000000a1"


class WakeRecorder(BaseHTTPRequestHandler):
    """A loopback stand-in for the DSH wake plugin."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.received.append((self.path, body))
        payload = json.dumps({"ok": True, "sessionId": body.get("sessionId")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


@contextmanager
def wake_bridge(state_path):
    """Run a recording wake endpoint and write the state file that describes it."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), WakeRecorder)
    server.received = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "lifecycleStatus": "running",
                    "url": f"http://127.0.0.1:{port}/wake",
                    "token": secrets.token_urlsafe(32),
                    "port": port,
                    "pid": os.getpid(),
                }
            )
        )
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class ClaudeFixture:
    """A recording stand-in for one Claude Code messaging socket."""

    def __init__(self, path):
        self.path = path
        self.session_id = "fixture-claude-session"
        self.token = secrets.token_urlsafe(24)
        self.received = []

    def env(self):
        return {
            "CLAUDE_CODE_SESSION_ID": self.session_id,
            "CLAUDE_CODE_MESSAGING_SOCKET": str(self.path),
            "CLAUDE_CODE_MESSAGING_TOKEN": self.token,
        }

    async def _accept(self, reader, writer):
        self.received.append([json.loads(line) async for line in reader])
        writer.close()


class SocketRecorder:
    """Counts connections to a socket that must never be contacted."""

    def __init__(self, path):
        self.path = path
        self.connections = 0

    async def _accept(self, reader, writer):
        self.connections += 1
        writer.close()

    @asynccontextmanager
    async def listening(self):
        if sys.platform != "win32":
            async with await asyncio.start_unix_server(self._accept, self.path):
                yield
            return
        # TEAMUP_SOCKET names a loopback IPC descriptor on native Windows.
        async with await asyncio.start_server(self._accept, "127.0.0.1", 0) as server:
            self.path.write_text(json.dumps({
                "version": 1,
                "port": server.sockets[0].getsockname()[1],
                "token": secrets.token_urlsafe(32),
            }))
            yield


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory(
        prefix="tu-iso-", dir=None if sys.platform == "win32" else "/tmp"
    ) as directory:
        yield Path(directory)


@pytest.fixture
def poison(root, monkeypatch):
    """Harness identity and delivery variables a developer's shell may hold."""
    dsh_home = root / "dsh-home"
    dsh_home.mkdir()
    codex_home = root / "codex-home"
    codex_home.mkdir()
    marker = root / "agentapi-ran"
    agentapi = root / "agentapi.py"
    agentapi.write_text(
        "#!/usr/bin/env python3\n"
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran')\n"
    )
    agentapi.chmod(0o755)
    values = {
        "DSH_SESSION_ID": POISON_DSH_SESSION,
        "TEAMUP_DSH_SESSION": POISON_DSH_SESSION,
        "DSH_HOME": str(dsh_home),
        "CLAUDE_CODE_SESSION_ID": "poison-claude-session",
        "CLAUDE_CODE_MESSAGING_SOCKET": str(root / "poison-claude.sock"),
        "CLAUDE_CODE_MESSAGING_TOKEN": "poison-token",
        "CLAUDECODE": "1",
        "CODEX_HOME": str(codex_home),
        "CODEX_THREAD_ID": "00000000-0000-4000-8000-0000000000c0",
        "ANTIGRAVITY_CONVERSATION_ID": POISON_ANTIGRAVITY,
        "TEAMUP_ANTIGRAVITY_CONVERSATION": POISON_ANTIGRAVITY,
        "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",
        "ANTIGRAVITY_CSRF_TOKEN": "poison-csrf",
        "ANTIGRAVITY_AGENTAPI_EXE": str(agentapi),
        "TEAMUP_KIMI_CONVERSATION": "poison-kimi",
        "TEAMUP_SOCKET": str(root / "poison-client.sock"),
        "TEAMUP_BINDING_KEY": "poison-binding-key",
        "TEAMUP_PROFILE": str(root / "poison-profile"),
    }
    assert set(values) == set(AMBIENT_DENY)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return SimpleNamespace(
        dsh_home=dsh_home,
        claude_socket=root / "poison-claude.sock",
        client_socket=root / "poison-client.sock",
        marker=marker,
        agentapi=agentapi,
    )


def assert_sidecar_silent(marker):
    """Fail when the poisoned sidecar ran; the caller checks before any self-test."""
    assert not marker.exists(), "the poisoned sidecar was launched"


def test_sidecar_silence_check_detects_a_preexisting_marker(tmp_path):
    """The silence check has teeth: a marker that already exists fails it."""
    marker = tmp_path / "agentapi-ran"
    assert_sidecar_silent(marker)
    marker.write_text("ran")
    with pytest.raises(AssertionError):
        assert_sidecar_silent(marker)


def assert_isolated_home(env, real):
    """No home variable of ``env`` points at the real home, for the keys that exist."""
    for key in HOME_KEYS:
        if key in real:
            assert env.get(key) != real[key], f"{key} still points at the real home"


def test_minimal_env_is_an_allowlist(poison):
    real = real_home_values()
    env = minimal_env({"EXTRA": "1"})
    assert not set(env) & set(AMBIENT_DENY)
    assert set(env) <= set(BASE_KEYS) | set(HOME_KEYS) | {"EXTRA"}
    assert_isolated_home(env, real)
    kept = minimal_env(real_home=True)
    for key in HOME_KEYS:
        if key in real:
            assert kept[key] == real[key]
    without_home = minimal_env(no_home=True)
    assert not set(without_home) & set(HOME_KEYS)
    with pytest.raises(ValueError, match="not both"):
        minimal_env(real_home=True, no_home=True)
    with pytest.raises(ValueError, match="home or no_home"):
        minimal_env(home="a home", no_home=True)


def test_shared_launchers_drop_the_ambient_environment(poison, root):
    from tests.scenarios._stack import clean_env

    real = real_home_values()
    assert not set(clean_env()) & set(AMBIENT_DENY)
    assert_isolated_home(clean_env(), real)

    log = root / "echo.json"
    with process("tests._echo_env", ".", [], log):
        wait_for(lambda: log.read_text().endswith("\n"))
    child = json.loads(log.read_text())
    assert not set(child) & set(AMBIENT_DENY)
    assert_isolated_home(child, real)
    if sys.platform == "win32":
        assert child["SYSTEMROOT"] == os.environ["SYSTEMROOT"]
        assert child["USERPROFILE"] == child["HOME"]
        assert set(child) <= set(BASE_KEYS) | set(HOME_KEYS) | {"PYTHONPATH"}


def launch_and_record_child_env(root, env):
    """Launch ``tests._echo_env`` through the MCP SDK and return its environment."""
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    target = root / "mcp-child-env.json"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "tests._echo_env", str(target)],
        env=env,
    )

    async def run():
        async with stdio_client(params):
            await until(target.exists)

    asyncio.run(asyncio.wait_for(run(), 30))
    return json.loads(target.read_text(encoding="utf-8"))


def test_mcp_sdk_launch_keeps_the_explicit_environment(poison, root):
    """The child keeps the explicit environment after the SDK merges its default."""
    import mcp.client.stdio as mcp_stdio

    # The parent carries every denied variable, and the default the SDK merges
    # carries none of them: the SDK builds the child environment as
    # {**get_default_environment(), **server.env}, so a denied name in the
    # default would reach the child unless the explicit environment overrode it.
    assert set(AMBIENT_DENY) <= set(os.environ)
    assert not set(AMBIENT_DENY) & set(mcp_stdio.get_default_environment())
    explicit = minimal_env({"PYTHONPATH": str(ROOT)})
    child = launch_and_record_child_env(root, explicit)
    assert not set(child) & set(AMBIENT_DENY)
    assert_isolated_home(child, real_home_values())
    # The explicit home wins over the one the SDK default carries.
    for key in HOME_KEYS:
        assert child.get(key) == explicit[key]
    assert child["PYTHONPATH"] == str(ROOT)


def test_mcp_sdk_merge_carries_a_denied_default_variable(poison, root, monkeypatch):
    """Sensitivity: a denied name in the SDK default does reach the child.

    The explicit environment is an overlay, not a replacement. This pins that
    behavior, which is why the guard above asserts the real default is clean.
    """
    import mcp.client.stdio as mcp_stdio

    monkeypatch.setattr(
        mcp_stdio,
        "get_default_environment",
        lambda: {"DSH_SESSION_ID": "carried-by-the-sdk-default"},
    )
    child = launch_and_record_child_env(root, minimal_env({"PYTHONPATH": str(ROOT)}))
    assert child["DSH_SESSION_ID"] == "carried-by-the-sdk-default"


def test_home_comparisons_hold_with_a_userprofile_only_real_home(monkeypatch, tmp_path):
    """A real home that only has USERPROFILE, as on Windows."""
    import tests._env as env_module

    real = {"USERPROFILE": str(tmp_path / "real-user")}
    monkeypatch.setattr(env_module, "_REAL_HOME", real)
    assert env_module.real_home_values() == real
    isolated = env_module.minimal_env()
    assert_isolated_home(isolated, real)
    # The isolated environment names a real directory, not None and not the real home.
    assert Path(isolated["USERPROFILE"]).is_dir()
    assert isolated["USERPROFILE"] != real["USERPROFILE"]
    assert env_module.minimal_env(real_home=True)["USERPROFILE"] == real["USERPROFILE"]


def test_test_client_configs_construct_only_the_expected_drivers(poison, root):
    with wake_bridge(poison.dsh_home / "teamup-wake.state.json"):
        developer = Developer(root, "alice", available_port())
        config = json.loads(developer.config_path.read_text())
        assert_isolated_drivers(config)
        # The poison is real: without the isolation keys the same configuration
        # reaches the poisoned DSH bridge and the poisoned Antigravity sidecar.
        discovered = client_driver_kinds(
            {key: value for key, value in config.items() if key not in ISOLATED_DRIVERS}
        )
        assert {"dsh", "antigravity"} <= discovered


def test_process_home_is_isolated():
    """In-process constants and spawns without ``env`` must not see the real home."""
    from teamup_harnesses import dsh as dsh_adapter

    real = real_home_values()
    assert real, "pytest_configure must redirect the process home"
    for key in ("HOME", "USERPROFILE"):
        if key not in real:
            continue
        assert os.environ.get(key) != real[key]
        state = Path(real[key]) / ".dsh" / "teamup-wake.state.json"
        assert dsh_adapter.DSH_STATE != state


def configure_dsh(client, state_path, session_id):
    config = json.loads(client.config_path.read_text())
    config["dsh_state"] = str(state_path)
    config["bindings"][0].update(
        harness_instance_id=DSH_INSTANCE, session_key=session_id, harness="dsh"
    )
    assert_isolated_drivers(config, ("claude-code", "dsh"))
    client.config_path.write_text(json.dumps(config))


@contextmanager
def fixture_bridge_for(client, state_path):
    with wake_bridge(state_path) as bridge:
        configure_dsh(client, state_path, DSH_SESSION)
        yield bridge


def grant_wake(client, instance, session_key, room_id):
    result = subprocess.run(
        [
            sys.executable, "-m", "teamup_client.main", "wake",
            "--config", str(client.config_path), instance, session_key,
            f"--room={room_id}",
        ],
        cwd=ROOT,
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


async def until(predicate, timeout=15):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.05)


@asynccontextmanager
async def second_endpoint(client, root, poison):
    """A distinct destination even when both Windows Clients use DSH."""
    if sys.platform == "win32":
        state = root / "second-wake.state.json"
        session = DshSession("second")
        receiver = DshReceiver(state, {session.session_id: session.received.append})
        receiver.start()
        try:
            configure_dsh(client, state, session.session_id)
            yield session, DSH_INSTANCE
            assert receiver.attempts == 1
            [text] = session.received
            assert "Synthetic second mention" in text
            assert "Synthetic DSH mention" not in text
        finally:
            receiver.stop()
        return

    claude = ClaudeFixture(root / "fixture-claude.sock")
    config = json.loads(client.config_path.read_text())
    config["bindings"][0]["session_key"] = claude.session_id
    client.config_path.write_text(json.dumps(config))
    poisoned = SocketRecorder(poison.claude_socket)
    async with (
        poisoned.listening(),
        await asyncio.start_unix_server(claude._accept, claude.path),
    ):
        yield claude, "desktop"
    assert poisoned.connections == 0
    [(auth, user)] = claude.received
    assert auth == {"type": "auth", "token": claude.token}
    assert user["type"] == "user" and user["message"]["role"] == "user"
    assert "Synthetic second mention" in user["message"]["content"]
    assert "Synthetic DSH mention" not in user["message"]["content"]


def test_wakes_reach_only_the_fixture_endpoints(poison, root):
    fixture_state = root / "fixture-wake.state.json"
    port = available_port()
    alice = Developer(root, "alice", port)
    bob = Developer(root, "bob", port)
    carol = Developer(root, "carol", port)
    with (
        wake_bridge(poison.dsh_home / "teamup-wake.state.json") as poisoned_bridge,
        fixture_bridge_for(bob, fixture_state) as fixture_bridge,
    ):
        keys = json.dumps(
            {
                developer.config_path.parent.name: developer.enrollment_key
                for developer in (alice, bob, carol)
            }
        )

        async def run():
            poisoned_client = SocketRecorder(poison.client_socket)
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(poisoned_client.listening())
                endpoint, instance = await stack.enter_async_context(
                    second_endpoint(carol, root, poison)
                )
                for developer in (alice, bob, carol):
                    stack.enter_context(developer.daemon())
                async with (
                    alice.agent() as lead,
                    bob.agent({"TEAMUP_DSH_SESSION": DSH_SESSION}) as dsh_peer,
                    carol.agent(endpoint.env()) as second_peer,
                ):
                    await tool(lead, "register", name="Lead", description="Isolation guard sender")
                    dsh_member = await tool(
                        dsh_peer, "register", name="DSH peer", description="Isolation guard DSH"
                    )
                    second_member = await tool(
                        second_peer, "register", name="Second peer", description="Isolation guard second"
                    )
                    room = (await tool(lead, "create_room", name="Isolation"))["room_id"]
                    for peer in (lead, dsh_peer, second_peer):
                        await tool(peer, "join_room", room_id=room)
                        board = await tool(peer, "get_board", room_id=room)
                        await tool(peer, "ack_board", room_id=room, version=board["version"])
                    await asyncio.to_thread(grant_wake, bob, DSH_INSTANCE, DSH_SESSION, room)
                    await asyncio.to_thread(grant_wake, carol, instance, endpoint.session_id, room)
                    await tool(
                        lead, "send_message", room_id=room, client_message_id="dsh-ping",
                        mention_member_id=dsh_member["member_id"], text="Synthetic DSH mention",
                    )
                    await tool(
                        lead, "send_message", room_id=room, client_message_id="second-ping",
                        mention_member_id=second_member["member_id"], text="Synthetic second mention",
                    )
                    await until(lambda: fixture_bridge.received and endpoint.received)

            # The fixture endpoints received exactly the synthetic mentions.
            [(path, body)] = fixture_bridge.received
            assert path == "/wake" and body["sessionId"] == DSH_SESSION
            assert "Synthetic DSH mention" in body["text"]
            assert "Synthetic second mention" not in body["text"]
            # Nothing reached the poisoned stand-ins for the developer's sidecars.
            assert poisoned_bridge.received == []
            assert poisoned_client.connections == 0
            # Nothing launched the poisoned sidecar while the stack ran.
            assert_sidecar_silent(poison.marker)
            # Windows cannot execute the script through its POSIX shebang.
            command = [str(poison.agentapi)]
            if sys.platform == "win32":
                command.insert(0, sys.executable)
            await asyncio.to_thread(
                subprocess.run, command, env=minimal_env(), check=True
            )
            assert poison.marker.exists()
            poison.marker.unlink()

        with process(
            "teamup_server.main", "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            asyncio.run(asyncio.wait_for(run(), 60))


def test_home_state_file_alone_cannot_wake_a_fixture_client(root, monkeypatch):
    """The leak that happened: no DSH_* variable, only the fixture's own HOME.

    Each Client's home holds a ``.dsh/teamup-wake.state.json`` with a live pid
    and a recording URL. The isolated Client delivers to its explicit
    ``dsh_state`` and leaves that file untouched. The control Client, whose
    configuration drops the isolation keys, delivers to the planted file, which
    proves the case can see a leak through HOME alone.
    """
    for name in ("DSH_SESSION_ID", "TEAMUP_DSH_SESSION", "DSH_HOME"):
        monkeypatch.delenv(name, raising=False)
    control_session = "control-dsh-session"
    port = available_port()
    alice = Developer(root, "alice", port)
    bob = Developer(root, "bob", port)
    dave = Developer(root, "dave", port)
    control = json.loads(dave.config_path.read_text())
    control = {key: value for key, value in control.items() if key not in ISOLATED_DRIVERS}
    control["bindings"][0].update(
        harness_instance_id=DSH_INSTANCE, session_key=control_session, harness="dsh"
    )
    dave.config_path.write_text(json.dumps(control))
    for developer in (bob, dave):
        (developer.config_path.parent / ".dsh").mkdir(exist_ok=True)
    keys = json.dumps(
        {
            developer.config_path.parent.name: developer.enrollment_key
            for developer in (alice, bob, dave)
        }
    )

    async def run():
        async with (
            alice.agent() as lead,
            bob.agent({"TEAMUP_DSH_SESSION": DSH_SESSION}) as isolated,
            dave.agent({"TEAMUP_DSH_SESSION": control_session}) as control_peer,
        ):
            await tool(lead, "register", name="Lead", description="Home-only guard sender")
            isolated_member = await tool(
                isolated, "register", name="Isolated", description="Explicit dsh_state"
            )
            control_member = await tool(
                control_peer, "register", name="Control", description="No isolation keys"
            )
            room = (await tool(lead, "create_room", name="Home only"))["room_id"]
            for peer in (lead, isolated, control_peer):
                await tool(peer, "join_room", room_id=room)
                board = await tool(peer, "get_board", room_id=room)
                await tool(peer, "ack_board", room_id=room, version=board["version"])
            await asyncio.to_thread(grant_wake, bob, DSH_INSTANCE, DSH_SESSION, room)
            await asyncio.to_thread(grant_wake, dave, DSH_INSTANCE, control_session, room)
            await tool(
                lead, "send_message", room_id=room, client_message_id="isolated-ping",
                mention_member_id=isolated_member["member_id"], text="Synthetic isolated mention",
            )
            await until(lambda: fixture_bridge.received)
            assert planted.received == []
            await tool(
                lead, "send_message", room_id=room, client_message_id="control-ping",
                mention_member_id=control_member["member_id"], text="Synthetic control mention",
            )
            await until(lambda: control_bridge.received)

    with (
        fixture_bridge_for(bob, root / "fixture-wake.state.json") as fixture_bridge,
        wake_bridge(bob.config_path.parent / ".dsh" / "teamup-wake.state.json") as planted,
        wake_bridge(dave.config_path.parent / ".dsh" / "teamup-wake.state.json") as control_bridge,
        process(
            "teamup_server.main", "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        alice.daemon(),
        bob.daemon(),
        dave.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        asyncio.run(asyncio.wait_for(run(), 60))

    assert [body["sessionId"] for _, body in fixture_bridge.received] == [DSH_SESSION]
    assert planted.received == []
    assert [body["sessionId"] for _, body in control_bridge.received] == [control_session]
