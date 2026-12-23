import asyncio
import errno
import json
import os
import re
import secrets
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from test_loop import (
    ROOT,
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._source import CLIENT_PYTHONPATH, SERVER_PYTHONPATH


def password_command(args, password, prompts=1, env=None):
    """Answer the CLI's password prompts without exposing the password in argv."""
    if sys.platform == "win32":
        # Windows has no PTY; the scenario harness stands in a scripted terminal.
        from tests.scenarios._stack import run_with_tty

        status, output = run_with_tty(args, [password] * prompts, env=env)
        assert password not in output, "Password appeared in CLI output"
        assert status == 0, output
        return output
    import pty

    master, slave = pty.openpty()
    child = subprocess.Popen(
        args,
        cwd=ROOT,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=minimal_env(env or {}),
        start_new_session=True,
    )
    os.close(slave)
    buffer = b""
    output = b""
    try:
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if not ready:
                if child.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 8192)
            except OSError as error:
                if error.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            output += chunk
            buffer += chunk
            if prompts and re.search(rb"(?i)password[^\r\n]{0,60}[:?] *$", buffer):
                os.write(master, password.encode() + b"\n")
                buffer = b""
                prompts -= 1
        status = child.wait(timeout=2)
        assert password.encode() not in output, "Password appeared in CLI output"
        assert status == 0, output.decode(errors="replace")
        assert prompts == 0, output.decode(errors="replace")
        return output.decode(errors="replace")
    finally:
        os.close(master)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def login(developer, username, password):
    return password_command(
        [
            sys.executable,
            "-m",
            "teamup_client.main",
            "login",
            "--config",
            str(developer.config_path),
            "--username",
            username,
        ],
        password,
        env={"PYTHONPATH": CLIENT_PYTHONPATH},
    )


async def account_exchange(root, port, admin, prefix="test"):
    a = Developer(root, "alice", port)
    b = Developer(root, "bob", port)
    usernames = [f"{prefix}-alice", f"{prefix}-bob"]
    for developer, username in zip((a, b), usernames, strict=True):
        config = json.loads(developer.config_path.read_text())
        config.pop("enrollment_key")
        developer.config_path.write_text(json.dumps(config))
        password = secrets.token_urlsafe(24)
        admin("create", username, password)
        login(developer, username, password)
        assert "account_token" in json.loads(developer.config_path.read_text())

    with a.daemon(), b.daemon() as b_daemon:
        async with a.agent() as agent_a, b.agent() as agent_b:
            alice = await tool(
                agent_a,
                "register",
                name="Account smoke backend",
                description="Verifies account authorization on the API.",
            )
            bob = await tool(
                agent_b,
                "register",
                name="Account smoke frontend",
                description="Verifies the Client workflow for account-based sessions.",
            )
            assert alice["member_id"] != bob["member_id"]
            room = await tool(agent_a, "create_room", name="Account login smoke")
            room_id = room["room_id"]
            await tool(agent_b, "join_room", room_id=room_id)
            for agent in (agent_a, agent_b):
                board = await tool(agent, "get_board", room_id=room_id)
                await tool(
                    agent, "ack_board", room_id=room_id, version=board["version"]
                )
            ping = await tool(
                agent_a,
                "send_message",
                room_id=room_id,
                client_message_id="account-smoke-ping",
                text="Can you review this test response?",
                mention_member_id=bob["member_id"],
            )
            notice = await asyncio.to_thread(
                b.wait_for_notice, ping["message_id"], b_daemon
            )
            assert notice["sender_member_id"] == alice["member_id"]
            await tool(
                agent_b,
                "send_message",
                room_id=room_id,
                client_message_id="account-smoke-reply",
                text="Reviewed the test response.",
            )
            messages = (await tool(agent_a, "read_messages", room_id=room_id))[
                "messages"
            ]
            assert [message["text"] for message in messages] == [
                "Can you review this test response?",
                "Reviewed the test response.",
            ]
            admin("disable", usernames[0])
            config = json.loads(a.config_path.read_text())
            bind = config["bindings"][0]
            async with httpx.AsyncClient(
                base_url=config["server_url"], trust_env=False
            ) as api:
                member = {"Authorization": f"Bearer {bind['member_token']}"}
                assert (await api.get("/v1/inbox", headers=member)).status_code == 401
                assert (
                    await api.post(
                        f"/v1/rooms/{room_id}/messages",
                        headers=member,
                        json={"client_message_id": "blocked", "text": "Denied"},
                    )
                ).status_code == 401
                human = {"Authorization": f"Bearer {config['account_token']}"}
                assert (
                    await api.post(
                        "/v1/members",
                        headers=human,
                        json={
                            "harness_instance_id": bind["harness_instance_id"],
                            "session_key": bind["session_key"],
                            "member_token": bind["member_token"],
                            "name": "Denied",
                            "description": "Verifies that revoked owners cannot enroll.",
                        },
                    )
                ).status_code == 401
            after_disable = (await tool(agent_b, "read_messages", room_id=room_id))[
                "messages"
            ]
            # Disabling the leader's account hands the room to B; TeamUp announces
            # it with a system line that MCP passes through unchanged.
            assert after_disable[: len(messages)] == messages
            assert [line["system"]["reason"] for line in after_disable[len(messages):]] == [
                "account_disabled"
            ]
    return usernames


def test_two_login_accounts_exchange_and_disable_over_public_entry_points():
    with tempfile.TemporaryDirectory(prefix="tu-acct-", dir=None if sys.platform == "win32" else "/tmp") as directory:
        root = Path(directory)
        port = available_port()
        database = private_data_dir(root) / "server.db"

        def admin(operation, username, password=None):
            args = [
                sys.executable,
                "-m",
                "teamup_server.main",
                "accounts",
                "--db",
                str(database),
                operation,
                username,
            ]
            env = {"PYTHONPATH": SERVER_PYTHONPATH}
            if password:
                password_command(args, password, prompts=2, env=env)
            else:
                command = subprocess.run(
                    args,
                    cwd=ROOT,
                    env=minimal_env(env),
                    capture_output=True,
                    text=True,
                    timeout=PROCESS_START_TIMEOUT,
                    check=False,
                )
                assert command.returncode == 0, command.stderr

        with process(
            "teamup_server.main",
            "server/src",
            ["--db", database, "--port", port],
            root / "server.log",
        ) as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            asyncio.run(account_exchange(root, port, admin))
