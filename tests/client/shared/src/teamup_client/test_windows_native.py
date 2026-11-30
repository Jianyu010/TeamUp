"""Native Windows Client IPC, locking, config, and Antigravity driver tests."""

import asyncio
import json
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from teamup_client._config import (
    locked_config,
    read_config,
    save_account_token,
)
from teamup_client._daemon import handle
from teamup_client._harness import default_antigravity_command, submit_antigravity
from teamup_client._local import LocalError, listen, lock_endpoint
from teamup_client.ipc import ClientError, attach, call
from teamup_server.main import create_app


def _secret():
    return secrets.token_urlsafe(32)


def _write_config(tmp_path: Path, socket_path: Path, *, enrollment_key=None, account_token=None):
    data = {
        "server_url": "http://127.0.0.1:8765",
        "socket_path": str(socket_path),
        "bindings": [
            {
                "binding_key": _secret(),
                "member_token": _secret(),
                "harness_instance_id": "win-antigravity",
                "session_key": "856326d7-7d0e-49b4-bf74-91dc565da917",
                "harness": "antigravity",
            }
        ],
    }
    if enrollment_key is not None:
        data["enrollment_key"] = enrollment_key
    if account_token is not None:
        data["account_token"] = account_token
    config_path = tmp_path / "client.json"
    config_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if sys.platform != "win32":
        config_path.chmod(0o600)
        tmp_path.chmod(0o700)
    return config_path, data


class _FakeCoordinator:
    def __init__(self):
        self.calls = []
        self.attached = []
        self.released = 0

    async def execute(self, key, method, params, session):
        self.calls.append((key, method, params, session))
        if method == "boom":
            raise ClientError("forbidden", "Denied")
        return {"echo": method, "params": params, "session": session}

    def attach(self, key, session, params):
        self.attached.append((key, session, params))

        def release():
            self.released += 1

        return release


def test_ipc_roundtrip_and_attach(tmp_path):
    socket_path = tmp_path / "client.sock"
    if sys.platform != "win32":
        tmp_path.chmod(0o700)
    coordinator = _FakeCoordinator()
    binding_key = _secret()
    session = {"id": "856326d7-7d0e-49b4-bf74-91dc565da917", "kind": "antigravity"}

    async def scenario():
        with lock_endpoint(socket_path, remove_stale_socket=True):
            async with listen(socket_path, lambda r, w: handle(r, w, coordinator)):
                result = await call(
                    socket_path, binding_key, "find_members", {"q": "jun"}, session=session
                )
                assert result == {
                    "echo": "find_members",
                    "params": {"q": "jun"},
                    "session": session,
                }
                with pytest.raises(ClientError) as exc:
                    await call(socket_path, binding_key, "boom", {})
                assert exc.value.code == "forbidden"

                async with attach(
                    socket_path, binding_key, session, "addr-1", "tok-1"
                ) as closed:
                    assert not closed.is_set()
                    assert len(coordinator.attached) == 1
            assert not socket_path.exists()

    asyncio.run(scenario())
    assert coordinator.released == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows loopback IPC token check")
def test_windows_ipc_rejects_bad_token_and_cleans_stale(tmp_path):
    socket_path = tmp_path / "client.sock"
    coordinator = _FakeCoordinator()

    async def scenario():
        # Write a stale descriptor pointing to an unused port and ensure lock_endpoint cleans it.
        socket_path.write_text(
            json.dumps({"version": 1, "port": 65432, "token": "x" * 43}) + "\n",
            encoding="utf-8",
        )
        with lock_endpoint(socket_path, remove_stale_socket=True):
            assert not socket_path.exists()
            # Second concurrent lock attempt must fail.
            with (
                pytest.raises(LocalError, match="already in use"),
                lock_endpoint(socket_path, remove_stale_socket=False),
            ):
                pass

            async with listen(socket_path, lambda r, w: handle(r, w, coordinator)):
                descriptor = json.loads(socket_path.read_text(encoding="utf-8"))
                assert descriptor["version"] == 1
                port = descriptor["port"]

                # Connect directly to loopback TCP with a wrong ipc_token -> must be closed without dispatch.
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    writer.write(b'{"ipc_token":"wrong-token"}\n')
                    await writer.drain()
                    data = await asyncio.wait_for(reader.read(), timeout=2)
                    assert data == b""
                finally:
                    writer.close()
                    await writer.wait_closed()
                assert coordinator.calls == []

    asyncio.run(scenario())


