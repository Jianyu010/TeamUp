"""Isolated Windows owner attachment against a real local Server."""

import asyncio
import json
import sys
from contextlib import suppress
from pathlib import Path

import httpx
import pytest
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native owner attachment")
def test_native_owner_workspace_and_guarded_room_reads(tmp_path):
    async def scenario():
        root = Path(tmp_path)
        port = available_port()
        developer = Developer(root, "synthetic", port)
        keys = json.dumps({"synthetic": developer.enrollment_key})
        with process(
            "teamup_server.main", "server/src", ["--db", private_data_dir(root) / "server.db", "--port", port],
            root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys},
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with developer.daemon():
                async with developer.agent() as agent:
                    member = await tool(agent, "register", name="Smoke agent", description="Isolated native Console smoke")
                    room = await tool(agent, "create_room", name="Synthetic smoke room")
                    room_id = room["room_id"]
                    board = await tool(agent, "get_board", room_id=room_id)
                    await tool(agent, "ack_board", room_id=room_id, version=board["version"])
                    await tool(agent, "send_message", room_id=room_id, client_message_id="native-smoke", text="Synthetic smoke message")
                    cli = await asyncio.create_subprocess_exec(
                        sys.executable, "-m", "teamup_client.main", "console-endpoint", "--config", str(developer.config_path),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
                    )
                    try:
                        stdout, stderr = await asyncio.wait_for(cli.communicate(), 30)
                    finally:
                        if cli.returncode is None:
                            with suppress(ProcessLookupError):
                                cli.kill()
                            await cli.wait()
                    assert cli.returncode == 0, stderr.decode(errors="replace")
                    origin, credential = stdout.decode().strip().split("/#")
                    auth = {"Authorization": "Bearer " + credential}
                    async with httpx.AsyncClient(base_url=origin, trust_env=False, timeout=60) as client:
                        response = await client.get("/api/workspace", headers={**auth, "X-TeamUp-Native-Workspace": "1"})
                        assert response.status_code == 200
                        workspace = response.json()
                        assert workspace["expected_actor_supported"] is True
                        assert workspace["room_history_epoch"]
                        session = next(item for item in workspace["sessions"] if item.get("member_id") == member["member_id"])
                        assert any(item["id"] == room_id for item in workspace["rooms"])
                        headers = {**auth, "X-TeamUp-Expected-Member": member["member_id"]}
                        params = {"session": session["id"], "room": room_id}
                        for route in ("room", "room-members", "room-board"):
                            result = await client.get("/api/" + route, params=params, headers=headers)
                            assert result.status_code == 200, (route, result.text)
                            data = result.json()
                            assert data["state"] == "ready", (route, data)
                            if route == "room":
                                assert any(item["text"] == "Synthetic smoke message" for item in data["messages"])
                            elif route == "room-members":
                                assert any(item["id"] == member["member_id"] for item in data["members"])
                            else:
                                assert data["board"]["version"] == board["version"]
                        stale = await client.get("/api/room-board", params=params, headers={**headers, "X-TeamUp-Expected-Member": "00000000-0000-4000-8000-000000000099"})
                        assert stale.status_code == 409
                        assert stale.json()["state"] == "member_identity_changed"

    asyncio.run(scenario())
