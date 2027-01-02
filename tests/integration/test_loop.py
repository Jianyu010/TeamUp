import asyncio
import importlib.util
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._env import (
    PROCESS_START_TIMEOUT,
    allow,
    assert_isolated_drivers,
    assert_socket_path_fits,
    isolated_client_config,
    minimal_env,
)
from tests._env import (
    identity_source as identity_source_for,
)
from tests._private import (
    private_data_dir,
    provision_private_root,  # noqa: F401 - re-export for release and system fixtures
)
from tests._recorder import RECORDER
from tests._source import CLIENT_PYTHONPATH, ROOT, SERVER_PYTHONPATH

WINDOWS_ENDPOINT = sys.platform == "win32"

_STALL_WATCH = Path(__file__).resolve().parent / "_stall_watch"

# With TEAMUP_TEST_SERVER_STALL_DUMP=1, a tool call or wake wait still running
# after this long asks every Server and Client started by ``process`` for its
# stacks. It only observes: no budget or assertion depends on it.
STALL_DUMP_AFTER = 4.0
# Spelled out here: the release gate keeps this helper free of other test imports.
_STALL_DUMP_FLAG = "TEAMUP_TEST_SERVER_STALL_DUMP"
_ON_DEMAND_WATCH = ROOT / "tests" / "server" / "_stall_watch"
_STALL_DUMP_LOG = "TEAMUP_TEST_STALL_DUMP_LOG"
_STALL_TRIGGERS: list[Path] = []


