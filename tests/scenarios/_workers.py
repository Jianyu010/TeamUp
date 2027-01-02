"""Shared helpers for the managed-worker nightly scenarios and the weekly load benchmark.

Everything here uses TeamUp's published entry points: the ``teamup-server`` and
``teamup-client`` command lines, the Client's IPC socket, ``teamup-mcp`` over
stdio and the Server's HTTP API.  The native Codex, DSH and Claude Code command
lines are stand-in programs: they never call a model and never reach a provider.

One ``worker_world`` is two Clients of one TeamUp account, a room, a worker
installation and an interactive receiver that shares a tool with the room
leader.  The supervisor, Member, Board and task work are all real; only the
agent's own command line is replaced.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ElicitResult
from teamup_client.ipc import call

from tests._env import assert_isolated_drivers, minimal_env
from tests.scenarios._stack import (
    Developer,
    Server,
    allow,
    command,
    tool,
    wait_for,
)

KINDS = ("codex", "claude-code", "dsh")
RECEIVER_INSTALL = "receiver-chat"
RECEIVER_SESSION = "receiver-chat"
RECEIVER_HARNESS = "codex"
INSTALL = "teamup-workers"

# The stand-in command line.  Each turn reads the prompt from stdin and prints
# one complete native result.  A first turn (no session argument) starts a new
# conversation; a resumed turn must name a session this home already saw.
# "hold marker" in the prompt makes the turn stay alive until a ``release``
# file appears, so a scenario can stop or kill the Client in the middle of it.
_STAND_IN = r"""
import json, os, sys, time, uuid
from pathlib import Path

args = sys.argv[1:]
home = Path.home()
for name in ("TEAMUP_SOCKET", "TEAMUP_BINDING_KEY", "TEAMUP_PROFILE", "PYTHONPATH", "DSH_SESSION_ID"):
    assert name not in os.environ
prompt = sys.stdin.read()
sessions_file = home / "sessions"
known = sessions_file.read_text().splitlines() if sessions_file.exists() else []
resumed = any(flag in args for flag in ("resume", "--session-id", "--resume"))
if resumed:
    session = next((value for value in known if value in args), None)
    assert session, "resumed turn must name a known session"
    assert "test task marker" in prompt or "hold marker" in prompt
else:
    session = str(uuid.uuid4())
    assert "test task marker" not in prompt and "READY" in prompt
    with sessions_file.open("a") as out:
        out.write(session + "\n")
(home / "pid").write_text(str(os.getpid()))
with (home / "turns").open("a") as out:
    out.write(json.dumps({"prompt": prompt, "session": session, "pid": os.getpid()}) + "\n")
if "hold marker" in prompt:
    (home / "holding").write_text(str(os.getpid()))
    deadline = time.time() + 180
    while not (home / "release").exists() and time.time() < deadline:
        time.sleep(0.05)
answer = ("SECOND" if "follow-up marker" in prompt else "FIRST") + " " + session

def emit(**data):
    print(json.dumps(data), flush=True)

if home.name == "codex":
    assert args in (["exec", "--json", "-"], ["exec", "resume", "--json", session, "-"])
    emit(type="thread.started", thread_id=session)
    emit(type="item.completed", item=dict(type="agent_message", text=answer))
    emit(type="turn.completed")
elif home.name == "dsh":
    assert args[:3] == ["--profile", "headless", "--json"] and args[-1] == "-"
    emit(type="session", sessionId=session)
    emit(type="final", text=answer)
else:
    assert args[:3] == ["-p", "--output-format", "json"]
    emit(type="result", subtype="success", is_error=False, session_id=session, result=answer)