def test_config_read_and_save_account_token_on_windows(tmp_path):
    socket_path = tmp_path / "client.sock"
    enrollment = _secret()
    config_path, _ = _write_config(tmp_path, socket_path, enrollment_key=enrollment)

    cfg = read_config(config_path)
    assert cfg.server_url == "http://127.0.0.1:8765"
    assert cfg.bindings[0].harness == "antigravity"

    new_token = _secret()
    with locked_config(config_path, remove_stale_socket=True) as (config, data, contents):
        save_account_token(config_path, config, data, contents, new_token)

    reloaded = read_config(config_path)
    assert reloaded.account_token == new_token
    assert reloaded.enrollment_key is None


def test_default_antigravity_command_discovery(tmp_path):
    fake_ls = tmp_path / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe"
    fake_ls.parent.mkdir(parents=True)
    fake_ls.write_text("stub", encoding="utf-8")

    # 1. Explicit ANTIGRAVITY_AGENTAPI_EXE takes priority.
    assert default_antigravity_command(
        platform="win32",
        environ={"ANTIGRAVITY_AGENTAPI_EXE": str(fake_ls)},
    ) == (str(fake_ls), "agentapi")

    # 2. LOCALAPPDATA bundled language_server.exe on Windows.
    assert default_antigravity_command(
        platform="win32",
        environ={"LOCALAPPDATA": str(tmp_path)},
    ) == (str(fake_ls), "agentapi")