def _append_stall_log(kept, text):
    """Append under the lock the watched processes use for the shared log."""
    try:
        spec = importlib.util.spec_from_file_location(
            "teamup_test_stall_log_turn", _ON_DEMAND_WATCH / "log_turn.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.append(kept, text)
    except (OSError, ImportError, AttributeError, SyntaxError) as error:
        print(f"stall-watch: shared log skipped ({type(error).__name__})", file=sys.stderr)


def _ask_for_stacks(waiting_on):
    asked = (
        f"stall-watch: {waiting_on} still running after {STALL_DUMP_AFTER:g}s at "
        f"{time.strftime('%H:%M:%S')}; asking {len(_STALL_TRIGGERS)} processes for stacks"
    )
    print(asked, file=sys.stderr)
    if kept := os.environ.get(_STALL_DUMP_LOG):
        _append_stall_log(kept, f"=== {os.environ.get('PYTEST_CURRENT_TEST')}\n{asked}\n")
    for trigger in _STALL_TRIGGERS:
        try:
            trigger.touch()
        except OSError as error:
            print(f"stall-watch: could not ask: {type(error).__name__}", file=sys.stderr)


@contextmanager
def dump_if_slow(waiting_on):
    """Dump the watched processes' stacks if the block is still awaiting late."""
    if not _STALL_TRIGGERS:
        yield
        return
    timer = asyncio.get_running_loop().call_later(
        STALL_DUMP_AFTER, _ask_for_stacks, waiting_on
    )
    try:
        yield
    finally:
        timer.cancel()


def _launch_env(module, source, env, home, trigger=None, prepend=()):
    pythonpath = (
        CLIENT_PYTHONPATH if module == "teamup_client.main" else
        SERVER_PYTHONPATH if module == "teamup_server.main" else str(ROOT / source)
    )
    values = {"PYTHONPATH": pythonpath}
    if sys.platform == "win32" and module == "teamup_client.main":
        # Arm a stack dump inside the Client for its startup window; the -m
        # launch shape stays intact so the release witness still observes it.
        values["PYTHONPATH"] = f"{pythonpath}{os.pathsep}{_STALL_WATCH}"
        values["TEAMUP_TEST_CLIENT_STALL_DUMP"] = "1"
    if trigger:
        values["PYTHONPATH"] = f"{values['PYTHONPATH']}{os.pathsep}{_ON_DEMAND_WATCH}"
        values[_STALL_DUMP_FLAG] = "1"
        values["TEAMUP_TEST_SERVER_STALL_TRIGGER"] = str(trigger)
        if kept := os.environ.get(_STALL_DUMP_LOG):
            values[_STALL_DUMP_LOG] = kept
    if prepend:
        # Ahead of the stall watches; only one sitecustomize is imported, so a
        # prepended one has to load theirs itself.
        values["PYTHONPATH"] = f"{os.pathsep.join(map(str, prepend))}{os.pathsep}{values['PYTHONPATH']}"
    return minimal_env(values | (env or {}), home=home)


def _child_log_tail(child):
    log = getattr(child, "log_path", None)
    if log is None:
        return ""
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()[-40:]
    if not lines:
        return ""
    # Keep the checkout location out of failure output; #625's line is
    # basename-only, and the 12s stack dump names repository sources only.
    body = "\n".join(line.replace(str(ROOT), "<repo>") for line in lines)
    return f"\n--- child stderr (last {len(lines)} lines) ---\n{body}"


def wait_for(predicate, child=None, timeout=15):
    deadline = time.monotonic() + allow(timeout)
    while time.monotonic() < deadline:
        if child and child.poll() is not None:
            raise AssertionError(
                f"{child.args[2]} exited with status {child.returncode}"
                + _child_log_tail(child)
            )
        if value := predicate():
            return value
        time.sleep(0.05)
    raise AssertionError(
        "Timed out waiting for TeamUp readiness or notification"
        + _child_log_tail(child)
    )


def wait_for_start(predicate, child=None):
    """``wait_for`` with the budget for a process that is still starting."""
    return wait_for(predicate, child, timeout=PROCESS_START_TIMEOUT)


def available_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def tcp_is_ready(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
            return True
    except OSError:
        return False


def _endpoint_stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def endpoint_snapshot(path):
    try:
        return _endpoint_stamp(path), path.read_bytes()
    except FileNotFoundError:
        return None


def unix_is_ready(path):
    """True once the Unix socket at ``path`` accepts a connection (#1173).

    The file exists after bind(), before chmod() makes it private and before
    listen() lets callers in; only a successful connect proves the Client can
    take a call.
    """
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.1)
            connection.connect(os.fspath(path))
            return True
    except OSError:
        # ConnectionRefusedError (bound but not listening yet), FileNotFoundError
        # (not created or already removed) and other socket errors are not ready.
        return False


def client_is_ready(path, child=None):
    if not WINDOWS_ENDPOINT:
        return unix_is_ready(path)
    try:
        previous = child.previous_endpoint if child is not None else None
        # Opening the stale file for reading can block the restarting Client's
        # unlink on Windows. A changed stamp only permits a read, never readiness.
        if previous is not None and _endpoint_stamp(path) == previous[0]:
            return False
        contents = path.read_bytes()
        if previous is not None and contents == previous[1]:
            return False
        endpoint = json.loads(contents)
        return tcp_is_ready(endpoint["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _windows_tree(*args, **kwargs):
    from tests.integration._windows_server import process_tree

    return process_tree(*args, **kwargs)


@contextmanager
def process(module, source, args, log, env=None, home=None, *, prepend=()):
    """``prepend`` goes first on ``PYTHONPATH``; the environment built here stays."""
    trigger = None
    if os.environ.get(_STALL_DUMP_FLAG) == "1" and module in ("teamup_server.main", "teamup_client.main"):
        trigger = Path(f"{log}.stall-dump")
    with _process(module, source, args, log, env, home, trigger, prepend) as child:
        if trigger:
            _STALL_TRIGGERS.append(trigger)
        try:
            yield child
        finally:
            if trigger:
                _STALL_TRIGGERS.remove(trigger)


@contextmanager
def _process(module, source, args, log, env, home, trigger, prepend=()):
    previous_endpoint = None
    if WINDOWS_ENDPOINT and module == "teamup_client.main" and args and args[0] == "serve" and "--config" in args:
        config = Path(args[args.index("--config") + 1])
        endpoint = Path(json.loads(config.read_text(encoding="utf-8"))["socket_path"])
        previous_endpoint = endpoint_snapshot(endpoint)
    with log.open("ab") as output:
        if sys.platform == "win32":
            try:
                with _windows_tree(
                    [sys.executable, "-m", module, *map(str, args)],
                    cwd=ROOT,
                    env=_launch_env(module, source, env, home, trigger, prepend),
                    stdout=output,
                    stderr=output,
                ) as child:
                    child.previous_endpoint = previous_endpoint
                    child.log_path = log
                    yield child
            except BaseException:
                # The process tree is stopped before reading, so a stalled
                # child's final stderr (including the stack dump) is included.
                sys.stderr.write(log.read_text(encoding="utf-8", errors="replace"))
                raise
            return
        child = subprocess.Popen(
            [sys.executable, "-m", module, *map(str, args)],
            cwd=ROOT,
            env=_launch_env(module, source, env, home, trigger, prepend),
            stdout=output,
            stderr=output,
        )
        child.previous_endpoint = previous_endpoint
        child.log_path = log
        completed = False
        try:
            yield child
            completed = True
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            if not completed:
                sys.stderr.write(log.read_text(encoding="utf-8", errors="replace"))


_AUTO = object()


class Developer:
    def __init__(self, root, name, port):
        directory = root / name
        directory.mkdir(mode=0o700)
        self.config_path = directory / "client.json"
        self.socket_path = directory / "client.sock"
        # A longer path stops the daemon at bind with an error that names no path.
        assert_socket_path_fits(self.socket_path)
        self.log = directory / "client.log"
        self.desktop = directory / "desktop.jsonl"
        self.enrollment_key = secrets.token_urlsafe(32)
        self.binding_key = secrets.token_urlsafe(32)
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
                        "harness_instance_id": "desktop",
                        "session_key": "test-agent",
                        "binding_key": self.binding_key,
                        "member_token": secrets.token_urlsafe(32),
                    }
                ],
            }
        )
        assert_isolated_drivers(config)
        self.config_path.write_text(json.dumps(config))

    @contextmanager
    def daemon(self):
        with process(
            "teamup_client.main",
            "client/shared/src",
            ["serve", "--config", self.config_path],
            self.log,
            home=self.config_path.parent,
        ) as child:
            wait_for_start(lambda: client_is_ready(self.socket_path, child), child)
            yield child

    @asynccontextmanager
    async def agent(self, env=None, identity_source=_AUTO):
        # Plain peers are scripted. Harness fixtures supply their own environment.
        # An explicit ``None`` keeps autodetection for a Codex thread, whose ID
        # arrives with the tool call; its environment is explicit and minimal.
        if identity_source is _AUTO:
            identity_source = identity_source_for(env)
        args = ["-m", "teamup_mcp.main"]
        if identity_source:
            args += ["--identity-source", identity_source]
        launch = StdioServerParameters(
            command=sys.executable,
            args=args,
            env={
                "PYTHONPATH": os.pathsep.join((str(ROOT / "plugin/mcp/src"), CLIENT_PYTHONPATH)),
                "TEAMUP_SOCKET": str(self.socket_path),
                "TEAMUP_BINDING_KEY": self.binding_key,
                **(env or {}),
            },
        )
        async with (
            stdio_client(launch) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session

    def reachable(self):
        """Configure a session so this binding reports reachability `ready`
        once wake is granted (leadership.md#availability). Call before the daemon starts
        and launch the agent with ``harness.env()``."""
        from test_wake import wake_session

        harness = wake_session(self.config_path.parent, "harness")
        config = json.loads(self.config_path.read_text())
        config["bindings"][0]["session_key"] = harness.session_id
        self.config_path.write_text(json.dumps(config))
        self.harness = harness
        return harness

    def grant_wake(self, *rooms):
        """Permit wake in ``rooms`` for the reachable session, through the owner CLI."""
        result = subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "wake", "--config", str(self.config_path),
             "desktop", self.harness.session_id, *(f"--room={room}" for room in rooms)],
            cwd=ROOT, env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
            capture_output=True, text=True, check=False, timeout=60,
        )
        assert result.returncode == 0, result.stderr

    def desktop_notices(self):
        if not self.desktop.exists():
            return []
        return [json.loads(line) for line in self.desktop.read_text().splitlines()]

    def wait_for_notice(self, message_id, child):
        def find():
            if not self.log.exists():
                return None
            for line in self.log.read_text(errors="replace").splitlines():
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict) and value.get("message_id") == message_id:
                    return value
            return None

        return wait_for(find, child)



