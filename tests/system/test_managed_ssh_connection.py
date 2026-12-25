"""The macOS launcher and real Client through disposable loopback OpenSSH."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

import httpx
import pytest
from _stack import (
    ROOT,
    Server,
    command,
    new_secret,
    run_process,
    run_with_tty,
    wait_for,
)
from teamup_client.ipc import ClientError, call

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests.scenarios._ssh_fixture import SSHFixture

pytestmark = [
    pytest.mark.macos,
    pytest.mark.skipif(sys.platform != "darwin", reason="macOS launcher and OpenSSH"),
]
DESKTOP = ROOT / "client/macos/desktop"


@pytest.fixture
def managed_stack(ws):
    password = new_secret()
    server = Server(ws, {})
    argv, env = command("server")
    code, output = run_with_tty(
        [*argv, "accounts", "--db", str(server.db), "create", "alice"],
        [password, password], env,
    )
    assert code == 0 and "create succeeded" in output
    server.start()
    ssh = SSHFixture(ws, server.port).start()
    provider = ws.path("ssh_provider.py")
    provider.write_text(
        "import os, sys\n"
        f"os.execv(sys.executable, [sys.executable, '-I', {str(DESKTOP / '../../shared/desktop/ssh.py')!r}, "
        f"'--ssh-config', {str(ssh.client_config)!r}, *sys.argv[1:]])\n"
    )
    return server, ssh, provider, password


def launch(ws, provider, *options):
    return run_process(
        [
            sys.executable, "-I", str(DESKTOP / "launch.py"),
            "--client", str(Path(sys.executable).with_name("teamup-client")),
            "--ssh-provider", str(provider),
            "--config", str(ws.path("client.json")),
            "--state-dir", str(ws.path("desktop")),
            *options,
        ],
        capture_output=True, text=True, timeout=30,
    )


@contextmanager
def private_console(endpoint):
    url, login_socket = endpoint.strip().splitlines()
    base, credential = url.split("/#")
    with httpx.Client(
        base_url=base, transport=httpx.HTTPTransport(uds=login_socket),
        headers={"Authorization": "Bearer " + credential, "Origin": base}, timeout=8,
    ) as client:
        yield client, Path(login_socket)


def ssh_child(client_pid, forward):
    output = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid=,command="], text=True, env=minimal_env())
    rows = [line.split(maxsplit=2) for line in output.splitlines()]
    providers = {
        pid for pid, parent, command in rows
        if parent == str(client_pid) and f"--socket {forward}" in command
    }
    return next(
        (int(pid) for pid, parent, command in rows
         if parent in providers and command.startswith("/usr/bin/ssh -N -T -S ")),
        None,
    )


def test_setup_rejects_unknown_host_and_keeps_profile_absent(ws, managed_stack):
    server, ssh, provider, _ = managed_stack
    ssh.root.joinpath("known_hosts").write_text("")
    setup = launch(ws, provider, "--connection-setup", ssh.host, str(server.port))
    assert setup.returncode == 0, setup.stderr
    assert json.loads(setup.stdout) == {
        "state": "setup_required", "intent": "disconnected", "error": "host_verification_failed",
    }
    assert not ws.path("client.json").exists()


def test_managed_client_attachment_disconnect_and_recovery(ws, managed_stack):
    server, ssh, provider, password = managed_stack
    setup_status = launch(ws, provider)
    assert setup_status.returncode == 0, setup_status.stderr
    assert json.loads(setup_status.stdout) == {"state": "setup_required", "intent": "disconnected"}

    external_dir = ws.path("external")
    external_dir.mkdir(mode=0o700)
    external = external_dir / "forward.sock"
    external_process = ws.spawn("external-ssh", [
        "/usr/bin/ssh", "-F", str(ssh.client_config), "-N", "-T",
        "-L", f"{external}:127.0.0.1:{server.port}", ssh.host,
    ])
    wait_for(external.is_socket, external_process, PROCESS_START_TIMEOUT, "external forward")

    setup = launch(ws, provider, "--connection-setup", ssh.host, str(server.port))
    assert setup.returncode == 0, setup.stderr
    profile = ws.path("client.json")
    assert profile.is_file(), setup.stdout
    config = json.loads(profile.read_text())
    forward = Path(config["server_socket"])
    agent_socket = Path(config["socket_path"])
    pid = int(agent_socket.with_name(agent_socket.name + ".desktop").joinpath("client.pid").read_text())
    login_socket = Path(setup.stdout.strip().splitlines()[1])
    try:
        key = new_secret()
        config["bindings"] = [{
            "binding_key": key,
            "member_token": new_secret(),
            "harness_instance_id": "macos-ssh-test",
            "session_key": "test",
        }]
        profile.write_text(json.dumps(config))
        with private_console(setup.stdout) as (client, login_socket):
            def status():
                response = client.get("/api/connection")
                response.raise_for_status()
                return response.json()

            wait_for(lambda: status()["state"] == "ready", what="managed forward")
            original_ssh = ssh_child(pid, forward)
            assert original_ssh is not None
            assert forward.is_socket()
            with ThreadPoolExecutor(max_workers=2) as executor:
                reopen = list(executor.map(lambda _: launch(ws, provider), range(2)))
            assert all(item.returncode == 0 and item.stdout == setup.stdout for item in reopen)
            assert ssh_child(pid, forward) == original_ssh
            assert client.post("/api/login", json={"username": "alice", "password": password}).is_success
            assert asyncio.run(call(agent_socket, key, "register", {"name": "Agent", "description": "Checks the managed SSH workflow."}))
            assert asyncio.run(call(agent_socket, key, "list_rooms", {})) == {"rooms": []}

            # Only the private desktop socket and its current owner credential can set intent.
            assert client.post("/api/connection", json={"intent": "disconnected"}, headers={"Authorization": ""}).status_code == 401
            assert client.post("/api/connection", json={"intent": "disconnected"}, headers={"Origin": ""}).status_code == 403
            assert client.post("/api/connection", json={"intent": "disconnected", "profile": "other"}).status_code == 400
            assert httpx.get(client.base_url.join("/api/connection"), headers={"Authorization": client.headers["Authorization"]}, trust_env=False).status_code == 404

            # An unexpected exit gets one replacement without replacing agent IPC.
            agent_identity = agent_socket.stat()
            os.kill(original_ssh, signal.SIGTERM)
            wait_for(
                lambda: status()["state"] == "ready" and ssh_child(pid, forward) not in {None, original_ssh},
                what="replacement SSH process",
            )
            assert os.path.samestat(agent_identity, agent_socket.stat())
            assert asyncio.run(call(agent_socket, key, "list_rooms", {})) == {"rooms": []}

            disconnect = client.post("/api/connection", json={"intent": "disconnected"})
            assert disconnect.json() == {"state": "disconnected", "intent": "disconnected"}
            assert not forward.exists()
            assert ssh_child(pid, forward) is None
            assert os.path.samestat(agent_identity, agent_socket.stat())
            argv, env = command("client")
            sessions = run_process(
                [*argv, "sessions", "--config", str(profile)],
                env=minimal_env(env), capture_output=True, text=True, timeout=8,
            )
            assert sessions.returncode == 0, sessions.stderr
            assert len(json.loads(sessions.stdout)["sessions"]) == 1
            with pytest.raises(ClientError, match="Server is unavailable"):
                asyncio.run(call(agent_socket, key, "list_rooms", {}))
            assert launch(ws, provider).stdout == setup.stdout
            assert status() == disconnect.json()
            assert not forward.exists()
            with httpx.Client(base_url=server.url, transport=httpx.HTTPTransport(uds=str(external))) as independent:
                assert independent.get("/v1/version").is_success

            restart = client.post("/api/connection", json={"intent": "connected"})
            assert restart.is_success
            wait_for(lambda: status()["state"] == "ready", what="manual reconnect")
            assert asyncio.run(call(agent_socket, key, "list_rooms", {})) == {"rooms": []}
    finally:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        wait_for(lambda: not login_socket.exists(), what="Client cleanup")
        wait_for(lambda: not forward.exists(), what="forward cleanup")


def test_stop_for_update_releases_owned_sockets_and_preserves_intent(ws, managed_stack):
    server, ssh, provider, password = managed_stack
    setup = launch(ws, provider, "--allow-stop-for-update", "--connection-setup", ssh.host, str(server.port))
    assert setup.returncode == 0, setup.stderr
    config = json.loads(ws.path("client.json").read_text())
    forward = Path(config["server_socket"])
    agent_socket = Path(config["socket_path"])
    state = agent_socket.with_name(agent_socket.name + ".desktop")
    pid = int((state / "client.pid").read_text())
    stop_route = "/api/connection/stop-for-update"

    try:
        with private_console(setup.stdout) as (owner, login_socket):
            wait_for(
                lambda: owner.get("/api/connection").json()["state"] == "ready",
                what="managed forward",
            )
            login = owner.post("/api/login", json={"username": "alice", "password": password})
            login.raise_for_status()
            assert agent_socket.is_socket()
            assert owner.post(stop_route, headers={"Authorization": ""}).status_code == 401
            assert owner.post(stop_route, headers={"Origin": ""}).status_code == 403
            assert httpx.post(
                owner.base_url.join(stop_route), headers=dict(owner.headers), trust_env=False,
            ).status_code == 404
            assert owner.post(stop_route, json={"other_profile": "wrong"}).status_code == 400
            assert owner.post(stop_route + "?profile=other").status_code == 400
            saved_profile = ws.path("client.json").read_bytes()
            response = owner.post(stop_route)
            assert response.status_code == 200, response.text
            assert response.json() == {"state": "stopping"}
            wait_for(lambda: not login_socket.exists(), what="Client owner socket cleanup")
            assert not agent_socket.exists()
            assert not forward.exists()
            assert ws.path("client.json").read_bytes() == saved_profile
    finally:
        if agent_socket.exists() or forward.exists():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)

    restarted = launch(ws, provider, "--allow-stop-for-update")
    assert restarted.returncode == 0, (
        restarted.stderr + (state / "client.log").read_text()
    )
    restart_pid = int((state / "client.pid").read_text())
    try:
        with private_console(restarted.stdout) as (owner, login_socket):
            wait_for(
                lambda: owner.get("/api/connection").json() == {"state": "ready", "intent": "connected"},
                what="unchanged connected intent after upgrade preparation",
            )
            assert owner.post(stop_route).json() == {"state": "stopping"}
            wait_for(lambda: not login_socket.exists(), what="restarted Client cleanup")
    finally:
        if login_socket.exists():
            with suppress(ProcessLookupError):
                os.kill(restart_pid, signal.SIGTERM)


def test_update_stops_the_app_client_without_stopping_an_external_forward(ws, managed_stack):
    server, ssh, provider, password = managed_stack
    forwarded = ws.path("external.sock")
    external = ws.spawn("external-ssh", [
        "/usr/bin/ssh", "-F", ssh.client_config, "-N", "-T",
        "-o", "ExitOnForwardFailure=yes",
        "-L", f"{forwarded}:127.0.0.1:{server.port}", ssh.host,
    ])
    wait_for(forwarded.is_socket, external, PROCESS_START_TIMEOUT, "external SSH forward")
    agent_socket = ws.path("client.sock")
    config = ws.path("client.json")
    config.touch(mode=0o600)
    config.write_text(json.dumps({
        "server_url": server.url,
        "server_socket": str(forwarded),
        "socket_path": str(agent_socket),
        "bindings": [],
    }))
    started = launch(ws, provider, "--allow-stop-for-update")
    assert started.returncode == 0, started.stderr
    pid = int(next(ws.path("desktop").glob("*/client.pid")).read_text())
    try:
        with private_console(started.stdout) as (owner, login_socket):
            response = owner.post("/api/login", json={"username": "alice", "password": password})
            response.raise_for_status()
            assert agent_socket.is_socket()
            assert owner.post("/api/connection/stop-for-update").json() == {"state": "stopping"}
            wait_for(lambda: not login_socket.exists(), what="app-owned Client shutdown")
            assert not agent_socket.exists()
            assert external.alive()
            with httpx.Client(base_url=server.url, transport=httpx.HTTPTransport(uds=str(forwarded))) as independent:
                assert independent.get("/v1/version").is_success
    finally:
        if login_socket.exists():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)


def test_settings_probes_explicit_ssh_key_and_port_before_creating_profile(ws, managed_stack):
    from teamup_client.settings import handle

    server, ssh, provider, _ = managed_stack
    # Only the alias and pinned host key come from the fixture's OpenSSH config.
    ssh.client_config.write_text("\n".join(
        line for line in ssh.client_config.read_text().splitlines()
        if not line.strip().startswith(("IdentityFile ", "Port "))
    ) + "\n")
    target = ws.path("named/client.json")
    draft = {
        "provider": "ssh",
        "values": {
            "host": ssh.host, "ssh_port": str(ssh.port), "remote_port": str(server.port),
            "identity_file": str(ssh.root / "user_key"),
        },
    }
    assert asyncio.run(handle({**draft, "op": "test"}, provider)) == {"state": "ready"}
    assert not target.exists()
    assert asyncio.run(handle({**draft, "op": "create", "config": str(target)}, provider)) == {"state": "ready"}
    saved = json.loads(target.read_text())
    assert saved["managed_ssh"]["ssh_port"] == ssh.port
    assert saved["managed_ssh"]["identity_file"] == str(ssh.root / "user_key")
    assert "account_token" not in saved
    assert not Path(saved["server_socket"]).exists()


def test_settings_refuses_to_publish_a_forward_with_no_teamup_listener(ws, managed_stack):
    from teamup_client._connection import TransportError
    from teamup_client.settings import handle

    server, ssh, provider, _ = managed_stack
    target = ws.path("wrong/client.json")
    # The SSH fixture accepts the host and key but only forwards to the actual Server.
    draft = {
        "provider": "ssh", "op": "create", "config": str(target),
        "values": {"host": ssh.host, "remote_port": str(1 if server.port != 1 else 2)},
    }
    with pytest.raises(TransportError, match="server_unavailable"):
        asyncio.run(handle(draft, provider))
    assert not target.exists()


def test_first_run_setup_publishes_the_original_ssh_profile_and_the_launcher_opens_sign_in(ws, managed_stack):
    # First run (#571): the screen's SSH choice goes through the settings
    # helper's `setup` operation, with a user, port and key the old form lacked.
    from teamup_client.communication import ProviderError
    from teamup_client.settings import handle

    server, ssh, provider, _ = managed_stack
    ssh.client_config.write_text("\n".join(
        line for line in ssh.client_config.read_text().splitlines()
        if not line.strip().startswith(("IdentityFile ", "Port "))
    ) + "\n")
    profile = ws.path("client.json")
    assert json.loads(launch(ws, provider).stdout) == {"state": "setup_required", "intent": "disconnected"}
    values = {
        "host": ssh.host, "ssh_port": str(ssh.port), "remote_port": str(server.port),
        "identity_file": str(ssh.root / "user_key"),
    }
    draft = {"op": "setup", "provider": "ssh", "config": str(profile)}

    # An unverified host publishes nothing and can be retried.
    known_hosts = ssh.root / "known_hosts"
    trusted = known_hosts.read_text()
    known_hosts.write_text("")
    from teamup_client._connection import TransportError

    with pytest.raises(TransportError, match="host_verification_failed"):
        asyncio.run(handle({**draft, "values": values}, provider))
    assert not profile.exists()
    known_hosts.write_text(trusted)

    assert asyncio.run(handle({**draft, "values": values}, provider)) == {"state": "ready"}
    saved = json.loads(profile.read_text())
    assert saved["managed_ssh"] == {
        "host": ssh.host, "remote_port": server.port, "ssh_port": ssh.port,
        "identity_file": str(ssh.root / "user_key"),
    }
    assert "account_token" not in saved and saved["bindings"] == []
    agent_socket = Path(saved["socket_path"])
    assert agent_socket.parent.name.startswith(".teamup-") and agent_socket.parent.parent == profile.parent.resolve()

    # A second attempt never replaces the published profile.
    before = profile.read_bytes()
    with pytest.raises(ProviderError, match="profile_exists"):
        asyncio.run(handle({**draft, "values": {**values, "remote_port": "1"}}, provider))
    assert profile.read_bytes() == before

    # The desktop launcher now opens the Client, which waits for sign-in.
    started = []

    def open_client(socket_path):
        opened = launch(ws, provider)
        with suppress(OSError, ValueError):
            pid_file = socket_path.with_name(socket_path.name + ".desktop") / "client.pid"
            started.append(int(pid_file.read_text()))
        assert opened.returncode == 0, opened.stderr
        return opened.stdout

    def exited(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    try:
        with private_console(open_client(agent_socket)) as (console, _):
            assert console.get("/api/login").json()["state"] == "sign_in_required"
            assert console.get("/api/destination").json() == {
                "destination": {"transport": "ssh", "host": ssh.host, "port": server.port},
            }
            # That Client waits for sign-in, with no socket yet. The person
            # disconnects, and then the profile file is deleted.
            assert not agent_socket.exists()
            disconnected = {"state": "disconnected", "intent": "disconnected"}
            assert console.post("/api/connection", json={"intent": "disconnected"}).json() == disconnected
            intent = agent_socket.with_name(agent_socket.name + ".connection.intent")
            assert intent.read_text() == "disconnected\n"
            profile.unlink()

            # Setting up again is not refused, and the launcher opens a Client of
            # the new profile, which has no saved intent (#762).
            first_run_test = {**draft, "op": "test", "first_run": True, "values": values}
            assert asyncio.run(handle(first_run_test, provider)) == {"state": "ready"}
            assert not profile.exists()
            assert asyncio.run(handle({**draft, "values": values}, provider)) == {"state": "ready"}
            new_socket = Path(json.loads(profile.read_text())["socket_path"])
            assert new_socket.parent != agent_socket.parent
            with private_console(open_client(new_socket)) as (new_console, _):
                assert len(set(started)) == 2
                assert new_console.get("/api/login").json()["state"] == "sign_in_required"
                assert new_console.get("/api/connection").json()["intent"] == "connected"
                # The Client of the deleted profile still has its own state.
                assert console.get("/api/connection").json() == disconnected
                assert intent.read_text() == "disconnected\n"
    finally:
        # Whatever failed above, no Client this test started is left running.
        for pid in started:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        for pid in started:
            try:
                wait_for(lambda pid=pid: exited(pid), None, 10, "first-run Client shutdown")
            except BaseException:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                raise