"""


# Stand-in command lines and worker CLI ---------------------------------------


def harnesses(root, kinds=("dsh",)):
    """Create one stand-in executable and one private home per selected kind."""
    root = Path(root)
    program = root / "harness"
    program.write_text(f"#!{sys.executable}\n" + _STAND_IN)
    program.chmod(0o700)
    bin_dir = root / "bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    result = {}
    for kind in kinds:
        home = root / kind
        home.mkdir(mode=0o700)
        executable = bin_dir / ("claude" if kind == "claude-code" else kind)
        executable.symlink_to(program)
        result[kind] = {"executable": str(executable), "home": str(home)}
    return result


def worker_cli(dev, kinds, *args, refused=False, timeout=30):
    """Run the owner-only ``teamup-client workers`` command with a harness PATH."""
    argv, env = command("client")
    paths = os.pathsep.join(
        str(Path(value["executable"]).parent) for value in kinds.values()
    )
    result = subprocess.run(
        [*argv, *args, "--config", str(dev.config_path)],
        env=minimal_env({**env, "PATH": paths}, home=dev.config_path.parent),
        capture_output=True,
        text=True,
        timeout=allow(timeout),
        check=False,
    )
    if refused:
        assert result.returncode != 0, result.stdout
        return result.stderr
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def sign_in(dev, account_token, *, binding=None):
    """Sign a stopped Client in to a temporary TeamUp account."""
    config = json.loads(dev.config_path.read_text())
    config.pop("enrollment_key", None)
    config["account_token"] = account_token
    if binding:
        config["bindings"][0].update(binding)
    assert_isolated_drivers(config)
    dev.config_path.write_text(json.dumps(config))


def short_expiry(policy, seconds):
    """Bring a freshly written policy's expiry a few seconds forward (owner choice)."""
    policy = Path(policy)
    spec = json.loads(policy.read_text())
    spec["expires_at"] = int(time.time()) + seconds
    policy.write_text(json.dumps(spec))
    return spec["expires_at"]


def serve(ws, dev, policy=None, *, ready=False, timeout=25):
    """Start a Client daemon, optionally with a worker policy, and wait for it."""
    argv, env = command("client")
    argv += ["serve", "--config", str(dev.config_path)]
    if policy is not None:
        argv += ["--worker-policy", str(policy)]
    dev.proc = ws.spawn(f"client-{dev.name}", argv, env)
    wait_for(dev.socket_path.is_socket, dev.proc, timeout, "client socket")
    if ready:
        wait_for_supervisor(dev, timeout)
    return dev


def wait_for_supervisor(dev, timeout=25):
    wait_for(
        lambda: '"worker_supervisor": "ready"' in dev.log.read_text(errors="replace"),
        dev.proc,
        timeout,
        "worker supervisor ready",
    )


def stop(dev):
    if dev.proc is not None:
        dev.proc.stop()
        dev.proc = None


# The interactive receiver's MCP session -------------------------------------


@asynccontextmanager
async def interactive(dev, callback):
    """An MCP session for the receiver's Codex binding, with no model behind it."""
    argv, env = command("mcp")
    assert "PYTHONPATH" in env
    launch = StdioServerParameters(
        command=argv[0],
        args=[*argv[1:], "--identity-source", "codex"],
        env=minimal_env(
            {
                **env,
                "TEAMUP_SOCKET": str(dev.socket_path),
                "TEAMUP_BINDING_KEY": dev.binding_key,
            },
            home=dev.config_path.parent,
        ),
    )
    async with (
        stdio_client(launch) as (reader, writer),
        ClientSession(reader, writer, elicitation_callback=callback) as session,
    ):
        await session.initialize()
        yield session


async def rtool(agent, operation, error=None, *, thread=RECEIVER_SESSION, **arguments):
    """Call a tool as the receiver's interactive Codex chat (threadId metadata)."""
    response = await agent.call_tool(
        f"teamup_{operation}", arguments, meta={"threadId": thread}
    )
    if error:
        assert response.isError, response.content
        assert error in response.content[0].text, response.content[0].text
        return None
    assert not response.isError, response.content
    return response.structuredContent


# Worker turns and processes --------------------------------------------------


def turns(home):
    path = Path(home) / "turns"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def worker_pid(home):
    try:
        return int((Path(home) / "pid").read_text().strip())
    except (OSError, ValueError):
        return None