def test_submit_antigravity_executes_exact_argv(tmp_path):
    capture = tmp_path / "captured.json"
    script = (
        "import json, sys; "
        f"open({str(capture)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))"
    )
    conv_id = "856326d7-7d0e-49b4-bf74-91dc565da917"

    ok = asyncio.run(
        submit_antigravity((sys.executable, "-c", script), conv_id, None, "hello teamup")
    )
    assert ok is True
    assert json.loads(capture.read_text(encoding="utf-8")) == [
        "send-message",
        "--title=TeamUp mention",
        conv_id,
        "hello teamup",
    ]

    # Non-UUID conversation ID must fail without running subprocess.
    bad = asyncio.run(
        submit_antigravity((sys.executable, "-c", "import sys; sys.exit(0)"), "not-a-uuid", None, "hi")
    )
    assert bad is False

    # Non-zero exit code maps to False.
    fail = asyncio.run(
        submit_antigravity((sys.executable, "-c", "import sys; sys.exit(2)"), conv_id, None, "hi")
    )
    assert fail is False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_end_to_end_native_client_serve_and_antigravity_wake(tmp_path):
    """Boot real teamup-server + native teamup-client serve and verify @ wake."""
    enrollment_key = _secret()
    port = _free_port()
    db_path = tmp_path / "server.db"
    app = create_app(str(db_path), {"jun-eric": enrollment_key})
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "teamup-server did not start"
            time.sleep(0.05)

        conv_id = "856326d7-7d0e-49b4-bf74-91dc565da917"
        wake_capture = tmp_path / "wake_capture.json"
        wake_script = tmp_path / "fake_agentapi.py"
        wake_script.write_text(
            "import json, sys\n"
            f"open({str(wake_capture)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n",
            encoding="utf-8",
        )

        socket_path = tmp_path / "client.sock"
        sender_key, sender_token = _secret(), _secret()
        agy_key, agy_token = _secret(), _secret()
        config_data = {
            "server_url": f"http://127.0.0.1:{port}",
            "socket_path": str(socket_path),
            "enrollment_key": enrollment_key,
            "notify_command": [],
            "antigravity_command": [sys.executable, str(wake_script)],
            "bindings": [
                {
                    "binding_key": sender_key,
                    "member_token": sender_token,
                    "harness_instance_id": "win-sender",
                    "session_key": "sender-1",
                },
                {
                    "binding_key": agy_key,
                    "member_token": agy_token,
                    "harness_instance_id": "win-agy",
                    "session_key": conv_id,
                    "harness": "antigravity",
                },
            ],
        }
        config_path = tmp_path / "client.json"
        config_path.write_text(json.dumps(config_data, indent=2) + "\n", encoding="utf-8")
        if sys.platform != "win32":
            config_path.chmod(0o600)
            tmp_path.chmod(0o700)

        daemon = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "teamup_client.main",
                "serve",
                "--config",
                str(config_path),
                "--console",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait for --console URL on stdout (proves native Client + Console HTTP booted).
            assert daemon.stdout is not None
            console_url = daemon.stdout.readline().strip()
            assert console_url.startswith("http://127.0.0.1:") and "/#" in console_url

            async def collaborate():
                sender = await call(
                    socket_path,
                    sender_key,
                    "register",
                    {"name": "Lead", "description": "Coordinates tests"},
                )
                agy = await call(
                    socket_path,
                    agy_key,
                    "register",
                    {"name": "Agy", "description": "Antigravity worker"},
                    session={"id": conv_id, "kind": "antigravity"},
                )
                room = await call(
                    socket_path,
                    sender_key,
                    "create_room",
                    {"name": "win-e2e", "rules": "test", "protocol": "test"},
                )
                room_id = room["room_id"]
                await call(socket_path, sender_key, "get_board", {"room_id": room_id})
                await call(socket_path, sender_key, "ack_board", {"room_id": room_id, "version": 1})
                await call(
                    socket_path,
                    agy_key,
                    "join_room",
                    {"room_id": room_id},
                    session={"id": conv_id, "kind": "antigravity"},
                )
                await call(
                    socket_path,
                    agy_key,
                    "get_board",
                    {"room_id": room_id},
                    session={"id": conv_id, "kind": "antigravity"},
                )
                await call(
                    socket_path,
                    agy_key,
                    "ack_board",
                    {"room_id": room_id, "version": 1},
                    session={"id": conv_id, "kind": "antigravity"},
                )
                return sender["member_id"], agy["member_id"], room_id

            _, agy_member_id, room_id = asyncio.run(collaborate())

            # Grant wake permission to the Antigravity session via CLI owner command.
            wake_cmd = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "teamup_client.main",
                    "wake",
                    "--config",
                    str(config_path),
                    "win-agy",
                    conv_id,
                    "--room",
                    room_id,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert wake_cmd.returncode == 0, wake_cmd.stderr

            # Send an @ mention from sender to Antigravity member.
            asyncio.run(
                call(
                    socket_path,
                    sender_key,
                    "send_message",
                    {
                        "room_id": room_id,
                        "client_message_id": "msg-win-e2e-1",
                        "text": "Native Windows wake ping!",
                        "mention_member_id": agy_member_id,
                    },
                )
            )

            # Wait for the native Windows daemon to invoke fake_agentapi.py.
            wake_deadline = time.monotonic() + 10
            while not wake_capture.exists() and time.monotonic() < wake_deadline:
                time.sleep(0.1)
            assert wake_capture.exists(), "Antigravity wake driver was not invoked"
            argv = json.loads(wake_capture.read_text(encoding="utf-8"))
            assert argv[:3] == ["send-message", "--title=TeamUp mention", conv_id]
            assert "Native Windows wake ping!" in argv[3]
        finally:
            daemon.terminate()
            daemon.wait(timeout=10)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
