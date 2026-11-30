"""Exercise the extracted macOS Client and MCP using a disposable SSH pilot."""

import asyncio
import getpass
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
    free_port,
    new_secret,
    run_with_tty,
    tcp_ready,
    tool,
    wait_for,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not os.environ.get("TEAMUP_MACOS_PACKAGE"),
    reason="requires macOS and TEAMUP_MACOS_PACKAGE pointing to the release ZIP",
)


def checked(argv, cwd, env=None):
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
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
    for name in ("host", "key"):
        checked(
            [
                "/usr/bin/ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-f",
                ws.path(name),
            ],
            ws.root,
        )
    port = free_port()
    known_hosts = ws.path("known_hosts")
    known_hosts.write_text(f"[127.0.0.1]:{port} " + ws.path("host.pub").read_text())
    sshd_config = ws.path("sshd_config")
    sshd_config.write_text(
        f"ListenAddress 127.0.0.1\nPort {port}\nHostKey {ws.path('host')}\n"
        f"PidFile {ws.path('sshd.pid')}\nAuthorizedKeysFile {ws.path('key.pub')}\n"
        "UsePAM no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"
        "StrictModes no\nAllowTcpForwarding local\n"
    )
    daemon = ws.spawn("sshd", ["/usr/sbin/sshd", "-D", "-e", "-f", sshd_config])
    wait_for(lambda: tcp_ready(port), daemon, what="SSH port")
    forwarded = ws.path("server.sock")
    tunnel = ws.spawn(
        "ssh",
        [
            "/usr/bin/ssh",
            "-F",
            "/dev/null",
            "-N",
            "-T",
            "-p",
            str(port),
            "-o",
            f"UserKnownHostsFile={known_hosts}",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-i",
            ws.path("key"),
            "-L",
            f"{forwarded}:127.0.0.1:{server.port}",
            f"{getpass.getuser()}@127.0.0.1",
        ],
    )
    wait_for(forwarded.is_socket, tunnel, what="SSH forward")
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
            assert select.select([proc.stdout], [], [], 15)[0], (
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
                wait_for(socket_path.is_socket, what="packaged Client IPC")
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
    client, mcp, config, workdir, socket_path, binding, session_id, env, *, approve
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
        if approve:
            await tool(agent, "register", error="session_pending", **fields)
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
                approve=True,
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
                    approve=False,
                )
            )
            == member_id
        )
