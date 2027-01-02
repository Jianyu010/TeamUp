"""Codex hooks enroll the same member used by subsequent MCP calls."""

import asyncio
import json
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from test_codex_wake import call
from test_loop import (
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_wake import InstallDeveloper

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._source import CLIENT_PYTHONPATH


async def hook(
    developer,
    thread,
    event="SessionStart",
    *,
    command="codex-hook",
    install="codex-local",
    cwd=None,
    scoped=True,
):
    directory = developer.config_path.parent
    workspace_args = ["--workspace", str(directory)] if scoped else []
    if cwd is None:
        cwd = directory / "private-workspace-sentinel"
        cwd.mkdir(exist_ok=True)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "teamup_client.main",
        command,
        "--config",
        str(developer.config_path),
        "--install",
        install,
        *workspace_args,
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(
        child.communicate(
            json.dumps(
                {
                    "hook_event_name": event,
                    "session_id": thread,
                    "prompt": "private prompt sentinel",
                    "cwd": str(cwd),
                    "transcript_path": "/private/transcript/sentinel",
                }
            ).encode()
        ),
        timeout=PROCESS_START_TIMEOUT,
    )
    assert child.returncode == 0, stderr.decode()
    assert stdout == stderr == b""


def configure(developer, **extra):
    config = json.loads(developer.config_path.read_text())
    config["installs"][0]["harness_instance_id"] = "codex-local"
    config.update(extra)
    developer.config_path.write_text(json.dumps(config))


def server(root, port, developer):
    return process(
        "teamup_server.main",
        "server/src",
        ["--db", private_data_dir(root) / "server.db", "--port", port],
        root / "server.log",
        {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"operator": developer.enrollment_key})},
    )


def create_workspace_escape(outside, escape):
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(escape))
    else:
        escape.symlink_to(outside, target_is_directory=True)


@pytest.mark.parametrize("command", ["codex-hook", "claude-hook"])
def test_hook_requires_workspace_opt_in(command):
    async def verify(root):
        developer = InstallDeveloper(root, "operator", available_port())
        seed_accounts(private_data_dir(root) / "server.db", developer)
        configure(developer)
        workspace = developer.config_path.parent
        outside = root / "operator-other"
        outside.mkdir()
        escape = workspace / "escape"
        create_workspace_escape(outside, escape)
        child = workspace / "child"
        child.mkdir()
        case_alias = workspace.with_name(workspace.name.upper())
        if case_alias.is_dir():
            child = case_alias / child.name
        allowed = str(uuid4())
        with developer.daemon():
            await hook(developer, str(uuid4()), command=command, scoped=False)
            assert developer.sessions() == {}
            for cwd in (outside, escape, "relative", workspace / "missing"):
                await hook(developer, str(uuid4()), command=command, cwd=cwd)
            assert developer.sessions() == {}
            await hook(developer, allowed, "UserPromptSubmit", command=command, cwd=child)
            assert set(developer.sessions()) == {allowed}

    with tempfile.TemporaryDirectory(prefix="tu-scope-", dir=None if sys.platform == "win32" else "/tmp") as root:
        asyncio.run(verify(Path(root)))


async def check_auto_registration(root, port):
    developer = InstallDeveloper(root, "operator", port)
    seed_accounts(private_data_dir(root) / "server.db", developer)
    legacy_thread, new_thread = str(uuid4()), str(uuid4())
    legacy_key = secrets.token_urlsafe(32)
    configure(
        developer,
        bindings=[
            {
                "harness_instance_id": "old-codex-binding",
                "session_key": legacy_thread.upper(),
                "binding_key": legacy_key,
                "member_token": secrets.token_urlsafe(32),
                "codex_install": "codex-local",
            }
        ],
    )

    # A lifecycle event while the Client is down has no effect on the turn.
    await hook(developer, new_thread)
    with server(root, port, developer) as upstream:
        wait_for_start(lambda: tcp_is_ready(port), upstream)
        with developer.daemon():
            async with developer.agent({"TEAMUP_BINDING_KEY": legacy_key}, identity_source=None) as legacy:
                original = await call(
                    legacy,
                    legacy_thread,
                    "register",
                    name="Original Codex",
                    description="Maintains the existing integration.",
                )
                room = await call(
                    legacy, legacy_thread, "create_room", name="Existing room"
                )

            await asyncio.gather(
                hook(developer, new_thread, "SessionStart"),
                hook(developer, new_thread, "UserPromptSubmit"),
                hook(developer, legacy_thread),
                hook(developer, str(uuid4()), "SubagentStart"),
                hook(developer, "not-a-thread", "SessionStart"),
            )
            report = developer.sessions()
            assert set(report) == {new_thread, legacy_thread.upper()}
            legacy_session = report[legacy_thread.upper()]
            assert legacy_session["harness_instance_id"] == "old-codex-binding"
            assert legacy_session["attached"] == "codex"

            async with developer.agent({"TEAMUP_BINDING_KEY": legacy_key}, identity_source=None) as legacy:
                # A different session sees the new member before the new thread calls MCP.
                roster = await call(
                    legacy, legacy_thread, "find_members", q=f"Codex {new_thread[-8:]}"
                )
                (automatic,) = roster["members"]
                assert automatic["name"] == f"Codex {new_thread[-8:]}"
                assert "sentinel" not in json.dumps(automatic)

        with developer.daemon():
            await hook(developer, new_thread, "UserPromptSubmit")
            async with developer.agent(
                {"TEAMUP_BINDING_KEY": developer.install_key},
                identity_source=None,
            ) as mcp:
                args = {"name": "Custom name", "description": "Different profile."}
                assert (await call(mcp, new_thread, "register", **args)) == automatic
                assert (await call(mcp, legacy_thread, "register", **args)) == original
                rooms = await call(mcp, legacy_thread, "list_rooms")
                assert [item["room_id"] for item in rooms["rooms"]] == [room["room_id"]]


async def check_owner_approval(root, port):
    developer = InstallDeveloper(root, "operator", port)
    configure(developer)
    declined, approved = str(uuid4()), str(uuid4())

    with server(root, port, developer) as upstream, developer.daemon():
        wait_for_start(lambda: tcp_is_ready(port), upstream)
        for thread in (declined, approved):
            await hook(developer, thread)
            assert developer.sessions()[thread]["state"] == "pending"
        for action, thread in (("reject", declined), ("approve", approved)):
            developer.owner(
                "sessions",
                "--config",
                str(developer.config_path),
                action,
                "codex-local",
                thread,
            )
            await hook(developer, thread, "UserPromptSubmit")

        async with developer.agent(
            {"TEAMUP_BINDING_KEY": developer.install_key},
            identity_source=None,
        ) as mcp:
            await call(mcp, declined, "list_rooms", "unauthorized")
            assert await call(mcp, approved, "list_rooms") == {"rooms": []}
            roster = await call(mcp, approved, "find_members")
            assert [member["name"] for member in roster["members"]] == [
                f"Codex {approved[-8:]}"
            ]


def test_codex_hook_registers_persistently_and_preserves_existing_identity():
    with tempfile.TemporaryDirectory(prefix="tu-reg-", dir=None if sys.platform == "win32" else "/tmp") as root:
        asyncio.run(check_auto_registration(Path(root), available_port()))


def test_codex_hook_respects_owner_approval_and_rejection():
    with tempfile.TemporaryDirectory(prefix="tu-reg-", dir=None if sys.platform == "win32" else "/tmp") as root:
        asyncio.run(check_owner_approval(Path(root), available_port()))