def alive(pid):
    """Whether ``pid`` is a live (not zombie) process."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    result = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        env=minimal_env(),
        check=False,
    )
    state = result.stdout.strip()
    return bool(state) and not state.startswith("Z")


def cleanup_worker_processes(kinds, *, grace=1.0):
    """Let blocked stand-ins finish, then kill anything that is still alive."""
    homes = [Path(value["home"]) for value in kinds.values()]
    for home in homes:
        (home / "release").touch()
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(
        alive(worker_pid(home)) for home in homes
    ):
        time.sleep(0.03)
    for home in homes:
        pid = worker_pid(home)
        if alive(pid):
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)


def blocked(home):
    """Wait until a stand-in has entered a held turn."""
    wait_for(
        lambda: (Path(home) / "holding").exists(), timeout=30, what="held worker turn"
    )


def reset_hold(home):
    """Forget a previous held turn before the next one starts."""
    for name in ("holding", "pid", "release"):
        (Path(home) / name).unlink(missing_ok=True)


def wait_dead(pid, timeout=10):
    """Wait until the process ``pid`` is gone; return whether it ended."""
    deadline = time.monotonic() + allow(timeout)
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def group_alive(pid):
    """Whether any process still belongs to the recorded worker's process group."""
    if not pid:
        return False
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# One account, two Clients, a room and a shared tool --------------------------


