"""Exercise the extracted macOS Client and MCP using a disposable SSH pilot."""

import asyncio
import json
import os
import select
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from _stack import (
    Server,
    command,
    new_secret,
    run_with_tty,
    tool,
    wait_for,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests.scenarios._ssh_fixture import SSHFixture

pytestmark = [
    pytest.mark.macos,
    pytest.mark.skipif(
        sys.platform != "darwin" or not os.environ.get("TEAMUP_MACOS_PACKAGE"),
        reason="requires macOS and TEAMUP_MACOS_PACKAGE pointing to the release ZIP",
    ),
]


def checked(argv, cwd, env=None):
    return subprocess.run(
        argv,
        cwd=cwd,
        env=minimal_env() if env is None else env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout


def install(ws, package):
    installed = ws.path("Applications With Spaces")
    installed.mkdir(exist_ok=True)
    checked(["/usr/bin/ditto", "-x", "-k", Path(package).resolve(), installed], ws.root)
    bundle = installed / "TeamUp.app"
    checked(["/usr/bin/codesign", "--verify", "--deep", "--strict", bundle], ws.root)
    return bundle


def pilot_socket(ws, server):
    ssh = SSHFixture(ws, server.port).start()
    forwarded = ws.path("server.sock")
    tunnel = ws.spawn(
        "ssh",
        [
            "/usr/bin/ssh",
            "-F",
            ssh.client_config,
            "-N",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"{forwarded}:127.0.0.1:{server.port}",
            ssh.host,
        ],
    )
    wait_for(forwarded.is_socket, tunnel, PROCESS_START_TIMEOUT, "SSH forward")
    return forwarded


@contextmanager
def packaged_client(bundle, config, socket_path, workdir, username, password, env):
    resources = bundle / "Contents/Resources"
    client = resources / "runtime/bin/teamup-client"
    command = [client, "serve", "--config", config, "--desktop-console"]
    with subprocess.Popen(
        command,
        cwd=workdir,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert select.select([proc.stdout], [], [], PROCESS_START_TIMEOUT)[0], (
                "Client console did not start"
            )
            address = proc.stdout.readline().strip()
            owner_socket = proc.stdout.readline().strip() if address else ""
            origin, token = address.rstrip().split("#")
            headers = {"Authorization": f"Bearer {token}", "Origin": origin.rstrip("/")}
            with (
                httpx.Client(
                    base_url=origin,
                    headers=headers,
                    transport=httpx.HTTPTransport(uds=owner_socket),
                    trust_env=False,
                    timeout=10,
                ) as owner,
                httpx.Client(
                    base_url=origin, headers=headers, trust_env=False
                ) as console,
            ):
                assert owner.get("/api/login").json()["state"] == "sign_in_required"
                response = owner.post(
                    "/api/login", json={"username": username, "password": password}
                )
                response.raise_for_status()
                assert owner.post("/api/connection/stop-for-update").status_code == 404
                wait_for(
                    socket_path.is_socket, timeout=PROCESS_START_TIMEOUT, what="packaged Client IPC"
                )
                assert checked(
                    [
                        resources / "runtime/bin/python",
                        "-IB",
                        resources / "launch.py",
                        "--config",
                        config,
                        "--client",
                        client,
                        "--state-dir",
                        workdir / "Launcher",
                    ],
                    workdir,
                    env,
                ).splitlines() == [address, owner_socket]
                manifest = json.loads((resources / "runtime/build.json").read_text())
                versions = console.get("/api/versions")
                versions.raise_for_status()
                assert versions.json()["client_version"] == manifest["version"]
                yield client, resources / "runtime/bin/teamup-mcp", manifest["version"]
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            assert proc.returncode == 0, proc.stderr.read()


async def register(
    client, mcp, config, workdir, socket_path, binding, session_id, env, *, released
):
    params = StdioServerParameters(
        command=str(mcp),
        cwd=workdir,
        env=env
        | {
            "TEAMUP_SOCKET": str(socket_path),
            "TEAMUP_BINDING_KEY": binding["binding_key"],
            "CLAUDE_CODE_SESSION_ID": session_id,
        },
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as agent,
    ):
        await agent.initialize()
        fields = {
            "name": "Pilot QA",
            "description": "Verifies the installed Client package.",
        }
        # The package under test lets a signed-in chat in by itself (docs/modules/joining.md, the rule).
        # An earlier release may still ask the owner first.
        if released and (first := await agent.call_tool("teamup_register", fields)).isError:
            assert first.content[0].text.startswith("session_pending: "), first
            await asyncio.to_thread(
                checked,
                [
                    client,
                    "sessions",
                    "--config",
                    config,
                    "approve",
                    binding["harness_instance_id"],
                    session_id,
                ],
                workdir,
                env,
            )
        return (await tool(agent, "register", **fields))["member_id"]


def test_macos_client_package_sign_in_and_upgrade(ws):
    current = os.environ["TEAMUP_MACOS_PACKAGE"]
    previous = os.environ.get("TEAMUP_MACOS_PREVIOUS_PACKAGE")
    first = install(ws, previous or current)
    workdir = ws.path("Disposable Home")
    workdir.mkdir(mode=0o700)
    env = {"HOME": str(workdir), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}

    username, password = "alice", new_secret()
    server = Server(ws, {})
    argv, server_env = command("server")
    status, output = run_with_tty(
        [*argv, "accounts", "--db", str(server.db), "create", username],
        [password, password],
        server_env,
    )
    assert status == 0, output
    server.start()
    forwarded = pilot_socket(ws, server)
    config = workdir / "client.json"
    socket_path = ws.path("client.sock")
    runtime = first / "Contents/Resources/runtime/bin"
    binding = json.loads(
        checked(
            [
                runtime / "teamup-client",
                "init-install",
                "claude-code-local",
            ],
            workdir,
            env,
        )
    )
    config.touch(mode=0o600)
    config.write_text(
        json.dumps(
            {
                "server_url": server.url,
                "server_socket": str(forwarded),
                "socket_path": str(socket_path),
                "bindings": [],
                "installs": [binding],
            }
        )
    )
    session_id = str(uuid.uuid4())
    with packaged_client(
        first, config, socket_path, workdir, username, password, env
    ) as installed:
        client, mcp, first_version = installed
        member_id = asyncio.run(
            register(
                client,
                mcp,
                config,
                workdir,
                socket_path,
                binding,
                session_id,
                env,
                released=bool(previous),
            )
        )

    private_profile = config.read_bytes()
    archived = first.with_name("Previous TeamUp.app")
    first.rename(archived)
    updated = install(ws, current)
    assert updated == first
    assert config.read_bytes() == private_profile
    assert config.stat().st_mode & 0o077 == 0
    with packaged_client(
        updated, config, socket_path, workdir, username, password, env
    ) as installed:
        client, mcp, current_version = installed
        if previous:
            assert current_version != first_version
        assert (
            asyncio.run(
                register(
                    client,
                    mcp,
                    config,
                    workdir,
                    socket_path,
                    binding,
                    session_id,
                    env,
                    released=False,
                )
            )
            == member_id
        )
