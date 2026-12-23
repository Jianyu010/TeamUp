"""The desktop launcher attaches to a running Client through its public interfaces."""

import asyncio
import os
from urllib.parse import urlsplit

import httpx
import pytest
from _stack import (
    ROOT,
    Developer,
    Server,
    allow,
    clean_env,
    command,
    new_secret,
    run_process,
    run_with_tty,
    tool,
)

from tests.scenarios._scenario_browser import account_cli

pytestmark = pytest.mark.macos


@pytest.fixture
def headless_client(ws, workspace_venv):
    password = new_secret()
    server = Server(ws, {}, bin_dir=workspace_venv)
    account_cli(server, "create", "alice", password=password)
    server.start()
    developer = Developer(
        ws, "alice", server, bin_dir=workspace_venv, credentials=False, notify=False,
    )
    argv, env = command("client", workspace_venv)
    status, _ = run_with_tty(
        [*argv, "login", "--config", str(developer.config_path), "--username", "alice"],
        [password], env,
    )
    assert status == 0, "Could not sign in the headless test Client"
    return developer.start()


def launch(developer, profile, state):
    return run_process(
        [str(developer.bin_dir / "python"), "-I", str(ROOT / "client/macos/desktop/launch.py"),
         "--client", str(developer.bin_dir / "teamup-client"),
         "--config", str(profile), "--state-dir", str(state)],
        env=clean_env(), capture_output=True, text=True, timeout=allow(30),
    )


@pytest.mark.scenario("NS-15.14", "Desktop attachment keeps the headless Client and agent online")
def test_desktop_attachment_keeps_headless_client_online(headless_client):
    developer = headless_client
    state = developer.ws.path("launcher")
    original_socket = developer.socket_path.stat()

    async def attach_while_connected():
        async with developer.agent() as agent:
            member = await tool(agent, "register", name="Reviewer", description="Checks releases")
            room = await tool(agent, "create_room", name="Attachment test")
            first = await asyncio.to_thread(launch, developer, developer.config_path, state)
            assert first.returncode == 0, first.stderr
            parts = first.stdout.strip().splitlines()
            assert len(parts) == 2
            url = urlsplit(parts[0])
            async with httpx.AsyncClient(
                base_url=f"http://{url.netloc}", headers={"Authorization": f"Bearer {url.fragment}"},
                trust_env=False,
            ) as console:
                assert (await console.get("/api/login")).json() == {"state": "ready"}
                response = await console.get("/api/workspace")
                assert response.status_code == 200
                workspace = response.json()
                assert member["member_id"] in {session["member_id"] for session in workspace["sessions"]}
                assert room["room_id"] in {item["id"] for item in workspace["rooms"]}
                assert (await console.get("/api/workspace", headers={"Authorization": ""})).status_code == 401
            listed = await tool(agent, "list_rooms")
            assert room["room_id"] in {item["room_id"] for item in listed["rooms"]}
            second = await asyncio.to_thread(launch, developer, developer.config_path, state)
            assert second.returncode == 0, second.stderr
            same_endpoint = first.stdout == second.stdout
            assert same_endpoint, "Reopening the desktop Console changed the endpoint"

    asyncio.run(asyncio.wait_for(attach_while_connected(), allow(90)))
    assert developer.proc.alive()
    assert os.path.samestat(original_socket, developer.socket_path.stat())
    assert not list(state.glob("*/client.pid"))


@pytest.mark.scenario("NS-15.15", "Desktop attachment rejects a different profile on the same socket")
def test_desktop_attachment_rejects_different_profile(headless_client):
    developer = headless_client
    other = developer.config_path.with_name("other.json")
    other.touch(mode=0o600)
    other.write_bytes(developer.config_path.read_bytes())
    original_socket = developer.socket_path.stat()
    state = developer.ws.path("launcher")

    result = launch(developer, other, state)

    assert result.returncode == 1
    endpoint_received = bool(result.stdout)
    assert not endpoint_received, "The launcher returned a Console endpoint for the wrong profile"
    assert "selected profile" in result.stderr
    assert developer.proc.alive()
    assert os.path.samestat(original_socket, developer.socket_path.stat())
    assert not list(state.glob("*/client.pid"))