class World:
    """The offer flow: lead shares nothing and launches from what the receiver offers."""

    def __init__(self, ws, *, kinds=("dsh",), quota=1, follow_ups=2, choices=()):
        self.ws = ws
        self.kind_names = tuple(kinds)
        self.kinds = harnesses(ws.root, self.kind_names)
        self.quota = quota
        self.follow_ups = follow_ups
        self.workspace = ws.root / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.policy = ws.root / "grant.json"
        self.choices = list(choices)
        self.forms = []
        self.apis = []
        self._stack = AsyncExitStack()
        self.server = None
        self.lead = None
        self.receiver = None
        self.lead_agent = None
        self.receiver_agent = None
        self.token = None
        self.room = None
        self.board_version = None
        self.lead_member = None
        self.receiver_member = None

    async def offer(self, token="dsh"):
        """Answer the receiver's next share form with ``token``."""
        self.choices.append(token)
        return await rtool(self.receiver_agent, "share_workers", room_id=self.room)

    async def ask(self, context, params):
        self.forms.append(params)
        options = params.requestedSchema["properties"]["choice"]["enum"]
        token = self.choices.pop(0) if self.choices else "skip"
        label = _label(options, token)
        if label is None:
            return ElicitResult(action="cancel")
        return ElicitResult(action="accept", content={"choice": label})

    async def offers(self):
        return (await tool(self.lead_agent, "list_worker_offers", room_id=self.room))[
            "offers"
        ]

    async def wait_offers(self, predicate=lambda rows: bool(rows), timeout=25):
        deadline = time.monotonic() + allow(timeout)
        rows = []
        while time.monotonic() < deadline:
            rows = await self.offers()
            if predicate(rows):
                return rows
            await asyncio.sleep(0.1)
        raise AssertionError(f"worker offers did not match: {rows}")

    async def messages(self):
        page = await tool(
            self.lead_agent, "read_messages", room_id=self.room, limit=100
        )
        return page["messages"]

    async def wait_message(self, predicate, timeout=30, what="message"):
        deadline = time.monotonic() + allow(timeout)
        while time.monotonic() < deadline:
            rows = await self.messages()
            for row in rows:
                if predicate(row):
                    return row
            await asyncio.sleep(0.1)
        raise AssertionError(f"timed out waiting for {what}")

    async def reply(self, task_id, marker="FIRST"):
        return await self.wait_message(
            lambda m: (
                m.get("client_message_id") == f"worker-{task_id}"
                and marker in m["text"]
            ),
            what=f"worker reply for {task_id}",
        )

    async def wake_reply(self, worker, marker="SECOND", count=1):
        deadline = time.monotonic() + allow(30)
        while time.monotonic() < deadline:
            rows = [
                m
                for m in await self.messages()
                if m["sender_member_id"] == worker
                and m.get("client_message_id", "").startswith("wake-")
                and marker in m["text"]
            ]
            if len(rows) >= count:
                return rows[-1]
            await asyncio.sleep(0.1)
        raise AssertionError(f"timed out waiting for {marker} from worker {worker}")

    async def launch(
        self,
        offer_id,
        *,
        title="Review the patch",
        description="test task marker",
        key=None,
        harness=None,
        error=None,
    ):
        arguments = {
            "room_id": self.room,
            "offer_id": offer_id,
            "client_task_id": key or f"task-{uuid4().hex[:10]}",
            "title": title,
            "description": description,
        }
        if harness is not None:
            arguments["harness"] = harness
        return await tool(self.lead_agent, "launch_worker", error=error, **arguments)

    async def restart_receiver(self, policy=None, *, ready=True):
        stop(self.receiver)
        serve(
            self.ws,
            self.receiver,
            self.policy if policy is None else policy,
            ready=ready,
        )

    def authorize(self, output, *mode, quota=None, follow_ups=None):
        """Write another owner policy for this same room and receiver."""
        return worker_cli(
            self.receiver,
            self.kinds,
            "workers",
            "authorize",
            *mode,
            "--room",
            self.room,
            "--workspace",
            str(self.workspace),
            "--homes",
            str(self.ws.root),
            "--quota",
            str(self.quota if quota is None else quota),
            "--max-followups",
            str(self.follow_ups if follow_ups is None else follow_ups),
            "--allow",
            *self.kind_names,
            "--output",
            str(output),
        )

    async def offers_as(self, agent):
        return (await tool(agent, "list_worker_offers", room_id=self.room))["offers"]

    async def wait_offers_as(
        self, agent, predicate=lambda rows: bool(rows), timeout=25
    ):
        deadline = time.monotonic() + allow(timeout)
        rows = []
        while time.monotonic() < deadline:
            rows = await self.offers_as(agent)
            if predicate(rows):
                return rows
            await asyncio.sleep(0.1)
        raise AssertionError(f"worker offers did not match: {rows}")

    async def enroll(self, account_token, name, *, session=None, join=True):
        """Enroll a member through the public HTTP API (no Client) and maybe join."""
        api = self.server.api()
        self.apis.append(api)
        member = api.enroll(
            account_token,
            name,
            session=session or name.lower().replace(" ", "-"),
        )
        if join:
            api.join(member, self.room)
            api.read_and_ack_board(member, self.room)
        return api, member

    async def start(self, *, before_policy=None):
        ws = self.ws
        self.server = Server(ws, {}).start()
        self.token = self.server.account_key("alice")
        self.lead = Developer(ws, "lead", self.server)
        self.receiver = Developer(ws, "receiver", self.server)
        sign_in(self.lead, self.token)
        sign_in(
            self.receiver,
            self.token,
            binding={
                "harness_instance_id": RECEIVER_INSTALL,
                "session_key": RECEIVER_SESSION,
                "harness": RECEIVER_HARNESS,
            },
        )
        worker_cli(self.receiver, self.kinds, "init-install", INSTALL)

        serve(ws, self.lead)
        self.lead_agent = await self._stack.enter_async_context(self.lead.agent())
        self.lead_member = await tool(
            self.lead_agent,
            "register",
            name="Build Lead",
            description="Requests reviews from local workers.",
        )
        self.room = (
            await tool(
                self.lead_agent,
                "create_room",
                name="Worker room",
                rules="Workers read the Board; Board text stays out of prompts.",
                protocol="The lead addresses review tasks to this room.",
            )
        )["room_id"]
        board = await tool(self.lead_agent, "get_board", room_id=self.room)
        await tool(
            self.lead_agent, "ack_board", room_id=self.room, version=board["version"]
        )
        self.board_version = board["version"]

        # The receiver's Client runs without a policy first: registration and
        # authorization both need it alive, and the supervisor only starts with
        # a policy at process start.
        serve(ws, self.receiver)
        self.receiver_member = await call(
            self.receiver.socket_path,
            self.receiver.binding_key,
            "register",
            {
                "name": "Receiver Chat",
                "description": "Offers one local tool to the lead.",
            },
        )
        if before_policy is not None:
            await before_policy(self)
        worker_cli(
            self.receiver,
            self.kinds,
            "workers",
            "authorize",
            "--on-join",
            "--receiver",
            RECEIVER_INSTALL,
            RECEIVER_SESSION,
            "--room",
            self.room,
            "--workspace",
            str(self.workspace),
            "--homes",
            str(ws.root),
            "--quota",
            str(self.quota),
            "--max-followups",
            str(self.follow_ups),
            "--allow",
            *self.kind_names,
            "--output",
            str(self.policy),
        )
        stop(self.receiver)
        # The supervisor cannot become ready until the receiver is in the room,
        # so it starts before the interactive chat joins and acknowledges.
        serve(ws, self.receiver, self.policy)
        self.receiver_agent = await self._stack.enter_async_context(
            interactive(self.receiver, self.ask)
        )
        await rtool(
            self.receiver_agent,
            "join_room",
            room_id=self.room,
            client_request_id="receiver-join",
        )
        board = await rtool(self.receiver_agent, "get_board", room_id=self.room)
        await rtool(
            self.receiver_agent,
            "ack_board",
            room_id=self.room,
            version=board["version"],
        )
        wait_for_supervisor(self.receiver)
        return self

    async def close(self):
        with suppress(Exception):
            await self._stack.aclose()
        for dev in (self.receiver, self.lead):
            if dev is not None:
                with suppress(Exception):
                    stop(dev)
        cleanup_worker_processes(self.kinds)
        for api in self.apis:
            with suppress(Exception):
                api.close()
        if self.server is not None:
            with suppress(Exception):
                self.server.stop()


