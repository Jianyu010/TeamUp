"""What the Client must not do with the record of how a member came in (#983, step 1).

Contract: docs/modules/member-origin.md. The Client and the Server are real, and every call goes
through the Client's socket or its MCP server. The Server's own rules are in
tests/server/src/teamup_server/test_member_origin.py.
"""

import asyncio
import json
import os
import secrets
import subprocess
import sys
from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError, call
from test_worker_client_loss import (
    client,
    lab,  # noqa: F401 - the fixture
)

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

posix_workers = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


@posix_workers
@pytest.mark.parametrize("force", [False, True], ids=["plain", "force"])
def test_a_worker_installation_cannot_connect_to_a_member(lab, force):  # noqa: F811
    """Its members come only from the supervisor. Otherwise a worker could speak as a normal session."""
    config = json.loads(lab.dev.config_path.read_text())
    config["installs"].append({"harness_instance_id": "ordinary", "binding_key": secrets.token_urlsafe(32)})
    lab.dev.config_path.write_text(json.dumps(config))
    keys = {entry["harness_instance_id"]: entry["binding_key"] for entry in config["installs"]}
    sessions = {name: str(uuid4()) for name in ("first", "worker", "successor")}
    installs = {"first": "ordinary", "worker": "workers", "successor": "ordinary"}

    def ask(who, method, **params):
        session = {"kind": "dsh", "id": sessions[who]}
        return asyncio.run(call(lab.dev.socket_path, keys[installs[who]], method, params, session))

    with client(lab, "workers"):
        for name, session in sessions.items():
            with pytest.raises(ClientError):  # A session that nobody approved makes itself known this way.
                ask(name, "list_rooms")
            subprocess.run(
                [sys.executable, "-m", "teamup_client.main", "sessions", "--config", lab.dev.config_path,
                 "approve", installs[name], session],
                env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
                capture_output=True, timeout=30, check=True,
            )
        member = ask("first", "register", name="Reviewer", description="Reviews changes.")["member_id"]
        ask("first", "release_binding")
        with pytest.raises(ClientError) as refused:
            ask("worker", "connect_binding", member_id=member, force=force)
        assert refused.value.code not in {"unavailable", "outcome_unknown", "not_sent"}, refused.value
        assert ask("worker", "binding_status")["state"] != "bound"
        # The member was free all the time: an ordinary session gets it.
        ask("successor", "connect_binding", member_id=member, force=force)
        status = ask("successor", "binding_status")
        assert (status["state"], status["bound_member"]["member_id"]) == ("bound", member)


def test_no_mcp_tool_names_or_records_a_kind(tmp_path):
    """It holds today, and it has to stay so: only Workspace and the command line offer the one-time call."""
    from tests.contract.test_mcp_tools import list_tools

    _, tools = asyncio.run(list_tools(tmp_path / "teamup.sock"))
    assert {"teamup_register", "teamup_connect_binding"} <= {tool.name for tool in tools}
    for tool in tools:
        words = json.dumps([tool.name, tool.inputSchema.get("properties", {})])
        assert "origin" not in words and "requester_member_id" not in words, tool.name