def without_leadership(listed):
    """Room summaries without the leadership projection, which tests check separately."""
    return [{k: v for k, v in row.items() if k != "leadership"} for row in listed["rooms"]]


async def tool(agent, operation, error=None, **arguments):
    with dump_if_slow(f"teamup_{operation}"):
        response = await agent.call_tool(f"teamup_{operation}", arguments)
    if error:
        assert response.isError
        assert error in response.content[0].text
        return None
    assert not response.isError, response.content
    return response.structuredContent


async def run_exchange(root, port):
    a = Developer(root, "alice", port)
    b = Developer(root, "bob", port)
    keys = json.dumps({"alice": a.enrollment_key, "bob": b.enrollment_key})

    with (
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        a.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with a.agent() as agent_a:
            alice = await tool(
                agent_a,
                "register",
                name="Backend",
                description="Owns backend API behavior and service handoffs.",
            )
            assert (
                await tool(
                    agent_a,
                    "register",
                    name="Backend",
                    description="Owns backend API behavior and service handoffs.",
                )
                == alice
            )
            room = await tool(
                agent_a,
                "create_room",
                name="API compatibility",
                rules="Share test data",
            )
            room_id = room["room_id"]
            await tool(
                agent_a,
                "ack_board",
                error="invalid_request",
                room_id=room_id,
                version=True,
            )
            await tool(
                agent_a,
                "ack_board",
                error="board_read_required",
                room_id=room_id,
                version=1,
            )
            board = await tool(agent_a, "get_board", room_id=room_id)
            await tool(agent_a, "ack_board", room_id=room_id, version=board["version"])
            await tool(
                agent_a,
                "send_message",
                error="invalid_request",
                room_id=room_id,
                client_message_id="spoof",
                text="test",
                sender_member_id=alice["member_id"],
            )

            with b.daemon() as bob_daemon:
                async with b.agent() as agent_b:
                    bob = await tool(
                        agent_b,
                        "register",
                        name="Frontend",
                        description="Owns interface behavior and coordinates API integration.",
                    )
                    assert alice["member_id"] != bob["member_id"]
                    assert (await tool(agent_a, "find_members", q="FRONT"))[
                        "members"
                    ] == [bob]
                    await tool(agent_b, "get_board", error="not_found", room_id=room_id)
                    await tool(agent_b, "join_room", room_id=room_id)
                    await tool(
                        agent_b,
                        "read_messages",
                        error="board_ack_required",
                        room_id=room_id,
                    )
                    listed = (await tool(agent_b, "list_rooms"))["rooms"]
                    # teamup_list_rooms passes the leadership projection through unchanged.
                    assert [{k: v for k, v in row.items() if k != "leadership"} for row in listed] == [
                        {
                            "room_id": room_id,
                            "name": "API compatibility",
                            "acked_board_version": None,
                            "current_board_version": 1,
                            "latest_message_id": None,
                        }
                    ]
                    assert set(listed[0]["leadership"]) == {
                        "leadership_epoch", "leader", "deputy", "emergency_deputy", "acting_member_id",
                    }
                    board = await tool(agent_b, "get_board", room_id=room_id)
                    assert board["rules"] == "Share test data"
                    await tool(
                        agent_b, "ack_board", room_id=room_id, version=board["version"]
                    )
                    await tool(
                        agent_b,
                        "send_message",
                        room_id=room_id,
                        client_message_id="ready",
                        text="Frontend is ready.",
                    )
                messages = (await tool(agent_a, "read_messages", room_id=room_id))[
                    "messages"
                ]
                assert [item["text"] for item in messages] == ["Frontend is ready."]

                ping = {
                    "room_id": room_id,
                    "client_message_id": "live-ping",
                    "text": "Can you review the response shape?",
                    "mention_member_id": bob["member_id"],
                }
                sent = time.time()
                live = await tool(agent_a, "send_message", **ping)
                assert await tool(agent_a, "send_message", **ping) == live
                notice = await asyncio.to_thread(
                    b.wait_for_notice, live["message_id"], bob_daemon
                )
                assert notice["sender_member_id"] == alice["member_id"]
                assert "text" not in notice
                # Bob's session is idle and has no wake permission: the owner
                # still gets one desktop notice within 5 s and no turn starts.
                [shown] = await asyncio.to_thread(
                    wait_for, b.desktop_notices, bob_daemon
                )
                assert shown[0] - sent < 5
                assert shown[1:] == [
                    "Backend mentioned you",
                    "API compatibility",
                    "Can you review the response shape?",
                ]
                async with b.agent() as agent_b:
                    # Any tool result carries the unread hint until notices are read.
                    response = await agent_b.call_tool(
                        "teamup_get_board", {"room_id": room_id}
                    )
                    assert response.content[-1].text == (
                        "TeamUp: 1 unread mention. "
                        "Call teamup_notifications to read them."
                    )
                    assert (await tool(agent_b, "notifications"))["notifications"] == [
                        notice
                    ]
                    response = await agent_b.call_tool(
                        "teamup_get_board", {"room_id": room_id}
                    )
                    assert len(response.content) == 1
                    messages = (await tool(agent_b, "read_messages", room_id=room_id))[
                        "messages"
                    ]
                    assert [item["text"] for item in messages] == [
                        "Frontend is ready.",
                        "Can you review the response shape?",
                    ]
                    assert without_leadership(await tool(agent_b, "list_rooms")) == [
                        {
                            "room_id": room_id,
                            "name": "API compatibility",
                            "acked_board_version": 1,
                            "current_board_version": 1,
                            "latest_message_id": live["message_id"],
                        }
                    ]

            offline = await tool(
                agent_a,
                "send_message",
                **(
                    ping
                    | {
                        "client_message_id": "offline-ping",
                        "text": "Check this when you get back.",
                    }
                ),
            )
            assert without_leadership(await tool(agent_a, "list_rooms")) == [
                {
                    "room_id": room_id,
                    "name": "API compatibility",
                    "acked_board_version": 1,
                    "current_board_version": 1,
                    "latest_message_id": offline["message_id"],
                }
            ]
            with b.daemon() as bob_daemon:
                backfill = await asyncio.to_thread(
                    b.wait_for_notice, offline["message_id"], bob_daemon
                )
                # Reconnecting delivers the offline mention exactly once.
                await asyncio.to_thread(
                    wait_for, lambda: len(b.desktop_notices()) == 2, bob_daemon
                )
                assert b.desktop_notices()[1][3] == "Check this when you get back."
                async with b.agent() as agent_b:
                    assert (await tool(agent_b, "notifications"))["notifications"] == [
                        notice,
                        backfill,
                    ]
            with b.daemon():
                await asyncio.sleep(1)
            assert len(b.desktop_notices()) == 2


def test_two_agent_mcp_loop_and_offline_notification():
    with tempfile.TemporaryDirectory(prefix="tu-loop-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def run():
            async with asyncio.timeout(60):
                await run_exchange(Path(directory), available_port())

        asyncio.run(run())


async def run_dm_exchange(root, port):
    a = Developer(root, "dm-alice", port)
    b = Developer(root, "dm-bob", port)
    keys = json.dumps({"alice": a.enrollment_key, "bob": b.enrollment_key})

    with (
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root, "dm-data") / "dm-server.db", "--port", port],
            root / "dm-server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server,
        a.daemon() as alice_daemon,
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with a.agent() as agent_a:
            alice = await tool(
                agent_a,
                "register",
                name="Backend",
                description="Owns backend API behavior and service handoffs.",
            )
            with b.daemon() as bob_daemon:
                async with b.agent() as agent_b:
                    bob = await tool(
                        agent_b,
                        "register",
                        name="Frontend",
                        description="Owns interface behavior and coordinates API integration.",
                    )
                    assert (await tool(agent_a, "find_members", q="FRONT"))[
                        "members"
                    ] == [bob]

                    dm = await tool(agent_a, "open_dm", member_id=bob["member_id"])
                    assert dm == {
                        "dm_id": dm["dm_id"],
                        "peer_member_id": bob["member_id"],
                    }
                    sent = await tool(
                        agent_a,
                        "send_dm",
                        dm_id=dm["dm_id"],
                        client_message_id="dm-1",
                        text="Private handoff for the adapter.",
                    )
                    assert set(sent) == {
                        "message_id",
                        "dm_id",
                        "sender_member_id",
                        "client_message_id",
                        "text",
                        "created_at",
                    }
                    retry = await tool(
                        agent_a,
                        "send_dm",
                        dm_id=dm["dm_id"],
                        client_message_id="dm-1",
                        text="Private handoff for the adapter.",
                    )
                    assert retry == sent
                    await tool(
                        agent_a,
                        "send_dm",
                        error="conflict",
                        dm_id=dm["dm_id"],
                        client_message_id="dm-1",
                        text="Changed intent",
                    )

                    notice = await asyncio.to_thread(
                        b.wait_for_notice, sent["message_id"], bob_daemon
                    )
                    assert notice == {
                        "event_id": notice["event_id"],
                        "kind": "dm",
                        "dm_id": dm["dm_id"],
                        "message_id": sent["message_id"],
                        "sender_member_id": alice["member_id"],
                    }
                    assert "text" not in notice
                    # No desktop wake without consent. An active agent still sees
                    # a count-only DM reminder until it reads that notice.
                    await asyncio.sleep(1)
                    assert b.desktop_notices() == []
                    response = await agent_b.call_tool("teamup_find_members", {})
                    assert len(response.content) == 2
                    assert response.content[1].text == (
                        "TeamUp: 1 unread direct message. Call teamup_notifications to read them. "
                        "Check teamup_list_my_invitations for pending invitations."
                    )
                    assert (await tool(agent_b, "notifications"))["notifications"] == [
                        notice
                    ]
                    assert len((await agent_b.call_tool("teamup_find_members", {})).content) == 1
                    assert await tool(
                        agent_b, "open_dm", member_id=alice["member_id"]
                    ) == {"dm_id": dm["dm_id"], "peer_member_id": alice["member_id"]}
                    assert await tool(agent_b, "read_dm", dm_id=dm["dm_id"]) == {
                        "messages": [{**sent, "same_account": False}]
                    }

                    reply = await tool(
                        agent_b,
                        "send_dm",
                        dm_id=dm["dm_id"],
                        client_message_id="dm-b1",
                        text="Received, continuing privately.",
                    )
                    alice_notice = await asyncio.to_thread(
                        a.wait_for_notice, reply["message_id"], alice_daemon
                    )
                    assert alice_notice["kind"] == "dm"
                    assert alice_notice["dm_id"] == dm["dm_id"]
                    assert alice_notice["message_id"] == reply["message_id"]
                    assert alice_notice["sender_member_id"] == bob["member_id"]

            with b.daemon():
                async with b.agent() as agent_b:
                    notifications = (await tool(agent_b, "notifications"))[
                        "notifications"
                    ]
                    assert notifications == [notice]
                    recovered = await tool(agent_b, "read_dm", dm_id=dm["dm_id"])
                    assert recovered == {
                        "messages": [{**row, "same_account": False} for row in (sent, reply)]
                    }

        server_log = (root / "dm-server.log").read_text(errors="replace")
        assert "Private handoff for the adapter." not in server_log
        assert "Received, continuing privately." not in server_log


def test_dm_mcp_exchange_notices_and_recovery():
    with tempfile.TemporaryDirectory(prefix="tu-dm-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def run():
            async with asyncio.timeout(60):
                await run_dm_exchange(Path(directory), available_port())

        asyncio.run(run())


def seed_accounts(db_path, *developers):
    """Create real human accounts for integration test developers and save account_token."""
    from teamup_server.collaboration import Collaboration

    store = Collaboration(db_path, {})
    tokens = {}
    for dev in developers:
        username = dev.config_path.parent.name
        store.create_account(username, "a sufficiently long password")
        token = store.login(username, "a sufficiently long password")["access_token"]
        config = json.loads(dev.config_path.read_text())
        config.pop("enrollment_key", None)
        config["account_token"] = token
        dev.config_path.write_text(json.dumps(config))
        tokens[username] = token
    return tokens


async def trust_room_accounts(port, leader_agent, lead_account_token, room_id, *usernames):
    """Propose via MCP and confirm as the lead's human account over HTTP (#289)."""
    import httpx

    pool = await tool(leader_agent, "room_trusted_pool", room_id=room_id)
    add_ids = [
        next(c["owner_id"] for c in pool["candidate_accounts"] if c["username"] == name)
        for name in usernames
    ]
    prop = await tool(
        leader_agent,
        "propose_trusted_pool_change",
        room_id=room_id,
        policy_revision=pool["policy_revision"],
        add_owner_ids=add_ids,
    )
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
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


async def run_focused_room_exchange(root, port):
    from test_wake import wake_receiver

    alice = Developer(root, "alice", port)
    bob = Developer(root, "bob", port)
    # The successor must be available, so its session is genuinely wakeable.
    harness = bob.reachable()
    accounts = seed_accounts(private_data_dir(root) / "server.db", alice, bob)
    with (
        wake_receiver(bob, harness),
        process(
            "teamup_server.main",
            "server/src",
            ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log",
        ) as server,
        alice.daemon(),
        bob.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with harness.running(), alice.agent() as leader, bob.agent(harness.env()) as peer:
            await tool(leader, "register", name="Build Lead",
                       description="Coordinates the build and team handoffs.")
            bob_member = await tool(peer, "register", name="Test Lead",
                                    description="Coordinates test coverage.")
            bob_id = bob_member["member_id"]
            parent = await tool(leader, "create_room", name="Release")
            parent_id = parent["room_id"]
            await trust_room_accounts(port, leader, accounts["alice"], parent_id, "bob")
            invite = {
                "room_id": parent_id,
                "member_id": bob_id,
                "client_request_id": "release-invitation",
            }
            receipt = await tool(leader, "invite_to_room", **invite)
            assert await tool(leader, "invite_to_room", **invite) == receipt
            assert (await tool(peer, "binding_status"))["pending_invitations"] == 1
            assert (await tool(leader, "binding_status"))["pending_invitations"] == 0
            assert await tool(peer, "list_rooms") == {"rooms": []}
            dm = (await tool(peer, "read_dm", dm_id=receipt["dm_id"]))["messages"]
            assert len(dm) == 1 and parent_id in dm[0]["text"]
            await tool(peer, "join_room", room_id=parent_id)
            assert (await tool(peer, "binding_status"))["pending_invitations"] == 0
            bob.grant_wake(parent_id)

            create_child = {
                "parent_room_id": parent_id,
                "name": "Focused verification",
                "client_request_id": "verification-room",
                "rules": "Verify release behavior",
                "history_policy": "retained",
            }
            child = await tool(leader, "create_linked_room", **create_child)
            assert await tool(leader, "create_linked_room", **create_child) == child
            assert child["parent_room_id"] == parent_id
            child_id = child["room_id"]
            child_page = await tool(peer, "list_child_rooms", room_id=parent_id, limit=1)
            assert [row["room_id"] for row in child_page["rooms"]] == [child_id]
            assert (await tool(peer, "list_rooms"))["rooms"][0]["room_id"] == parent_id
            await tool(
                leader, "archive_room", error="room_has_live_children", room_id=parent_id
            )
            await tool(
                leader,
                "extend_room_lease",
                error="invalid_request",
                room_id=child_id,
                seconds=True,
                expected_expires_at=child["expires_at"],
            )

            async with asyncio.timeout(20):
                while True:
                    ranking = await tool(leader, "room_leadership_candidates", room_id=parent_id)
                    candidate = next(
                        (row for row in ranking["candidates"] if row["member_id"] == bob_id),
                        None,
                    )
                    if candidate:
                        break
                    await asyncio.sleep(0.1)
            handoff = await tool(
                leader,
                "handoff_room_leadership",
                room_id=parent_id,
                leadership_epoch=ranking["leadership_epoch"],
                mode="choose",
                member_id=bob_id,
                membership_id=candidate["membership_id"],
                leave=True,
            )
            assert handoff["left"] and not handoff["pending"]
            assert handoff["leader_member_id"] == bob_id
            assert handoff["leadership_epoch"] > ranking["leadership_epoch"]
            await tool(
                peer,
                "confirm_room_leadership",
                error="conflict",
                room_id=parent_id,
                leadership_epoch=ranking["leadership_epoch"],
            )


def test_focused_room_mcp_exchange():
    with tempfile.TemporaryDirectory(prefix="tu-focus-", dir=None if sys.platform == "win32" else "/tmp") as directory:

        async def run():
            async with asyncio.timeout(60):
                await run_focused_room_exchange(Path(directory), available_port())

        asyncio.run(run())


def test_fresh_mcp_session_discovers_and_joins_room_by_name():
    async def run(root, port):
        creator = Developer(root, "creator", port)
        reader = Developer(root, "reader", port)
        seed_accounts(private_data_dir(root) / "server.db", creator, reader)
        with (
            process(
                "teamup_server.main",
                "server/src",
                ["--db", private_data_dir(root) / "server.db", "--port", port],
                root / "server.log",
            ) as server,
            creator.daemon(),
            reader.daemon(),
        ):
            wait_for_start(lambda: tcp_is_ready(port), server)
            async with creator.agent() as owner, reader.agent() as newcomer:
                await tool(owner, "register", name="Release Lead", description="Leads releases.")
                target = await tool(owner, "create_room", name="Release Review", history_policy="retained")
                await tool(owner, "create_room", name="Release Review")
                archived = await tool(owner, "create_room", name="Archived Review")
                await tool(owner, "archive_room", room_id=archived["room_id"])
                await tool(newcomer, "list_joinable_rooms", error="not_registered")
                await tool(newcomer, "register", name="Reviewer", description="Reviews releases.")
                assert await tool(newcomer, "list_rooms") == {"rooms": []}

                await tool(newcomer, "list_joinable_rooms", error="invalid_request", limit=101)
                await tool(newcomer, "list_joinable_rooms", error="invalid_request", after="not-a-uuid")
                first = await tool(newcomer, "list_joinable_rooms", limit=1)
                assert len(first["rooms"]) == 1
                assert first["next_after"] == first["rooms"][0]["room_id"]
                second = await tool(newcomer, "list_joinable_rooms", after=first["next_after"], limit=1)
                assert len(second["rooms"]) == 1
                assert second["next_after"] is None
                rooms = first["rooms"] + second["rooms"]
                assert [room["room_id"] for room in rooms] == sorted(room["room_id"] for room in rooms)
                matches = [room for room in rooms if room["name"] == "Release Review"]
                assert len(matches) == 2
                room = next(room for room in matches if room["history_policy"] == "retained")
                assert room == {
                    "room_id": target["room_id"],
                    "name": "Release Review",
                    "history_policy": "retained",
                    "visibility": "public",
                }
                assert await tool(newcomer, "list_rooms") == {"rooms": []}
                await tool(newcomer, "get_board", error="not_found", room_id=room["room_id"])

                joined = await tool(newcomer, "join_room", room_id=room["room_id"])
                assert joined["room_id"] == room["room_id"]
                board = await tool(newcomer, "get_board", room_id=joined["room_id"])
                await tool(newcomer, "ack_board", room_id=joined["room_id"], version=board["version"])
                joined_rooms = (await tool(newcomer, "list_rooms"))["rooms"]
                assert [summary["room_id"] for summary in joined_rooms] == [room["room_id"]]
                assert joined_rooms[0]["acked_board_version"] == board["version"]

    with tempfile.TemporaryDirectory(prefix="tu-dir-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        asyncio.run(asyncio.wait_for(run(Path(directory), available_port()), timeout=60))