def _label(options, token):
    """Match a short choice token to the labelled option in a native form."""
    if token in options:
        return token
    prefixes = {
        "stop": "Stop sharing",
        "skip": "Skip",
        "keep": "Keep current",
        "once": "This task only",
        "allow": "Until expiry",
        "deny": "Decline",
    }
    if token in prefixes:
        for option in options:
            if option.startswith(prefixes[token]):
                return option
        return None
    combo = " + ".join(token.split("+"))
    return combo if combo in options else None


@asynccontextmanager
async def worker_world(
    ws, *, kinds=("dsh",), quota=1, follow_ups=2, choices=("dsh",), before_policy=None
):
    world = World(ws, kinds=kinds, quota=quota, follow_ups=follow_ups, choices=choices)
    try:
        await world.start(before_policy=before_policy)
        yield world
    finally:
        await world.close()


async def add_lead(world, stack, name="Second Lead"):
    """A second Client of the same account, as an available room member and MCP agent.

    It carries an offline wake harness, so the Client attaches a driver and reports
    reachability ready — a handoff candidate must be available.
    """
    from tests.scenarios._wake import wake_harnesses

    dev = Developer(world.ws, "lead-two", world.server)
    sign_in(dev, world.token)
    await stack.enter_async_context(wake_harnesses(dev, 0))
    serve(world.ws, dev)
    agent = await stack.enter_async_context(dev.agent())
    member = await tool(
        agent, "register", name=name, description="Takes over the room leadership."
    )
    await tool(
        agent, "join_room", room_id=world.room, client_request_id=f"join-{dev.name}"
    )
    board = await tool(agent, "get_board", room_id=world.room)
    await tool(agent, "ack_board", room_id=world.room, version=board["version"])
    return dev, agent, member


def publish_offer(
    world,
    api,
    member,
    *,
    lease_seconds=2,
    remaining=1,
    harnesses=("dsh",),
    max_followups=0,
):
    """Publish a real Server offer as ``member`` through the documented HTTP route.

    The Client normally does this after the owner picks tools; here the short
    lease lets a scenario watch an offer run out without waiting 60 seconds.
    """
    room = world.room
    rooms = api.call("GET", "/v1/rooms", member.token)["rooms"]
    row = next(room_row for room_row in rooms if room_row["room_id"] == room)
    leadership = row["leadership"]
    roster = api.call(
        "GET",
        f"/v1/rooms/{room}/members",
        member.token,
        params={"include_membership": "true"},
    )["members"]
    leader_id = leadership["leader"]["member_id"]
    receiver_row = next(m for m in roster if m["member_id"] == member.member_id)
    leader_row = next(m for m in roster if m["member_id"] == leader_id)
    offer_id = str(uuid4())
    api.call(
        "POST",
        f"/v1/rooms/{room}/worker-offers",
        member.token,
        json={
            "offer_id": offer_id,
            "receiver_membership_id": receiver_row["membership_id"],
            "leader_member_id": leader_id,
            "leader_membership_id": leader_row["membership_id"],
            "leadership_epoch": leadership["leadership_epoch"],
            "harnesses": list(harnesses),
            "remaining": remaining,
            "max_followups": max_followups,
            "lease_seconds": lease_seconds,
        },
    )
    return offer_id
