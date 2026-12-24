import asyncio
import getpass
import json
import os
import re
import stat
import sys
import tempfile
import time
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

ENROLLMENT = "A" * 43
ACCOUNT_TOKEN = "F" * 42 + "A"
ACCOUNT_PASSWORD = "  correctly spelled password  "
BINDINGS = [
    {
        "binding_key": "B" * 42 + "A",
        "member_token": "C" * 42 + "A",
        "harness_instance_id": "harness",
        "session_key": "session-a",
    },
    {
        "binding_key": "D" * 42 + "A",
        "member_token": "E" * 42 + "A",
        "harness_instance_id": "harness",
        "session_key": "session-b",
    },
]
MEMBERS = [
    "00000000-0000-4000-8000-000000000001",
    "00000000-0000-4000-8000-000000000002",
]
ROOM = "00000000-0000-4000-8000-000000000003"
DM = "00000000-0000-4000-8000-000000000004"
SEARCH = {
    "matches": [
        {
            "message_id": 3,
            "sender_member_id": MEMBERS[1],
            "created_at": "2026-11-24T00:00:00Z",
            "snippet": "the plan continues",
        }
    ],
    "expired_through_message_id": 2,
    "history_truncated": True,
}
CLI = (sys.executable, "-m", "teamup_client.main")

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._recorder import RECORDER as NOTICE_RECORDER
from tests._source import CLIENT_PYTHONPATH

RECORDER = NOTICE_RECORDER + "sys.exit(int(sys.argv[2] == 'fail mentioned you'))\n"


def recorder(path):
    return [sys.executable, "-c", RECORDER, str(path)]


def recorded(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


class TeamupGateway:
    def __init__(self):
        self.registered = {}
        self.calls = []
        self.events = {}
        self.ack_failures = Counter()
        self.expired_acks = set()
        self.batch_ack_reply = None
        self.streams = {}
        self.account_valid = True
        self.dm_enabled = True
        self.departure_filter_supported = True
        self.dm_history = []
        self.dm_expiry = None
        self.dm_open_error = None
        self.dm_post_drop = False
        self.close_after_member_read = False
        self.server = None
        self.heartbeat_reply = None
        self.room_name = None

    async def respond(self, reader, writer):
        try:
            request_line = await reader.readline()
            if not request_line:
                return
            method, target, _ = request_line.decode().split()
            headers = {}
            while line := (await reader.readline()).strip():
                name, value = line.decode().split(":", 1)
                headers[name.lower()] = value.strip()
            length = int(headers.get("content-length", 0))
            body = json.loads(await reader.readexactly(length)) if length else None
            authorization = headers.get("authorization")
            token = authorization.removeprefix("Bearer ") if authorization else None
            url = urlsplit(target)
            path = url.path
            query = parse_qs(url.query, keep_blank_values=True)
            self.calls.append((method, path, query, token, body))

            if path == "/v1/auth/login" and method == "POST":
                if body == {"username": "alice", "password": ACCOUNT_PASSWORD}:
                    await self.json_response(
                        writer,
                        {"access_token": ACCOUNT_TOKEN, "expires_at": 1780000000},
                    )
                else:
                    await self.json_response(
                        writer,
                        {
                            "error": {
                                "code": "unauthorized",
                                "message": body["password"],
                            }
                        },
                        401,
                    )
            elif (
                path == "/v1/members"
                and method == "POST"
                and (
                    token == ENROLLMENT
                    or (token == ACCOUNT_TOKEN and self.account_valid)
                )
            ):
                binding_index = [item["session_key"] for item in BINDINGS].index(
                    body["session_key"]
                )
                member = self.registered.setdefault(
                    body["member_token"],
                    {
                        "member_id": MEMBERS[binding_index],
                        "role_description": body["name"],
                        "name": body["name"],
                        "description": body["description"],
                        **(
                            {"owner_username": "alice"}
                            if token == ACCOUNT_TOKEN
                            else {}
                        ),
                    },
                )
                await self.json_response(writer, member)
            elif token not in self.registered:
                await self.json_response(
                    writer,
                    {"error": {"code": "unauthorized", "message": "Unknown member"}},
                    401,
                )
            elif path == "/v1/members/me":
                await self.json_response(writer, self.registered[token])
                if self.close_after_member_read:
                    self.close_after_member_read = False
                    self.server.close()
            elif path == "/v1/sync/capabilities":
                await self.json_response(
                    writer, {"error": {"code": "not_found", "message": "Not found"}}, 404
                )
            elif path == "/v1/members":
                await self.json_response(
                    writer, {"members": list(self.registered.values())}
                )
            elif path == "/v1/presence/heartbeat" and method == "POST":
                if self.heartbeat_reply is None:
                    await self.json_response(writer, {"detail": "Not Found"}, 404)
                else:
                    await self.heartbeat_reply(writer, token)
            elif path == "/v1/events":
                assert headers["accept"] == "text/event-stream"
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Connection: close\r\n\r\n: ready\n\n"
                )
                await writer.drain()
                self.streams[token] = writer
                await reader.read()
            elif path == "/v1/inbox":
                if (not self.departure_filter_supported
                        and "room_left" in query.get("kinds", [""])[0].split(",")):
                    await self.json_response(
                        writer, {"error": {"code": "invalid_request", "message": "Invalid kinds"}}, 422
                    )
                    return
                after = int(query.get("after", [0])[0])
                limit = int(query.get("limit", [50])[0])
                events = [
                    event
                    for event_id, event in sorted(self.events.get(token, {}).items())
                    if event_id > after
                ][:limit]
                await self.json_response(writer, {"events": events})
            elif path == "/v1/inbox/ack" and method == "POST":
                if self.batch_ack_reply is None:
                    await self.json_response(
                        writer, {"error": {"code": "not_found", "message": "Not found"}}, 404
                    )
                else:
                    await self.batch_ack_reply(writer, token, body["event_ids"])
            elif path.startswith("/v1/inbox/"):
                event_id = int(path.split("/")[-2])
                if event_id in self.expired_acks:
                    self.events[token].pop(event_id, None)
                    await self.json_response(
                        writer,
                        {"error": {"code": "not_found", "message": "Event expired"}},
                        404,
                    )
                elif self.ack_failures[event_id]:
                    self.ack_failures[event_id] -= 1
                    await self.json_response(writer, {}, 503)
                else:
                    self.events[token].pop(event_id, None)
                    await self.json_response(writer, {"event_id": event_id})
            elif not self.dm_enabled and path.startswith("/v1/dms"):
                await self.json_response(
                    writer,
                    {"error": {"code": "not_found", "message": "No DM routes"}},
                    404,
                )
            elif path == "/v1/dms" and method == "POST":
                await self._open_dm(writer, token, body)
            elif path == f"/v1/dms/{DM}/messages" and method == "POST":
                if self.dm_post_drop:
                    # Abruptly close after receiving the request: the send may
                    # have committed, so the Client must report outcome_unknown.
                    writer.close()
                    with suppress(OSError):
                        await writer.wait_closed()
                    return
                message = {
                    "message_id": len(self.dm_history) + 1,
                    "dm_id": DM,
                    "sender_member_id": self.registered[token]["member_id"],
                    "client_message_id": body["client_message_id"],
                    "text": body["text"],
                    "created_at": "2026-11-24T12:00:00+00:00",
                }
                self.dm_history.append(message)
                await self.json_response(writer, message)
            elif path == f"/v1/dms/{DM}/messages" and method == "GET":
                after = int(query.get("after", [0])[0])
                limit = int(query.get("limit", [50])[0])
                result = {
                    "messages": [
                        message
                        for message in self.dm_history
                        if message["message_id"] > after
                    ][:limit]
                }
                if self.dm_expiry:
                    result.update(self.dm_expiry)
                await self.json_response(writer, result)
            elif path == f"/v1/rooms/{ROOM}/messages" and method == "POST":
                await self.json_response(
                    writer,
                    {
                        "error": {
                            "code": "board_ack_required",
                            "message": "Confirm the board",
                        }
                    },
                    409,
                )
            elif path == f"/v1/rooms/{ROOM}/search":
                await self.json_response(writer, SEARCH)
            elif path == f"/v1/rooms/{ROOM}" and method == "GET":
                if self.room_name is None:
                    await self.json_response(
                        writer, {"error": {"code": "not_found", "message": "Not found"}}, 404
                    )
                else:
                    await self.json_response(writer, {"room_id": ROOM, "name": self.room_name})
            else:
                await self.json_response(writer, {"room_id": ROOM, "name": "team"})
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def _open_dm(self, writer, token, body):
        if self.dm_open_error is not None:
            await self.json_response(
                writer,
                {"error": {"code": self.dm_open_error, "message": "peer rejected"}},
                422 if self.dm_open_error == "invalid_peer" else 404,
            )
            return
        member_id = body["member_id"]
        known = {member["member_id"] for member in self.registered.values()}
        if member_id == self.registered[token]["member_id"] or member_id not in known:
            await self.json_response(
                writer,
                {"error": {"code": "invalid_peer", "message": "peer rejected"}},
                422,
            )
            return
        await self.json_response(writer, {"dm_id": DM, "peer_member_id": member_id})

    @staticmethod
    async def json_response(writer, payload, status=200):
        body = json.dumps(payload).encode()
        writer.write(
            f"HTTP/1.1 {status} Response\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()


@asynccontextmanager
async def gateway():
    upstream = TeamupGateway()
    server = await asyncio.start_server(upstream.respond, "127.0.0.1", 0)
    upstream.server = server
    async with server:
        yield upstream, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def cli(*args, env=None, stderr=asyncio.subprocess.PIPE):
    child_env = minimal_env({**(env or {}), "PYTHONPATH": CLIENT_PYTHONPATH})
    return await asyncio.create_subprocess_exec(
        *CLI,
        *args,
        env=child_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=stderr,
    )


def write_config(directory, server_url, **overrides):
    config = directory / "config.json"
    socket = directory / "teamup.sock"
    config.write_text(
        json.dumps(
            {
                "server_url": server_url,
                "socket_path": str(socket),
                "enrollment_key": ENROLLMENT,
                "bindings": BINDINGS,
                # Tests never raise real desktop notices or wake real Codex threads.
                "notify_command": [],
                "codex_command": [],
                **overrides,
            }
        ),
        encoding="utf-8",
    )
    config.chmod(0o600)
    return config, socket


async def until(condition):
    async with asyncio.timeout(8):
        while not condition():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def daemon(config, socket, *, stderr=asyncio.subprocess.PIPE):
    if sys.platform == "win32":
        socket.unlink(missing_ok=True)  # Terminated processes cannot remove their endpoint record.
    process = await cli("serve", "--config", str(config), stderr=stderr)
    try:
        async with asyncio.timeout(PROCESS_START_TIMEOUT):
            while not socket.exists() and process.returncode is None:
                await asyncio.sleep(0.01)
        if process.returncode is not None:
            raise AssertionError(
                await process.stderr.read() if process.stderr else process.returncode
            )
        yield process
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 5)


async def raw_request(socket, payload):
    from teamup_client._local import open_endpoint

    reader, writer = await open_endpoint(socket, limit=256 * 1024)
    try:
        writer.write(payload)
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


def test_init_binding_and_reject_untrusted_config():
    async def scenario():
        generated = []
        for _ in range(2):
            process = await cli("init-binding")
            stdout, stderr = await process.communicate()
            assert process.returncode == 0 and stderr == b""
            binding = json.loads(stdout)
            assert set(binding) == set(BINDINGS[0])
            for key in ("binding_key", "member_token"):
                assert re.fullmatch("[A-Za-z0-9_-]{43}", binding[key])
                generated.append(binding[key])
        assert len(set(generated)) == 4

        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            directory = Path(name)
            cases = [("http://192.0.2.1", 0o600)]
            if sys.platform != "win32":
                cases.append(("https://localhost", 0o644))
            for url, mode in cases:
                config, socket = write_config(directory, url)
                config.chmod(mode)
                process = await cli("serve", "--config", str(config))
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), PROCESS_START_TIMEOUT
                )
                assert process.returncode != 0 and stdout == b"" and stderr
                assert ENROLLMENT.encode() not in stderr
                assert not socket.exists()

    asyncio.run(scenario())


def test_windows_append_refuses_before_access(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from teamup_client import _config

    config = tmp_path / "config.json"
    monkeypatch.setattr(_config, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(_config.ConfigError, match="without --config"):
        _config.append_install(config, {})
    assert not list(tmp_path.iterdir())


def test_competing_install_appends_preserve_winner_and_retry(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from teamup_client import _config
    from teamup_client._local import LocalError

    config, _ = write_config(tmp_path, "http://127.0.0.1:8765")
    original = config.read_bytes()
    first = {"harness_instance_id": "first", "binding_key": "G" * 42 + "A"}
    second = {"harness_instance_id": "second", "binding_key": "H" * 42 + "A"}
    if sys.platform == "win32":
        with pytest.raises(_config.ConfigError, match="without --config"):
            _config.append_install(config, first)
        assert config.read_bytes() == original
        return

    writing = Event()
    release = Event()
    write = _config._write_contents

    def paused_write(path, contents, **kwargs):
        writing.set()
        assert release.wait(5)
        write(path, contents, **kwargs)

    monkeypatch.setattr(_config, "_write_contents", paused_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(_config.append_install, config, first)
        try:
            assert writing.wait(5)
            with pytest.raises(LocalError, match="already in use"):
                _config.append_install(config, second)
            assert config.read_bytes() == original
        finally:
            release.set()
        winner.result()
    assert json.loads(config.read_bytes())["installs"] == [first]
    _config.append_install(config, second)
    assert json.loads(config.read_bytes())["installs"] == [first, second]


def pin_migrated(config):
    """Opt out of the one-time DSH pin migration so the profile stays byte-stable."""
    profile = json.loads(config.read_bytes())
    profile["dsh_pin_migrated"] = True
    config.write_text(json.dumps(profile, indent=4))


def test_init_install_atomic_append():
    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (_upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                pin_migrated(config)
                if sys.platform == "win32":
                    saved = config.read_bytes()
                    add = await cli("init-install", "first", "--config", str(config))
                    out, err = await add.communicate()
                    assert add.returncode and not out and b"without --config" in err
                    assert config.read_bytes() == saved
                    return
                for instance in ("first", "second"):
                    add = await cli("init-install", instance, "--config", str(config))
                    out, err = await add.communicate()
                    assert add.returncode == 0 and not err
                    current = json.loads(out)
                    assert current["harness_instance_id"] == instance
                    assert json.loads(config.read_bytes())["installs"][-1] == current
                    if instance == "first":
                        first = current
                        original = json.dumps(first, indent=4).replace("\n", "\r\n")
                        profile = json.loads(config.read_bytes())
                        profile.pop("installs")
                        config.write_bytes(
                            (json.dumps(profile)[:-1] + ', "installs": [' + original +
                             '], "console_port": 0}').encode()
                        )
                saved = config.read_bytes()
                assert original.encode() in saved
                assert first["binding_key"].encode() not in out
                duplicate = await cli("init-install", "first", "--config", str(config))
                stdout, stderr = await duplicate.communicate()
                assert duplicate.returncode and not stdout and first["binding_key"].encode() not in stderr
                assert config.read_bytes() == saved
                padded = saved.ljust(128 * 1024)
                config.write_bytes(padded)
                oversized = await cli("init-install", "third", "--config", str(config))
                stdout, stderr = await oversized.communicate()
                assert oversized.returncode and not stdout and b"128 KiB" in stderr
                assert config.read_bytes() == padded
                config.write_bytes(saved)
                async with daemon(config, socket):
                    busy = await cli("init-install", "third", "--config", str(config))
                    stdout, stderr = await busy.communicate()
                    assert busy.returncode and not stdout
                    assert config.read_bytes() == saved
    asyncio.run(scenario())


def test_stale_launcher_diagnostics():
    from teamup_client.ipc import ClientError, call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (_upstream, server_url):
                install = {"harness_instance_id": "first", "binding_key": "G" * 42 + "A"}
                config, socket = write_config(Path(name), server_url, installs=[install])
                async with daemon(config, socket):
                    session = {"kind": "claude-code", "id": "session-one"}
                    with pytest.raises(ClientError) as error:
                        await call(socket, ENROLLMENT, "binding_status", {}, session=session)
                    assert error.value.code == "unauthorized"
                    message = error.value.message
                    assert "TEAMUP_BINDING_KEY" in message and "TEAMUP_SOCKET" in message
                    for secret in (ENROLLMENT, install["binding_key"], BINDINGS[0]["binding_key"],
                                   str(config), session["id"], "no_driver"):
                        assert secret not in message

    asyncio.run(scenario())


def test_init_install_generates_one_install_secret():
    async def scenario():
        keys = set()
        for _ in range(2):
            process = await cli("init-install", "claude-code-local")
            stdout, stderr = await process.communicate()
            assert process.returncode == 0, stderr.decode()
            install = json.loads(stdout)
            assert set(install) == {"harness_instance_id", "binding_key"}
            assert install["harness_instance_id"] == "claude-code-local"
            assert re.fullmatch("[A-Za-z0-9_-]{43}", install["binding_key"])
            keys.add(install["binding_key"])
        assert len(keys) == 2

        for invalid in (" ", "x" * 129):
            process = await cli("init-install", invalid)
            stdout, stderr = await process.communicate()
            assert process.returncode != 0 and stdout == b"" and stderr

    asyncio.run(scenario())


@pytest.mark.parametrize("sid", ["S-1-5-18", "S-1-5-32-544", "S-1-5-21-123"])
def test_private_acl_setup_never_removes_current_principal(tmp_path, monkeypatch, sid):
    from tests.client.shared.src.teamup_client import conftest as acl_helpers

    calls = []
    monkeypatch.setattr(acl_helpers.subprocess, "check_output", lambda *args, **kwargs: f'"user","{sid}"\n')
    monkeypatch.setattr(acl_helpers.subprocess, "run", lambda command, **kwargs: calls.append(command))
    acl_helpers._acl(tmp_path, "create")
    assert f"*{sid}:(OI)(CI)F" in calls[0]
    assert f"*{sid}" not in calls[1][3:]
    assert set(calls[1][3:]) == {
        f"*{entry}" for entry in ("S-1-5-18", "S-1-5-32-544", "S-1-3-4") if entry != sid
    }


@pytest.mark.parametrize("username", ["alice\nnext", "alice\x1b", "用户"])
def test_login_omits_unsafe_prompt_name(monkeypatch, tmp_path, username):
    from teamup_client import _login

    path = tmp_path / "client.json"
    profile = object()
    prompt = Mock(return_value=ACCOUNT_PASSWORD)
    authenticate = AsyncMock()
    monkeypatch.setattr(_login, "locked_config", lambda path: nullcontext(profile))
    monkeypatch.setattr(_login, "_terminal_login", authenticate)
    monkeypatch.setattr(getpass, "getpass", prompt)
    _login.login(path, username)
    prompt.assert_called_once_with("TeamUp password: ")
    authenticate.assert_awaited_once_with(path, profile, username, ACCOUNT_PASSWORD)


@pytest.mark.parametrize("legacy", [False, True])
def test_login_atomically_saves_a_private_account_token(
    legacy, monkeypatch, capsys, private_test_dir, assert_inherited_private_acl
):
    from teamup_client.main import main

    prompts = []

    def prompt(text):
        prompts.append(text)
        return ACCOUNT_PASSWORD

    monkeypatch.setattr(getpass, "getpass", prompt)

    async def scenario():
        with nullcontext(str(private_test_dir)) as name:
            async with gateway() as (upstream, server_url):
                config, _ = write_config(Path(name), server_url)
                original = json.loads(config.read_bytes())
                if not legacy:
                    del original["enrollment_key"]
                    config.write_text(json.dumps(original), encoding="utf-8")
                if sys.platform == "win32":
                    old_identity = config.stat().st_ino
                    replacements = []
                    replace = Path.replace

                    def record_replace(source, target):
                        if Path(target) == config:
                            assert source.parent == config.parent
                            assert json.loads(config.read_bytes()) == original
                            expected = {key: value for key, value in original.items() if key != "enrollment_key"}
                            assert json.loads(source.read_bytes()) == {**expected, "account_token": ACCOUNT_TOKEN}
                            replacements.append(source)
                        return replace(source, target)

                    monkeypatch.setattr(Path, "replace", record_replace)
                    result = await asyncio.to_thread(
                        main, ["login", "--config", str(config), "--username", "alice"]
                    )
                    assert result == 0
                    assert len(replacements) == 1
                    new_identity = config.stat().st_ino
                    if old_identity and new_identity:
                        assert new_identity != old_identity
                    assert_inherited_private_acl(config)
                else:
                    config.chmod(0o400)
                    with config.open("rb") as previous:
                        result = await asyncio.to_thread(
                            main, ["login", "--config", str(config), "--username", "alice"]
                        )
                        assert result == 0
                        assert json.load(previous) == original
                        assert config.stat().st_ino != os.fstat(previous.fileno()).st_ino

                original.pop("enrollment_key", None)
                assert json.loads(config.read_bytes()) == {
                    **original,
                    "account_token": ACCOUNT_TOKEN,
                }
                if sys.platform != "win32":
                    assert stat.S_IMODE(config.stat().st_mode) == 0o600
                assert upstream.calls == [
                    (
                        "POST",
                        "/v1/auth/login",
                        {},
                        None,
                        {"username": "alice", "password": ACCOUNT_PASSWORD},
                    )
                ]

    asyncio.run(scenario())
    assert prompts == ["TeamUp password for alice: "]
    output = capsys.readouterr()
    assert output.out and not output.err
    assert ACCOUNT_PASSWORD not in output.out and ACCOUNT_TOKEN not in output.out


def test_failed_login_preserves_the_configuration(monkeypatch, capsys):
    from teamup_client.main import main

    password = "incorrect password"
    monkeypatch.setattr(getpass, "getpass", lambda prompt: password)

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, _ = write_config(Path(name), server_url)
                original = config.read_bytes()
                result = await asyncio.to_thread(
                    main, ["login", "--config", str(config), "--username", "alice"]
                )
                assert result == 1
                assert config.read_bytes() == original
                assert len(upstream.calls) == 1

    asyncio.run(scenario())
    output = capsys.readouterr()
    assert not output.out
    assert json.loads(output.err)["error"]["code"] == "unauthorized"
    assert password not in output.err


@pytest.mark.parametrize("phase", ["prompt", "response"])
def test_login_preserves_edits_made_during_authentication(phase, monkeypatch, capsys):
    from teamup_client.main import main

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, _ = write_config(Path(name), server_url)
                updated = {
                    **json.loads(config.read_bytes()),
                    "server_url": "https://localhost:9443",
                    "ca_file": "replacement-ca.pem",
                    "bindings": [],
                }
                edited_config = json.dumps(updated, indent=4)

                def prompt(_prompt):
                    if phase == "prompt":
                        config.write_text(edited_config, encoding="utf-8")
                    return ACCOUNT_PASSWORD

                async def respond(writer, payload, status=200):
                    config.write_text(edited_config, encoding="utf-8")
                    await TeamupGateway.json_response(writer, payload, status)

                monkeypatch.setattr(getpass, "getpass", prompt)
                if phase == "response":
                    monkeypatch.setattr(upstream, "json_response", respond)

                result = await asyncio.to_thread(
                    main, ["login", "--config", str(config), "--username", "alice"]
                )
                assert config.read_text(encoding="utf-8") == edited_config
                assert result == 1
                assert len(upstream.calls) == (0 if phase == "prompt" else 1)

    asyncio.run(scenario())
    output = capsys.readouterr()
    assert not output.out
    assert "configuration changed" in output.err
    assert ACCOUNT_PASSWORD not in output.err and ACCOUNT_TOKEN not in output.err


def test_login_requires_the_client_to_stop(monkeypatch, capsys):
    from teamup_client.main import main

    def unexpected_prompt(prompt):
        pytest.fail("Login prompted for a password while the Client was running")

    monkeypatch.setattr(getpass, "getpass", unexpected_prompt)

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (_, server_url):
                config, socket = write_config(Path(name), server_url)
                pin_migrated(config)
                original = config.read_bytes()
                async with daemon(config, socket):
                    result = await asyncio.to_thread(
                        main, ["login", "--config", str(config), "--username", "alice"]
                    )
                    assert result == 1
                    assert config.read_bytes() == original
                    assert socket.exists()

    asyncio.run(scenario())
    assert "already in use" in capsys.readouterr().err


def test_account_registration_reuses_the_member_after_login_expires():
    from teamup_client.ipc import ClientError, call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                settings = json.loads(config.read_bytes())
                del settings["enrollment_key"]
                settings["account_token"] = ACCOUNT_TOKEN
                config.write_text(json.dumps(settings), encoding="utf-8")
                key_a, key_b = (binding["binding_key"] for binding in BINDINGS)
                params = {
                    "name": "developer",
                    "description": "Implements the API integration.",
                }

                async with daemon(config, socket):
                    member = await call(socket, key_a, "register", params)
                    assert member == {
                        "member_id": MEMBERS[0],
                        "role_description": "developer",
                        "owner_username": "alice",
                        **params,
                    }
                assert [
                    entry[3]
                    for entry in upstream.calls
                    if entry[:2] == ("POST", "/v1/members")
                ] == [ACCOUNT_TOKEN]

                upstream.account_valid = False
                upstream.calls.clear()
                async with daemon(config, socket):
                    assert (
                        await call(
                            socket, key_a, "register", {"role_description": "developer"}
                        )
                        == member
                    )
                    assert await call(socket, key_a, "find_members", {}) == {
                        "members": [member]
                    }
                    assert all(entry[3] != ACCOUNT_TOKEN for entry in upstream.calls)
                    with pytest.raises(ClientError) as error:
                        await call(socket, key_b, "register", params)
                    assert error.value.code == "unauthorized"

    asyncio.run(scenario())


def test_ipc_enforces_binding_and_maps_contract_operations():
    from teamup_client.ipc import ClientError, call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                async with daemon(config, socket):
                    if sys.platform != "win32":
                        assert stat.S_IMODE(socket.stat().st_mode) == 0o600
                    token_a, token_b = (binding["member_token"] for binding in BINDINGS)
                    key_a, key_b = (binding["binding_key"] for binding in BINDINGS)
                    with pytest.raises(ClientError) as error:
                        await call(socket, key_a, "find_members", {})
                    assert error.value.code == "not_registered"
                    for method, params, key, code in [
                        ("find_members", {}, ENROLLMENT, "unauthorized"),
                        (
                            "find_members",
                            {"member_token": token_b},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "read_messages",
                            {"room_id": ROOM, "after": True},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "create_room",
                            {"name": "team", "history_policy": "kept"},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "read_messages",
                            {"room_id": ROOM, "before": 0},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "search_room",
                            {"room_id": ROOM},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "search_room",
                            {"room_id": ROOM, "q": "   "},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "search_room",
                            {"room_id": ROOM, "q": "x" * 201},
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "register",
                            {
                                "name": "Four Word Member Name",
                                "description": "Implements the API integration.",
                            },
                            key_a,
                            "invalid_request",
                        ),
                        (
                            "register",
                            {"name": "Missing Description"},
                            key_a,
                            "invalid_request",
                        ),
                        ("nonsense", {}, key_a, "invalid_request"),
                    ]:
                        with pytest.raises(ClientError) as error:
                            await call(socket, key, method, params)
                        assert error.value.code == code
                        assert token_b not in error.value.message

                    for invalid in (
                        {"mention_member_ids": []},
                        {"mention_member_ids": [MEMBERS[0], MEMBERS[0].upper()]},
                        {
                            "mention_member_id": MEMBERS[0],
                            "mention_member_ids": [MEMBERS[1]],
                        },
                    ):
                        with pytest.raises(ClientError) as error:
                            await call(
                                socket,
                                key_a,
                                "send_message",
                                {
                                    "room_id": ROOM,
                                    "client_message_id": "invalid",
                                    "text": "hello",
                                    **invalid,
                                },
                            )
                        assert error.value.code == "invalid_request"

                    response = await raw_request(socket, b'{"version":true}\n')
                    assert response["error"]["code"] == "invalid_request"
                    response = await raw_request(socket, b"x" * (128 * 1024) + b"\n")
                    assert response["error"]["code"] == "invalid_request"

                    profile = {
                        "name": "API Dev Lead",
                        "description": "Implements the API integration.",
                    }
                    for key, member_id in zip((key_a, key_b), MEMBERS, strict=True):
                        assert await call(socket, key, "register", profile) == {
                            "member_id": member_id,
                            "role_description": "API Dev Lead",
                            **profile,
                        }
                    assert await call(socket, key_a, "find_members", {"q": "dev"}) == {
                        "members": list(upstream.registered.values())
                    }
                    assert (
                        "GET",
                        "/v1/members",
                        {"q": ["dev"]},
                        token_a,
                        None,
                    ) in upstream.calls

                    cases = [
                        ("list_rooms", {}, "GET", "/v1/rooms", {}, None),
                        (
                            "create_room",
                            {"name": "team"},
                            "POST",
                            "/v1/rooms",
                            {},
                            {"name": "team"},
                        ),
                        (
                            "create_room",
                            {"name": "team", "history_policy": "retained"},
                            "POST",
                            "/v1/rooms",
                            {},
                            {"name": "team", "history_policy": "retained"},
                        ),
                        (
                            "join_room",
                            {"room_id": ROOM},
                            "POST",
                            f"/v1/rooms/{ROOM}/join",
                            {},
                            None,
                        ),
                        (
                            "get_board",
                            {"room_id": ROOM},
                            "GET",
                            f"/v1/rooms/{ROOM}/board",
                            {},
                            None,
                        ),
                        (
                            "ack_board",
                            {"room_id": ROOM, "version": 1},
                            "POST",
                            f"/v1/rooms/{ROOM}/board/ack",
                            {},
                            {"version": 1},
                        ),
                        (
                            "read_messages",
                            {"room_id": ROOM, "after": 0, "limit": 2},
                            "GET",
                            f"/v1/rooms/{ROOM}/messages",
                            {"after": ["0"], "limit": ["2"]},
                            None,
                        ),
                        (
                            "read_messages",
                            {"room_id": ROOM, "after": 2, "before": 9, "limit": 2},
                            "GET",
                            f"/v1/rooms/{ROOM}/messages",
                            {"after": ["2"], "before": ["9"], "limit": ["2"]},
                            None,
                        ),
                        (
                            "search_room",
                            {"room_id": ROOM, "q": "plan", "after": 0, "limit": 2},
                            "GET",
                            f"/v1/rooms/{ROOM}/search",
                            {"q": ["plan"], "after": ["0"], "limit": ["2"]},
                            None,
                        ),
                    ]
                    for method, params, verb, route, query, body in cases:
                        await call(socket, key_b, method, params)
                        assert (verb, route, query, token_b, body) in upstream.calls
                    assert (
                        await call(
                            socket, key_b, "search_room", {"room_id": ROOM, "q": "plan"}
                        )
                        == SEARCH
                    )
                    with pytest.raises(ClientError) as error:
                        await call(
                            socket,
                            key_a,
                            "send_message",
                            {
                                "room_id": ROOM,
                                "text": "hello",
                                "client_message_id": "id",
                                "mention_member_id": MEMBERS[1],
                            },
                        )
                    assert error.value.code == "board_ack_required"
                    assert (
                        "POST",
                        f"/v1/rooms/{ROOM}/messages",
                        {},
                        token_a,
                        {
                            "text": "hello",
                            "client_message_id": "id",
                            "mention_member_id": MEMBERS[1],
                        },
                    ) in upstream.calls
                if sys.platform == "win32":
                    with pytest.raises(ClientError) as error:
                        await call(socket, key_a, "find_members", {})
                    assert error.value.code == "unavailable"
                else:
                    assert not socket.exists()

    asyncio.run(scenario())


def test_sse_backfill_persists_and_deduplicates_mentions_across_restarts():
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token_a, token_b = (binding["member_token"] for binding in BINDINGS)
                key_a, key_b = (binding["binding_key"] for binding in BINDINGS)
                upstream.registered = {
                    token: {"member_id": member, "role_description": "dev"}
                    for token, member in zip((token_a, token_b), MEMBERS, strict=True)
                }
                mention = {
                    "event_id": 8,
                    "kind": "mention",
                    "message": {
                        "message_id": 7,
                        "room_id": ROOM,
                        "sender_member_id": MEMBERS[1],
                        "client_message_id": "offline",
                        "text": "private message",
                        "mention_member_id": MEMBERS[0],
                    },
                }
                plain = {
                    "event_id": 9,
                    "kind": "message",
                    "message": {
                        **mention["message"],
                        "message_id": 8,
                        "mention_member_id": None,
                    },
                }
                notice = {
                    "event_id": 8,
                    "room_id": ROOM,
                    "message_id": 7,
                    "sender_member_id": MEMBERS[1],
                }
                # The first acknowledgment fails after the daemon persists the notice.
                upstream.events[token_a] = {8: mention, 9: plain}
                upstream.ack_failures[8] = 50
                async with daemon(config, socket) as first:
                    printed = await asyncio.wait_for(first.stderr.readline(), 5)
                    assert json.loads(printed) == notice
                    assert await call(socket, key_a, "notifications", {}) == {
                        "notifications": [notice]
                    }
                    assert await call(socket, key_b, "notifications", {}) == {
                        "notifications": []
                    }
                    assert upstream.events[token_a][8] == mention
                    first.kill()
                    await first.wait()
                assert socket.exists()

                upstream.ack_failures[8] = 0
                async with daemon(config, socket) as second:
                    await until(lambda: not upstream.events[token_a])
                    live = {
                        **mention,
                        "event_id": 10,
                        "message": {**mention["message"], "message_id": 9},
                    }
                    live_notice = {**notice, "event_id": 10, "message_id": 9}
                    upstream.events[token_a][10] = live
                    stream = upstream.streams[token_a]
                    stream.write(b"event: inbox_changed\ndata: {}\n\n")
                    await stream.drain()
                    printed = await asyncio.wait_for(second.stderr.readline(), 5)
                    assert json.loads(printed) == live_notice
                    await until(lambda: not upstream.events[token_a])
                    env = {"TEAMUP_SOCKET": str(socket), "TEAMUP_BINDING_KEY": key_a}
                    process = await cli(
                        "notifications", "--after", "8", "--limit", "1", env=env
                    )
                    stdout, stderr = await process.communicate()
                    assert process.returncode == 0 and stderr == b""
                    assert json.loads(stdout) == {"notifications": [live_notice]}

                    # Reopen SSE and backfill even though no hint was sent.
                    await until(lambda: not upstream.events[token_a])
                    stream.close()
                    upstream.events[token_a][11] = {**live, "event_id": 11}
                    printed = await asyncio.wait_for(second.stderr.readline(), 5)
                    assert json.loads(printed) == {**live_notice, "event_id": 11}
                    await until(lambda: not upstream.events[token_a])
                assert await second.stderr.read() == b""

    asyncio.run(scenario())


def test_blocked_notice_output_does_not_block_ack_or_local_queries():
    from teamup_client.ipc import call

    async def scenario(write_fd, read_fd):
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                member_key = BINDINGS[0]["binding_key"]
                member_token = BINDINGS[0]["member_token"]
                upstream.registered[member_token] = {
                    "member_id": MEMBERS[0],
                    "role_description": "dev",
                }
                notice = {
                    "event_id": 10,
                    "room_id": ROOM,
                    "message_id": 11,
                    "sender_member_id": MEMBERS[1],
                }
                upstream.events[member_token] = {
                    10: {"event_id": 10, "kind": "mention", "message": notice}
                }
                async with daemon(config, socket, stderr=write_fd):
                    try:
                        async with asyncio.timeout(3):
                            await until(lambda: not upstream.events[member_token])
                            assert await call(
                                socket, member_key, "notifications", {}
                            ) == {"notifications": [notice]}
                    finally:
                        os.set_blocking(read_fd, False)
                        with suppress(BlockingIOError):
                            while os.read(read_fd, 8192):
                                pass

    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(write_fd, False)
        for chunk in (b"x" * 512, b"x"):
            with suppress(BlockingIOError):
                while os.write(write_fd, chunk):
                    pass
        os.set_blocking(write_fd, True)
        asyncio.run(scenario(write_fd, read_fd))
    finally:
        os.close(write_fd)
        os.close(read_fd)


def mention_event(event_id, message_id, text="Please review the schema"):
    return {
        "event_id": event_id,
        "kind": "mention",
        "message": {
            "message_id": message_id,
            "room_id": ROOM,
            "sender_member_id": MEMBERS[1],
            "client_message_id": f"m{message_id}",
            "text": text,
            "mention_member_id": MEMBERS[0],
        },
    }


def test_macos_default_dm_notifier_is_separate_from_room_alerts():
    from teamup_client._desktop import default_command, default_dm_command

    assert default_command("darwin") == ()
    assert default_dm_command("darwin")[0] == "/usr/bin/osascript"


@pytest.mark.macos
def test_macos_does_not_select_osascript_by_default(monkeypatch, tmp_path):
    from teamup_client._desktop import default_command

    (tmp_path / "osascript").touch(mode=0o700)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert default_command("darwin") == ()


def test_mention_raises_one_desktop_notice_and_tracks_delivery():
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            directory = Path(name)
            shown = directory / "shown.jsonl"
            async with gateway() as (upstream, server_url):
                config, socket = write_config(
                    directory, server_url, notify_command=recorder(shown)
                )
                token = BINDINGS[0]["member_token"]
                key = BINDINGS[0]["binding_key"]
                upstream.registered = {
                    token: {"member_id": MEMBERS[0], "role_description": "Backend"},
                    BINDINGS[1]["member_token"]: {
                        "member_id": MEMBERS[1],
                        "role_description": "Codex reviewer",
                    },
                }
                async with daemon(config, socket):
                    # Joining caches the room name used to label the notice.
                    await call(socket, key, "join_room", {"room_id": ROOM})
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 0
                    }
                    upstream.events[token] = {
                        5: mention_event(
                            5, 4, "Please\n review\x1b[31m the schema " * 9
                        )
                    }
                    # The first ack fails, so the Server redelivers the mention.
                    upstream.ack_failures[5] = 1
                    sent = time.time()
                    upstream.streams[token].write(b"event: inbox_changed\ndata: {}\n\n")
                    await upstream.streams[token].drain()
                    await until(lambda: recorded(shown))
                    await until(lambda: not upstream.events[token])
                    [(when, title, subtitle, body)] = recorded(shown)
                    assert when - sent < 5
                    assert (title, subtitle) == ("Codex reviewer mentioned you", "team")
                    assert body.startswith("Please review[31m the schema Please")
                    assert len(body) == 140 and body.endswith("…")
                    assert "\n" not in body and "\x1b" not in body
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 1
                    }
                    # Another binding on the same Client sees nothing.
                    other = BINDINGS[1]["binding_key"]
                    assert await call(socket, other, "mention_status", {}) == {
                        "unread_mentions": 0
                    }
                    notices = await call(socket, key, "notifications", {})
                    assert [item["event_id"] for item in notices["notifications"]] == [
                        5
                    ]
                    assert "text" not in notices["notifications"][0]
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 0
                    }

                # Redelivery after a restart neither repeats the notice nor reopens it.
                upstream.events[token] = {5: mention_event(5, 4)}
                async with daemon(config, socket):
                    await until(lambda: not upstream.events[token])
                    await asyncio.sleep(0.5)
                    assert len(recorded(shown)) == 1
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 0
                    }

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "room_name", [None, "Release coordination · 发布"], ids=["unavailable", "named"]
)
def test_offline_mentions_notify_once_in_order_and_failures_stay_unread(room_name):
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            directory = Path(name)
            shown = directory / "shown.jsonl"
            async with gateway() as (upstream, server_url):
                config, socket = write_config(
                    directory, server_url, notify_command=recorder(shown)
                )
                upstream.room_name = room_name
                token = BINDINGS[0]["member_token"]
                key = BINDINGS[0]["binding_key"]
                upstream.registered = {
                    token: {"member_id": MEMBERS[0], "role_description": "Backend"},
                    # The sender's role names the failing notice for the recorder.
                    BINDINGS[1]["member_token"]: {
                        "member_id": MEMBERS[1],
                        "role_description": "fail",
                    },
                }
                # Mentions that arrived while this Client was offline.
                upstream.events[token] = {
                    3: mention_event(3, 2, "first"),
                    4: mention_event(4, 3, "second"),
                }
                async with daemon(config, socket):
                    await until(lambda: len(recorded(shown)) == 2)
                    await until(lambda: not upstream.events[token])
                    titles = [entry[1:] for entry in recorded(shown)]
                    room = room_name or f"Room {ROOM[:8]}"
                    assert titles == [
                        ["fail mentioned you", room, "first"],
                        ["fail mentioned you", room, "second"],
                    ]
                    # A failed desktop notice is still pending for the agent.
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 2
                    }
                    page = await call(socket, key, "notifications", {"limit": 1})
                    assert [item["event_id"] for item in page["notifications"]] == [3]
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 1
                    }
                async with daemon(config, socket):
                    await asyncio.sleep(0.5)
                    assert len(recorded(shown)) == 2

    asyncio.run(scenario())


def test_notice_store_upgrades_and_never_repeats_an_unsettled_attempt():
    import sqlite3

    from teamup_client._notices import NoticeStore

    db = sqlite3.connect(":memory:")
    db.execute("""
        CREATE TABLE notices (
            binding_scope TEXT NOT NULL,
            event_id INTEGER NOT NULL,
            room_id TEXT NOT NULL,
            message_id INTEGER NOT NULL,
            sender_member_id TEXT NOT NULL,
            PRIMARY KEY (binding_scope, event_id)
        ) WITHOUT ROWID
    """)
    db.execute("INSERT INTO notices VALUES ('s', 1, ?, 1, ?)", (ROOM, MEMBERS[1]))
    db.commit()
    store = NoticeStore(db)
    notice = {"room_id": ROOM, "message_id": 2, "sender_member_id": MEMBERS[1]}
    # Pre-upgrade notices count as unread but are not shown again.
    assert store.state("s", 1) == {
        "state": "shown",
        "attempts": 0,
        "harness_state": "skipped",
    }
    assert store.next_pending("s") is None
    assert store.record("s", {**notice, "event_id": 2}, "hi")
    assert not store.record("s", {**notice, "event_id": 2}, "hi")
    assert store.next_pending("s")["event_id"] == 2
    store.begin_attempt("s", 2)
    # The Client stopped before the notifier reported back.
    store.abandon_unsettled("s")
    assert store.state("s", 2) == {
        "state": "failed",
        "attempts": 1,
        "harness_state": None,
    }
    assert store.next_pending("s") is None
    assert store.unread("s") == 2
    store.mark_delivered("s", [1, 2])
    store.settle("s", 2, shown=True)
    assert store.state("s", 2)["state"] == "delivered"
    assert store.unread("s") == 0


def test_owner_methods_and_attach_reject_agent_credentials():
    from teamup_client._config import owner_key, read_config
    from teamup_client.ipc import ClientError, call

    install = {"binding_key": "G" * 42 + "A", "harness_instance_id": "claude-code@mac"}
    session = {"id": "session-1", "kind": "claude-code"}

    async def expect(code, *args, **kwargs):
        with pytest.raises(ClientError) as failure:
            await call(*args, **kwargs)
        assert failure.value.code == code

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            directory = Path(name)
            async with gateway() as (_upstream, server_url):
                config, socket = write_config(
                    directory, server_url, bindings=[], installs=[install]
                )
                owner = owner_key(read_config(config))
                key = install["binding_key"]
                async with daemon(config, socket):
                    # An install key names a harness, not a session.
                    await expect("invalid_request", socket, key, "find_members", {})
                    # Agents cannot reach owner operations with their own secret.
                    await expect(
                        "invalid_request", socket, key, "sessions", {}, session
                    )
                    await expect("unauthorized", socket, "H" * 42 + "A", "sessions", {})
                    report = await call(socket, owner, "sessions", {})
                    assert report["sessions"] == []
                    assert "TEAMUP_BINDING_KEY" in report["launcher_warning"]
                    # The first call parks the session for the owner.
                    await expect(
                        "session_pending", socket, key, "find_members", {}, session
                    )
                    report = (await call(socket, owner, "sessions", {}))["sessions"]
                    assert [
                        (item["session_key"], item["state"]) for item in report
                    ] == [("session-1", "pending")]
                    await expect(
                        "not_found",
                        socket,
                        owner,
                        "set_wake",
                        {
                            "harness_instance_id": "claude-code@mac",
                            "session_key": "session-1",
                            "rooms": [ROOM],
                            "senders": [],
                        },
                    )
                    await call(
                        socket,
                        owner,
                        "decide_session",
                        {
                            "harness_instance_id": "claude-code@mac",
                            "session_key": "session-1",
                            "state": "rejected",
                        },
                    )
                    await expect(
                        "unauthorized", socket, key, "find_members", {}, session
                    )

                    # attach needs a Claude Code session and a socket this user owns.
                    for bad_session, address in (
                        ({"id": "session-1", "kind": "codex"}, str(socket)),
                        (session, str(config)),
                        (session, "relative.sock"),
                    ):
                        await expect(
                            "invalid_request",
                            socket,
                            key,
                            "attach",
                            {"address": address, "token": "t"},
                            bad_session,
                        )

    asyncio.run(scenario())


def test_upstream_reuses_partitioned_request_connections_with_many_event_streams(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from httpcore._async import http11
    from teamup_client._config import read_config
    from teamup_client._upstream import connect

    # The Client stops reusing a connection after 2 s idle. Hold HTTPX's clock still, so
    # that a slow machine cannot expire a connection between rounds and add a port.
    clock_reads = []
    monkeypatch.setattr(
        http11, "time", SimpleNamespace(monotonic=lambda: clock_reads.append(1) or 0.0)
    )
    request_ports = {}
    tokens = [f"test-member-{index}" for index in range(32)]

    async def respond(reader, writer):
        try:
            while request := await reader.readline():
                authorization = b""
                while line := (await reader.readline()).strip():
                    name, _, value = line.partition(b":")
                    if name.lower() == b"authorization":
                        authorization = value.strip()
                if request.split()[1] == b"/v1/events":
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
                        b": ready\n\n"
                    )
                    await writer.drain()
                    await reader.read()
                    return
                request_ports.setdefault(authorization, set()).add(
                    writer.get_extra_info("peername")[1]
                )
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 2\r\n\r\n{}"
                )
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def scenario():
        listener = await asyncio.start_server(respond, "127.0.0.1", 0)
        async with listener, AsyncExitStack() as streams:
            port = listener.sockets[0].getsockname()[1]
            config_path, _ = write_config(tmp_path, f"http://127.0.0.1:{port}")
            upstream = await streams.enter_async_context(connect(read_config(config_path)))
            for index in range(50):
                await streams.enter_async_context(upstream.events(tokens[index % len(tokens)]))
            for path in ("/members/me", "/inbox", "/room-notices"):
                assert await upstream.request("GET", "/version") == {}
                for token in tokens:
                    assert await upstream.request("GET", path, token) == {}

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))
    assert clock_reads, "HTTPX did not read the patched clock"
    expected = {f"Bearer {token}".encode() for token in tokens}
    assert set(request_ports) == expected | {b""}
    assert all(len(ports) == 1 for ports in request_ports.values())
    connections = {port for ports in request_ports.values() for port in ports}
    assert 1 < len(connections) < len(request_ports)


def test_presence_heartbeats_are_isolated_and_require_approved_registered_bindings(
    tmp_path, monkeypatch
):
    from teamup_client import _coordinator
    from teamup_client._config import owner_key, read_config
    from teamup_client._desktop import DesktopNotifier
    from teamup_client._notice_output import NoticeOutput
    from teamup_client._notices import open_store
    from teamup_client._upstream import connect
    from teamup_client.ipc import ClientError
    from teamup_client.main import build_coordinator

    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05, raising=False)
    binding_b = BINDINGS[1]
    token_b = binding_b["member_token"]
    install = {"binding_key": "G" * 42 + "A", "harness_instance_id": "codex@presence"}
    session_ref = {"id": BINDINGS[0]["session_key"], "kind": "codex"}

    async def scenario():
        counts = Counter()
        received_a = asyncio.Event()
        release_a = asyncio.Event()

        async with gateway() as (upstream, server_url):
            config_path, socket = write_config(
                tmp_path, server_url, bindings=[binding_b], installs=[install]
            )
            config = read_config(config_path)
            owner = owner_key(config)
            upstream.registered[token_b] = {
                "member_id": MEMBERS[1],
                "role_description": "Existing member",
            }

            async def heartbeat_reply(writer, token):
                counts[token] += 1
                if token != token_b and counts[token] == 1:
                    received_a.set()
                    await release_a.wait()
                await upstream.json_response(
                    writer, {"observed_at": "2026-11-25T00:00:00Z"}
                )

            upstream.heartbeat_reply = heartbeat_reply
            with open_store(socket) as notices:
                async with connect(config) as server:
                    coordinator = build_coordinator(
                        config, server, notices, NoticeOutput(), DesktopNotifier([]), {}
                    )

                    async def decide(state):
                        return await coordinator.execute(
                            owner,
                            "decide_session",
                            {
                                "harness_instance_id": install["harness_instance_id"],
                                "session_key": session_ref["id"],
                                "state": state,
                            },
                        )

                    async def register():
                        return await coordinator.execute(
                            install["binding_key"],
                            "register",
                            {
                                "name": "New member",
                                "description": "Checks connection status.",
                            },
                            session_ref,
                        )

                    def heartbeat(token):
                        # Headless bindings use the wake default (#336); nothing is attached.
                        report = {"reachability": {"state": "no_driver", "rooms": None}}
                        return ("POST", "/v1/presence/heartbeat", {}, token, report)

                    try:
                        async with coordinator.watching_inboxes():
                            with pytest.raises(ClientError) as pending:
                                await register()
                            assert pending.value.code == "session_pending"
                            token_a = notices.session(
                                install["harness_instance_id"], session_ref["id"]
                            )["member_token"]
                            request_a = heartbeat(token_a)

                            await until(lambda: counts[token_b] >= 2)
                            assert request_a not in upstream.calls
                            await decide("approved")
                            member_check = (
                                "GET", "/v1/members/me",
                                {"include_owner": ["true"], "include_binding": ["true"],
                                 "include_wake_batches": ["true"]},
                                token_a, None,
                            )
                            await until(lambda: member_check in upstream.calls)
                            assert request_a not in upstream.calls

                            await register()
                            await asyncio.wait_for(received_a.wait(), 2)
                            assert request_a in upstream.calls
                            assert heartbeat(token_b) in upstream.calls
                            await until(lambda: token_a in upstream.streams)
                            start_b = counts[token_b]
                            await until(lambda: counts[token_b] >= start_b + 2)
                            assert counts[token_a] == 1

                            release_a.set()
                            await until(lambda: counts[token_a] >= 2)
                            member_a = upstream.registered.pop(token_a)
                            start_a = upstream.calls.count(request_a)
                            await until(
                                lambda: upstream.calls.count(request_a) > start_a
                            )
                            start_b = counts[token_b]
                            await until(lambda: counts[token_b] >= start_b + 2)
                            assert upstream.calls.count(request_a) == start_a + 1

                            with pytest.raises(ClientError) as error:
                                await register()
                            assert error.value.code == "member_identity_changed"
                            upstream.registered[token_a] = member_a
                            start_a = counts[token_a]
                            await register()
                            await until(lambda: counts[token_a] > start_a)

                            await decide("rejected")
                            start_a = counts[token_a]
                            start_b = counts[token_b]
                            await until(lambda: counts[token_b] >= start_b + 2)
                            assert counts[token_a] == start_a

                            await decide("approved")
                            await until(lambda: counts[token_a] > start_a)
                    finally:
                        release_a.set()

                    after_shutdown = counts.copy()
                    await asyncio.sleep(0.1)
                    assert counts == after_shutdown

    asyncio.run(scenario())


def test_unsettled_submission_is_never_resent():
    import sqlite3

    from teamup_client._notices import NoticeStore

    store = NoticeStore(sqlite3.connect(":memory:"))
    notice = {"room_id": ROOM, "message_id": 2, "sender_member_id": MEMBERS[1]}
    for event_id in (1, 2, 3):
        store.record("s", {**notice, "event_id": event_id})
    store.set_harness_state("s", 1, "submitting")
    store.set_harness_state("s", 2, "waiting")
    store.abandon_submitting("s")
    assert store.state("s", 1)["harness_state"] == "unknown"
    assert [item["event_id"] for item in store.undecided("s")] == [2, 3]


def test_codex_driver_runs_the_cli_by_argv_and_maps_its_exit(monkeypatch):
    from teamup_harnesses import codex

    thread = "00000000-0000-4000-8000-0000000000aa"
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "argv.json"
        script = (
            "import json, sys, time\n"
            "open(sys.argv[1], 'w').write(json.dumps(sys.argv[2:]))\n"
            "time.sleep(float(sys.argv[2]))\n"
            "sys.exit(int(sys.argv[3]))\n"
        )

        def submit(delay, code, address=thread, text="$(touch x) -- 'hi'"):
            command = (sys.executable, "-c", script, str(log), delay, code)
            return asyncio.run(codex.submit_codex(command, address, None, text))

        assert submit("0", "0") is True
        assert json.loads(log.read_text()) == [
            "0",
            "0",
            "queue",
            "--disable",
            "daemon_auto_start",
            "--resume",
            "--thread",
            thread,
            "--message",
            "$(touch x) -- 'hi'",
        ]
        assert submit("0", "3") is False
        log.unlink()
        # A thread that is not a UUID could name a session or an option: no run.
        assert submit("0", "0", address="--help") is False
        assert submit("0", "0", address="my session") is False
        assert not log.exists()
        assert asyncio.run(codex.submit_codex((), thread, None, "x")) is False
        assert (
            asyncio.run(
                codex.submit_codex((f"{directory}/missing",), thread, None, "x")
            )
            is False
        )
        # A CLI that does not exit in time is killed; the result is unknown.
        monkeypatch.setattr(codex, "CODEX_TIMEOUT", 0.5)
        started = time.monotonic()
        assert submit("30", "0") is None
        assert time.monotonic() - started < 5


def test_cancelled_codex_submission_kills_the_cli():
    from teamup_harnesses import codex

    thread = "00000000-0000-4000-8000-0000000000aa"
    with tempfile.TemporaryDirectory() as directory:
        pid_file = Path(directory) / "pid"
        script = (
            "import os, sys, time\n"
            "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "time.sleep(30)\n"
        )

        async def run():
            command = (sys.executable, "-c", script, str(pid_file))
            task = asyncio.create_task(
                codex.submit_codex(command, thread, None, "x")
            )
            async with asyncio.timeout(PROCESS_START_TIMEOUT):
                while not pid_file.exists() or not pid_file.read_text():
                    assert not task.done(), "The CLI stopped before it wrote its pid"
                    await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return int(pid_file.read_text())

        pid = asyncio.run(run())
        # Killed and reaped: the process no longer exists.
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            kernel.GetExitCodeProcess.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                assert ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER: no such PID
            else:
                try:
                    exit_code = wintypes.DWORD()
                    assert kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                    assert exit_code.value != 259  # STILL_ACTIVE
                finally:
                    kernel.CloseHandle(handle)
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)


def test_linux_codex_command_defaults_to_path_lookup(monkeypatch):
    from teamup_harnesses import codex

    monkeypatch.setattr(codex.os, "access", lambda path, mode: True)
    assert codex.default_codex_command("linux") == ()


@pytest.mark.macos
def test_codex_command_defaults_to_the_bundled_cli_only_on_macos(monkeypatch):
    from teamup_harnesses import codex

    monkeypatch.setattr(codex.os, "access", lambda path, mode: True)
    assert codex.default_codex_command("darwin") == (str(codex.BUNDLED_CODEX),)
    monkeypatch.setattr(codex.os, "access", lambda path, mode: False)
    assert codex.default_codex_command("darwin") == ()


@pytest.mark.parametrize("command", ["codex", [1], ["co\0dex"], None])
def test_codex_command_must_be_an_argv_list(command):
    from teamup_client._config import ConfigError, read_config

    with tempfile.TemporaryDirectory() as directory:
        config, _ = write_config(Path(directory), "http://127.0.0.1:1")
        assert read_config(config).codex_command == ()
        config, _ = write_config(
            Path(directory), "http://127.0.0.1:1", codex_command=command
        )
        with pytest.raises(ConfigError, match="codex_command"):
            read_config(config)


def test_dm_notices_never_enter_the_mention_delivery_pipeline():
    import sqlite3

    from teamup_client._notices import NoticeStore

    store = NoticeStore(sqlite3.connect(":memory:"))
    dm_notice = {
        "event_id": 1,
        "kind": "dm",
        "dm_id": DM,
        "message_id": 2,
        "sender_member_id": MEMBERS[1],
    }
    assert store.record("s", dm_notice)
    # A DM notice has no desktop, delivery or wake state and never counts
    # as an unread mention.
    assert store.state("s", 1) is None
    assert store.next_pending("s") is None
    assert store.undecided("s") == []
    assert store.unread("s") == 0
    store.mark_delivered("s", [1])
    store.abandon_submitting("s")
    store.abandon_unsettled("s")
    assert store.page("s", 0, 50) == [dm_notice]


def test_allowed_dm_notice_queues_body_free_delivery_once():
    import sqlite3

    from teamup_client._notices import NoticeStore

    connection = sqlite3.connect(":memory:")
    store = NoticeStore(connection)
    notice = {
        "event_id": 1, "kind": "dm", "dm_id": DM, "message_id": 2,
        "sender_member_id": MEMBERS[1],
    }
    assert store.record("s", notice, epoch=3, deliver_dm=True)
    assert not store.record("s", notice, epoch=3, deliver_dm=True)
    assert store.next_pending("s") == notice
    assert store.undecided("s", epoch=2) == []
    assert store.undecided("s", epoch=3) == [notice]
    store.begin_attempt("s", 1, kind="dm")
    store.settle("s", 1, True, kind="dm")
    store.set_harness_state("s", 1, "submitted", epoch=3, kind="dm")

    reopened = NoticeStore(connection)
    assert reopened.next_pending("s") is None
    assert reopened.undecided("s", epoch=3) == []
    assert reopened.page("s", 0, 10) == [notice]
    assert reopened.unread("s") == 0


def test_dm_notices_stay_out_of_desktop_wake_and_mention_counts():
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            directory = Path(name)
            shown = directory / "shown.jsonl"
            async with gateway() as (upstream, server_url):
                config, socket = write_config(
                    directory, server_url, notify_command=recorder(shown)
                )
                token = BINDINGS[0]["member_token"]
                key = BINDINGS[0]["binding_key"]
                upstream.registered = {
                    token: {"member_id": MEMBERS[0], "role_description": "Backend"},
                    BINDINGS[1]["member_token"]: {
                        "member_id": MEMBERS[1],
                        "role_description": "Frontend",
                    },
                }
                dm_notice = {
                    "event_id": 5,
                    "kind": "dm",
                    "dm_id": DM,
                    "message_id": 4,
                    "sender_member_id": MEMBERS[1],
                }
                mention_notice = {
                    "event_id": 6,
                    "room_id": ROOM,
                    "message_id": 5,
                    "sender_member_id": MEMBERS[1],
                }
                upstream.events[token] = {
                    5: {
                        "event_id": 5,
                        "kind": "dm",
                        "message": {
                            "message_id": 4,
                            "dm_id": DM,
                            "sender_member_id": MEMBERS[1],
                            "client_message_id": "dm-1",
                            "text": "private dm text",
                            "created_at": "2026-11-24T12:00:00+00:00",
                        },
                    },
                    6: mention_event(6, 5),
                }
                when = time.time()
                async with daemon(config, socket) as child:
                    printed = [
                        json.loads(await asyncio.wait_for(child.stderr.readline(), 5))
                        for _ in range(2)
                    ]
                    assert printed == [dm_notice, mention_notice]
                    await until(lambda: not upstream.events[token])
                    # Only the mention reaches the desktop; the DM never does.
                    await until(lambda: recorded(shown))
                    [(moment, title, subtitle, body)] = recorded(shown)
                    assert moment - when < 5
                    assert (title, subtitle, body) == (
                        "Frontend mentioned you",
                        f"Room {ROOM[:8]}",
                        "Please review the schema",
                    )
                    await asyncio.sleep(0.5)
                    assert len(recorded(shown)) == 1
                    # Reading just the DM notice leaves the mention pending.
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 1, "unread_dms": 1
                    }
                    first = await call(socket, key, "notifications", {"limit": 1})
                    assert first["notifications"] == [dm_notice]
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 1
                    }
                    both = await call(socket, key, "notifications", {})
                    assert both["notifications"] == [dm_notice, mention_notice]
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 0
                    }
                    # The typed DM notice stays visible after the mention was read.
                    assert await call(socket, key, "notifications", {"after": 5}) == {
                        "notifications": [mention_notice]
                    }

    asyncio.run(scenario())


def test_full_first_page_of_dm_notices_still_surfaces_a_later_mention():
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token = BINDINGS[0]["member_token"]
                key = BINDINGS[0]["binding_key"]
                upstream.registered = {
                    token: {"member_id": MEMBERS[0], "role_description": "Backend"},
                    BINDINGS[1]["member_token"]: {
                        "member_id": MEMBERS[1],
                        "role_description": "Frontend",
                    },
                }
                # Fifty old DM notices fill the default first page, and the
                # fresh mention waits just past it in the shared event cursor.
                dm_events = {
                    event_id: {
                        "event_id": event_id,
                        "kind": "dm",
                        "message": {
                            "message_id": event_id,
                            "dm_id": DM,
                            "sender_member_id": MEMBERS[1],
                            "client_message_id": f"dm-{event_id}",
                            "text": "private dm text",
                            "created_at": "2026-11-24T12:00:00+00:00",
                        },
                    }
                    for event_id in range(1, 51)
                }
                dm_notices = [
                    {
                        "event_id": event_id,
                        "kind": "dm",
                        "dm_id": DM,
                        "message_id": event_id,
                        "sender_member_id": MEMBERS[1],
                    }
                    for event_id in range(1, 51)
                ]
                mention_notice = {
                    "event_id": 51,
                    "room_id": ROOM,
                    "message_id": 51,
                    "sender_member_id": MEMBERS[1],
                }
                upstream.events[token] = {**dm_events, 51: mention_event(51, 51)}
                async with daemon(config, socket) as child:
                    printed = [
                        json.loads(await asyncio.wait_for(child.stderr.readline(), 5))
                        for _ in range(51)
                    ]
                    assert printed == dm_notices + [mention_notice]
                    await until(lambda: not upstream.events[token])
                    # The default page holds only the fifty old DM rows, so
                    # the mention is still unread behind a full first page.
                    first = await call(socket, key, "notifications", {})
                    assert first == {"notifications": dm_notices}
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 1
                    }
                    # Paging with the last event_id of that page surfaces it.
                    second = await call(socket, key, "notifications", {"after": 50})
                    assert second == {"notifications": [mention_notice]}
                    assert await call(socket, key, "mention_status", {}) == {
                        "unread_mentions": 0
                    }
                    # A short page ends the walk, and every row stays readable
                    # through the same stateless cursor afterwards.
                    assert await call(socket, key, "notifications", {"after": 51}) == {
                        "notifications": []
                    }
                    again = await call(socket, key, "notifications", {"after": 50})
                    assert again == {"notifications": [mention_notice]}
                    earlier = await call(socket, key, "notifications", {"after": 48})
                    assert earlier == {
                        "notifications": dm_notices[48:] + [mention_notice]
                    }
                assert await child.stderr.read() == b""

    asyncio.run(scenario())


def test_dm_ipc_routing_credentials_and_error_passthrough():
    from teamup_client.ipc import ClientError, call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token_a, token_b = (binding["member_token"] for binding in BINDINGS)
                key_a, key_b = (binding["binding_key"] for binding in BINDINGS)
                upstream.registered = {
                    token: {"member_id": member, "role_description": "dev"}
                    for token, member in zip((token_a, token_b), MEMBERS, strict=True)
                }
                async with daemon(config, socket):
                    with pytest.raises(ClientError) as error:
                        await call(
                            socket, ENROLLMENT, "open_dm", {"member_id": MEMBERS[1]}
                        )
                    assert error.value.code == "unauthorized"
                    for method, params in [
                        ("open_dm", {}),
                        ("open_dm", {"member_id": "member"}),
                        ("open_dm", {"member_id": MEMBERS[1], "room_id": ROOM}),
                        (
                            "send_dm",
                            {
                                "dm_id": DM,
                                "client_message_id": "id",
                                "text": "hi",
                                "mention_member_id": MEMBERS[1],
                            },
                        ),
                        (
                            "send_dm",
                            {"dm_id": "dm", "client_message_id": "id", "text": "hi"},
                        ),
                        (
                            "send_dm",
                            {"dm_id": DM, "client_message_id": "id", "text": "   "},
                        ),
                        (
                            "send_dm",
                            {"dm_id": DM, "client_message_id": "", "text": "hi"},
                        ),
                        (
                            "send_dm",
                            {"dm_id": DM, "client_message_id": "x" * 129, "text": "hi"},
                        ),
                        (
                            "send_dm",
                            {
                                "dm_id": DM,
                                "client_message_id": "id",
                                "text": "x" * 8_001,
                            },
                        ),
                        ("read_dm", {}),
                        ("read_dm", {"dm_id": DM, "after": -1}),
                        ("read_dm", {"dm_id": DM, "limit": 101}),
                        ("close_dm", {"dm_id": DM}),
                    ]:
                        with pytest.raises(ClientError) as error:
                            await call(socket, key_a, method, params)
                        assert error.value.code == "invalid_request"

                    dm = await call(socket, key_a, "open_dm", {"member_id": MEMBERS[1]})
                    assert dm == {"dm_id": DM, "peer_member_id": MEMBERS[1]}
                    sent = await call(
                        socket,
                        key_b,
                        "send_dm",
                        {"dm_id": DM, "client_message_id": "dm-1", "text": "hello"},
                    )
                    assert sent == {
                        "message_id": 1,
                        "dm_id": DM,
                        "sender_member_id": MEMBERS[1],
                        "client_message_id": "dm-1",
                        "text": "hello",
                        "created_at": "2026-11-24T12:00:00+00:00",
                    }
                    upstream.dm_expiry = {
                        "expired_through_message_id": 0,
                        "history_truncated": True,
                    }
                    history = await call(
                        socket, key_a, "read_dm", {"dm_id": DM, "after": 0, "limit": 10}
                    )
                    assert history == {
                        "messages": [sent],
                        "expired_through_message_id": 0,
                        "history_truncated": True,
                    }
                    assert (
                        "POST",
                        "/v1/dms",
                        {},
                        token_a,
                        {"member_id": MEMBERS[1]},
                    ) in upstream.calls
                    assert (
                        "POST",
                        f"/v1/dms/{DM}/messages",
                        {},
                        token_b,
                        {"client_message_id": "dm-1", "text": "hello"},
                    ) in upstream.calls
                    assert (
                        "GET",
                        f"/v1/dms/{DM}/messages",
                        {"after": ["0"], "limit": ["10"]},
                        token_a,
                        None,
                    ) in upstream.calls

                    upstream.dm_open_error = "invalid_peer"
                    with pytest.raises(ClientError) as error:
                        await call(socket, key_a, "open_dm", {"member_id": MEMBERS[1]})
                    assert error.value.code == "invalid_peer"
                    assert MEMBERS[1] not in error.value.message

    asyncio.run(scenario())


def test_dm_ipc_send_transport_failures_distinguish_not_sent_and_unknown():
    from teamup_client.ipc import ClientError, call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token_a, token_b = (binding["member_token"] for binding in BINDINGS)
                key_a, key_b = (binding["binding_key"] for binding in BINDINGS)
                upstream.registered = {
                    token: {"member_id": member, "role_description": "dev"}
                    for token, member in zip((token_a, token_b), MEMBERS, strict=True)
                }
                async with daemon(config, socket):
                    assert await call(
                        socket, key_a, "open_dm", {"member_id": MEMBERS[1]}
                    ) == {"dm_id": DM, "peer_member_id": MEMBERS[1]}
                    upstream.dm_post_drop = True
                    with pytest.raises(ClientError) as unknown:
                        await call(
                            socket,
                            key_b,
                            "send_dm",
                            {"dm_id": DM, "client_message_id": "dm-lost", "text": "hello"},
                        )
                    assert unknown.value.code == "outcome_unknown"
                    posts = [
                        entry
                        for entry in upstream.calls
                        if entry[0] == "POST" and entry[1] == f"/v1/dms/{DM}/messages"
                    ]
                    assert len(posts) == 1, "no automatic retry after an unknown send"
                    assert upstream.dm_history == []
                    # Let the member verification read succeed, then refuse new
                    # connections: a direct DM send that cannot connect before
                    # writing is not_sent, while a read keeps unavailable.
                    upstream.close_after_member_read = True
                    with pytest.raises(ClientError) as refused:
                        await call(
                            socket,
                            key_b,
                            "send_dm",
                            {"dm_id": DM, "client_message_id": "dm-refused", "text": "hello"},
                        )
                    assert refused.value.code == "not_sent"
                    with pytest.raises(ClientError) as read_failed:
                        await call(socket, key_a, "read_dm", {"dm_id": DM})
                    assert read_failed.value.code == "unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("ignores_unknown_kinds", [True, False])
def test_old_server_leaves_normal_inbox_available(ignores_unknown_kinds):
    from teamup_client.ipc import ClientError, call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token_a = BINDINGS[0]["member_token"]
                key_a = BINDINGS[0]["binding_key"]
                upstream.registered = {
                    token_a: {"member_id": MEMBERS[0], "role_description": "dev"}
                }
                upstream.dm_enabled = False
                upstream.departure_filter_supported = ignores_unknown_kinds
                mention = {
                    "event_id": 5,
                    "kind": "mention",
                    "message": {
                        "message_id": 4,
                        "room_id": ROOM,
                        "sender_member_id": MEMBERS[1],
                        "client_message_id": "room-1",
                        "text": "room text",
                        "mention_member_id": MEMBERS[0],
                    },
                }
                async with daemon(config, socket):
                    with pytest.raises(ClientError) as error:
                        await call(socket, key_a, "open_dm", {"member_id": MEMBERS[1]})
                    assert error.value.code == "not_found"
                    heartbeat = ("POST", "/v1/presence/heartbeat", {}, token_a)
                    await until(lambda: any(call[:4] == heartbeat for call in upstream.calls))
                    await until(lambda: token_a in upstream.streams)
                    upstream.events[token_a] = {5: mention}
                    stream = upstream.streams[token_a]
                    stream.write(b"event: inbox_changed\ndata: {}\n\n")
                    await stream.drain()
                    await until(lambda: not upstream.events[token_a])
                    expected_kinds = "message,mention,dm"
                    if ignores_unknown_kinds:
                        expected_kinds += ",room_left,member_joined"
                    assert (
                        "GET",
                        "/v1/inbox",
                        {
                            "after": ["0"],
                            "limit": ["100"],
                            "kinds": [expected_kinds],
                        },
                        token_a,
                        None,
                    ) in upstream.calls
                    assert await call(socket, key_a, "notifications", {}) == {
                        "notifications": [
                            {
                                "event_id": 5,
                                "room_id": ROOM,
                                "message_id": 4,
                                "sender_member_id": MEMBERS[1],
                            }
                        ]
                    }

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["batch", "old", "board_changed", "invalid_receipt"])
def test_inbox_drains_ordinary_runs_before_processing_mentions(mode):
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token = BINDINGS[0]["member_token"]
                key = BINDINGS[0]["binding_key"]
                upstream.registered[token] = {
                    "member_id": MEMBERS[0], "role_description": "dev"
                }
                upstream.events[token] = {
                    event_id: {
                        **mention_event(event_id, event_id),
                        "kind": "mention" if event_id == 4 else "message",
                    }
                    for event_id in range(2, 7)
                }
                first_batch = asyncio.Event()
                unblock = asyncio.Event()

                async def acknowledge(writer, recipient, event_ids):
                    assert recipient == token
                    if event_ids == [2, 3] and mode == "batch":
                        first_batch.set()
                        await unblock.wait()
                    if mode == "board_changed":
                        await upstream.json_response(
                            writer,
                            {"error": {"code": "board_ack_required", "message": "New Board"}},
                            409,
                        )
                        return
                    if mode == "invalid_receipt" and not first_batch.is_set():
                        first_batch.set()
                        await upstream.json_response(writer, {"event_ids": [event_ids[0]]})
                        return
                    for event_id in event_ids:
                        upstream.events[token].pop(event_id)
                    await upstream.json_response(writer, {"event_ids": event_ids})

                if mode != "old":
                    upstream.batch_ack_reply = acknowledge
                async with daemon(config, socket):
                    if mode == "batch":
                        try:
                            await until(
                                lambda: first_batch.is_set() or not upstream.events[token]
                            )
                            assert first_batch.is_set()
                            assert await call(socket, key, "notifications", {}) == {
                                "notifications": []
                            }
                        finally:
                            unblock.set()
                    await until(lambda: not upstream.events[token])
                    events = [
                        (path, body) for method, path, _, _, body in upstream.calls
                        if method == "POST" and path.startswith("/v1/inbox/")
                    ]
                    early = ("/v1/inbox/ack", {"event_ids": [2, 3]})
                    late = ("/v1/inbox/ack", {"event_ids": [5, 6]})
                    expected = [early]
                    fallback = mode in ("old", "board_changed")
                    if fallback:
                        expected.extend(
                            (f"/v1/inbox/{event_id}/ack", None) for event_id in (2, 3)
                        )
                    if mode == "invalid_receipt":
                        expected.append(early)
                    expected.extend([("/v1/inbox/4/ack", None), late])
                    if fallback:
                        expected.extend(
                            (f"/v1/inbox/{event_id}/ack", None) for event_id in (5, 6)
                        )
                    assert events == expected
                    notices = await call(socket, key, "notifications", {})
                    assert [notice["event_id"] for notice in notices["notifications"]] == [4]

    asyncio.run(scenario())


def test_dm_notices_are_typed_deduped_acked_and_survive_restart():
    from teamup_client.ipc import call

    async def scenario():
        with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
            async with gateway() as (upstream, server_url):
                config, socket = write_config(Path(name), server_url)
                token_a = BINDINGS[0]["member_token"]
                key_a = BINDINGS[0]["binding_key"]
                key_b = BINDINGS[1]["binding_key"]
                upstream.registered = {
                    token_a: {"member_id": MEMBERS[0], "role_description": "dev"}
                }
                dm_event = {
                    "event_id": 8,
                    "kind": "dm",
                    "message": {
                        "message_id": 7,
                        "dm_id": DM,
                        "sender_member_id": MEMBERS[1],
                        "client_message_id": "dm-1",
                        "text": "private dm text",
                        "created_at": "2026-11-24T12:00:00+00:00",
                    },
                }
                mention_event = {
                    "event_id": 9,
                    "kind": "mention",
                    "message": {
                        "message_id": 8,
                        "room_id": ROOM,
                        "sender_member_id": MEMBERS[1],
                        "client_message_id": "room-1",
                        "text": "room text",
                        "mention_member_id": MEMBERS[0],
                    },
                }
                pending_event = {
                    "event_id": 10,
                    "kind": "dm",
                    "message": {**dm_event["message"], "message_id": 9},
                }
                dm_notice = {
                    "event_id": 8,
                    "kind": "dm",
                    "dm_id": DM,
                    "message_id": 7,
                    "sender_member_id": MEMBERS[1],
                }
                mention_notice = {
                    "event_id": 9,
                    "room_id": ROOM,
                    "message_id": 8,
                    "sender_member_id": MEMBERS[1],
                }
                pending_notice = {**dm_notice, "event_id": 10, "message_id": 9}
                # An expired event fails its ack with 404 but stays recorded.
                upstream.events[token_a] = {
                    8: dm_event,
                    9: mention_event,
                    10: pending_event,
                }
                upstream.expired_acks = {8}
                upstream.ack_failures[10] = 50
                async with daemon(config, socket) as first:
                    for notice in (dm_notice, mention_notice, pending_notice):
                        printed = await asyncio.wait_for(first.stderr.readline(), 5)
                        assert json.loads(printed) == notice
                    # The 404 ack kept draining: the later events were acknowledged.
                    assert 8 not in upstream.events[token_a]
                    assert 9 not in upstream.events[token_a]
                    assert 10 in upstream.events[token_a]
                    assert await call(socket, key_a, "notifications", {}) == {
                        "notifications": [dm_notice, mention_notice, pending_notice]
                    }
                    assert await call(socket, key_b, "notifications", {}) == {
                        "notifications": []
                    }
                    first.kill()
                    await first.wait()
                assert socket.exists()

                upstream.ack_failures[10] = 0
                async with daemon(config, socket) as second:
                    await until(lambda: not upstream.events[token_a])
                    # Redelivering the recorded events adds no notice and no output.
                    upstream.events[token_a][8] = dm_event
                    upstream.events[token_a][9] = mention_event
                    stream = upstream.streams[token_a]
                    stream.write(b"event: inbox_changed\ndata: {}\n\n")
                    await stream.drain()
                    await until(lambda: not upstream.events[token_a])
                    later_event = {
                        "event_id": 11,
                        "kind": "dm",
                        "message": {**dm_event["message"], "message_id": 10},
                    }
                    later_notice = {**dm_notice, "event_id": 11, "message_id": 10}
                    upstream.events[token_a][11] = later_event
                    stream.write(b"event: inbox_changed\ndata: {}\n\n")
                    await stream.drain()
                    printed = await asyncio.wait_for(second.stderr.readline(), 5)
                    assert json.loads(printed) == later_notice
                    await until(lambda: not upstream.events[token_a])
                    expected = [dm_notice, mention_notice, pending_notice, later_notice]
                    assert await call(socket, key_a, "notifications", {}) == {
                        "notifications": expected
                    }
                    env = {"TEAMUP_SOCKET": str(socket), "TEAMUP_BINDING_KEY": key_a}
                    process = await cli("notifications", env=env)
                    stdout, stderr = await process.communicate()
                    assert process.returncode == 0 and stderr == b""
                    assert json.loads(stdout) == {"notifications": expected}
                assert await second.stderr.read() == b""

    asyncio.run(scenario())


def test_notice_store_migrates_v1_rows_and_keeps_typed_dm_notices():
    import sqlite3

    from teamup_client._config import Binding
    from teamup_client._notices import binding_scope, open_store

    with tempfile.TemporaryDirectory(dir=None if sys.platform == "win32" else "/tmp") as name:
        socket = Path(name) / "teamup.sock"
        binding = Binding(
            binding_key="B" * 43,
            member_token="C" * 43,
            harness_instance_id="harness",
            session_key="session-a",
        )
        scope = binding_scope("http://127.0.0.1:8000", binding)
        path = socket.with_name(f"{socket.name}.notices.sqlite3")
        legacy = sqlite3.connect(path)
        with legacy:
            legacy.execute(
                """
                CREATE TABLE notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    room_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_member_id TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
                """
            )
            legacy.execute(
                "INSERT INTO notices VALUES (?, ?, ?, ?, ?)",
                (scope, 3, ROOM, 2, MEMBERS[1]),
            )
            # A store written by the DM-only Client: typed rows without any
            # delivery state, kept readable across the restart.
            legacy.execute(
                """
                CREATE TABLE dm_notices (
                    binding_scope TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    dm_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    sender_member_id TEXT NOT NULL,
                    PRIMARY KEY (binding_scope, event_id)
                ) WITHOUT ROWID
                """
            )
            legacy.execute(
                "INSERT INTO dm_notices VALUES (?, ?, ?, ?, ?)",
                (scope, 5, DM, 4, MEMBERS[1]),
            )
        legacy.close()
        path.chmod(0o600)

        legacy_notice = {
            "event_id": 3,
            "room_id": ROOM,
            "message_id": 2,
            "sender_member_id": MEMBERS[1],
        }
        legacy_dm_notice = {
            "event_id": 5,
            "kind": "dm",
            "dm_id": DM,
            "message_id": 4,
            "sender_member_id": MEMBERS[1],
        }
        dm_notice = {
            "event_id": 8,
            "kind": "dm",
            "dm_id": DM,
            "message_id": 7,
            "sender_member_id": MEMBERS[1],
        }
        with open_store(socket) as store:
            # The restart upgraded the mention rows but left both readable,
            # in order, with the typed DM shape preserved.
            assert store.page(scope, 0, 50) == [legacy_notice, legacy_dm_notice]
            assert store.state(scope, 3) == {
                "state": "shown",
                "attempts": 0,
                "harness_state": "skipped",
            }
            assert store.record(scope, dm_notice) is True
            assert store.record(scope, dm_notice) is False
            assert store.record(scope, legacy_notice) is False
            assert store.record(scope, legacy_dm_notice) is False
            assert store.page(scope, 0, 50) == [
                legacy_notice,
                legacy_dm_notice,
                dm_notice,
            ]
            assert store.page(scope, 5, 50) == [dm_notice]
            assert store.page(scope, 8, 50) == []


def test_server_retirement_surfaces_while_local_archive_write_is_retried(tmp_path):
    import sqlite3

    from teamup_client._config import read_config
    from teamup_client._notices import NoticeStore
    from teamup_client.ipc import ClientError
    from teamup_client.main import build_coordinator

    profile = {"member_id": MEMBERS[0], "role_description": "Retired", "retired": True}

    class RetiredServer:
        async def request(self, verb, path, token, **kwargs):
            assert token == BINDINGS[0]["member_token"]
            if (verb, path) == ("GET", "/members/me/retirement"):
                return profile
            assert (verb, path) == ("GET", "/rooms")
            raise ClientError("not_registered", "The bearer is revoked")

    async def run():
        config_path, _ = write_config(tmp_path, "http://127.0.0.1:1", bindings=[BINDINGS[0]])
        config = read_config(config_path)
        with sqlite3.connect(":memory:") as db:
            notices = NoticeStore(db)
            coordinator = build_coordinator(config, RetiredServer(), notices, None, None, {})
            db.execute("""
                CREATE TRIGGER fail_archive BEFORE INSERT ON retired_sessions
                BEGIN SELECT RAISE(ABORT, 'local write failed'); END
            """)
            for attempt in range(2):
                with pytest.raises(ClientError) as retired:
                    await coordinator.execute(BINDINGS[0]["binding_key"], "list_rooms", {})
                assert retired.value.code == "member_retired"
                if attempt == 0:
                    assert coordinator.console_retired_sessions() == []
                    assert coordinator.console_sessions() == ()
                    # An owner rejection can remove the active binding while archiving is pending.
                    coordinator._sessions.clear()
                    for method in ("notifications", "mention_status"):
                        with pytest.raises(ClientError) as revoked:
                            await coordinator.execute(BINDINGS[0]["binding_key"], method, {})
                        assert revoked.value.code == "member_retired"
                    db.execute("DROP TRIGGER fail_archive")
            assert coordinator.console_retired_sessions()[0]["member_id"] == profile["member_id"]

    asyncio.run(run())


def test_persisted_session_leases_survive_restart_and_clear_on_reject_or_retire(tmp_path):
    from teamup_client._binding_types import Lease
    from teamup_client._config import owner_key, read_config
    from teamup_client._desktop import DesktopNotifier
    from teamup_client._notice_output import NoticeOutput
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError
    from teamup_client.main import build_coordinator

    install = {"binding_key": "H" * 42 + "A", "harness_instance_id": "codex@persist"}
    approved_thread = "00000000-0000-4000-8000-0000000000b1"
    pending_thread = "00000000-0000-4000-8000-0000000000b2"
    rejected_thread = "00000000-0000-4000-8000-0000000000b3"
    static_thread = "00000000-0000-4000-8000-0000000000b4"

    class StubServer:
        async def request(self, verb, path, token, **kwargs):
            if (verb, path) == ("GET", "/members/me"):
                return {"member_id": MEMBERS[0], "role_description": "Worker"}
            if (verb, path) == ("POST", "/members"):
                return {"member_id": MEMBERS[0], "role_description": "Worker"}
            if (verb, path) == ("GET", "/sync/capabilities"):
                raise ClientError("not_found", "Legacy server")
            if (verb, path) == ("POST", "/members/me/retire"):
                return {
                    "member_id": MEMBERS[0],
                    "role_description": "Worker",
                    "retired": True,
                }
            return {"rooms": []}

    async def noop_driver(*_args):
        return True

    async def run():
        config_path, socket = write_config(
            tmp_path,
            "http://127.0.0.1:1",
            bindings=[BINDINGS[0], BINDINGS[1]],
            installs=[install],
        )
        config = read_config(config_path)
        owner = owner_key(config)
        drivers = {"codex": noop_driver}

        def make_coordinator(store):
            return build_coordinator(
                config,
                StubServer(),
                store,
                NoticeOutput(),
                DesktopNotifier([]),
                drivers,
            )

        with open_store(socket) as store:
            first = make_coordinator(store)
            # Record Codex leases on pending, approved, rejected, and static sessions.
            for thread in (approved_thread, pending_thread, rejected_thread):
                with pytest.raises(ClientError) as pending:
                    await first.execute(
                        install["binding_key"],
                        "register",
                        {"name": "Worker", "description": "Handles tasks."},
                        {"kind": "codex", "id": thread},
                    )
                assert pending.value.code == "session_pending"
            await first.execute(
                owner,
                "decide_session",
                {
                    "harness_instance_id": install["harness_instance_id"],
                    "session_key": approved_thread,
                    "state": "approved",
                },
            )
            await first.execute(
                owner,
                "decide_session",
                {
                    "harness_instance_id": install["harness_instance_id"],
                    "session_key": rejected_thread,
                    "state": "rejected",
                },
            )
            # A rejected session cannot re-establish a persisted lease.
            with pytest.raises(ClientError) as denied:
                await first.execute(
                    install["binding_key"],
                    "register",
                    {"name": "Worker", "description": "Handles tasks."},
                    {"kind": "codex", "id": rejected_thread},
                )
            assert denied.value.code == "unauthorized"
            # Static binding with a Codex call also persists its thread address.
            await first.execute(
                BINDINGS[0]["binding_key"],
                "list_rooms",
                {},
                {"kind": "codex", "id": static_thread},
            )
            # A session cannot silently change its harness kind while replacing a lease.
            migrated_id = (BINDINGS[1]["harness_instance_id"], BINDINGS[1]["session_key"])
            await first.execute(
                BINDINGS[1]["binding_key"],
                "list_rooms",
                {},
                {"kind": "codex", "id": static_thread},
            )
            assert migrated_id in store.session_leases()
            with pytest.raises(ClientError) as changed:
                first._set_lease(
                    migrated_id,
                    Lease("claude-code", "/tmp/claude.sock", "secret-token"),
                )
            assert changed.value.code == "unauthorized"
            assert store.session_leases() == {
                (install["harness_instance_id"], approved_thread): ("codex", approved_thread),
                (install["harness_instance_id"], pending_thread): ("codex", pending_thread),
                (BINDINGS[0]["harness_instance_id"], BINDINGS[0]["session_key"]): (
                    "codex", static_thread,
                ),
                migrated_id: ("codex", static_thread),
            }
            store.set_session_lease("removed-install", "orphan", "codex", static_thread)

        # Simulate an upgrade whose dynamic rows predate persisted harness kinds.
        with open_store(socket) as store, store._db:
            store._db.execute("UPDATE sessions SET harness = NULL")

        # Simulate a Client restart with a fresh Coordinator on the same store.
        with open_store(socket) as store:
            restarted = make_coordinator(store)
            assert ("removed-install", "orphan") not in store.session_leases()
            approved_id = (install["harness_instance_id"], approved_thread)
            pending_id = (install["harness_instance_id"], pending_thread)
            rejected_id = (install["harness_instance_id"], rejected_thread)
            static_id = (BINDINGS[0]["harness_instance_id"], BINDINGS[0]["session_key"])

            assert (restarted._leases[approved_id].kind, restarted._leases[approved_id].address) == (
                "codex",
                approved_thread,
            )
            assert (restarted._leases[pending_id].kind, restarted._leases[pending_id].address) == (
                "codex",
                pending_thread,
            )
            assert (restarted._leases[static_id].kind, restarted._leases[static_id].address) == (
                "codex",
                static_thread,
            )
            assert rejected_id not in restarted._leases

            report = {
                (item["harness_instance_id"], item["session_key"]): item
                for item in (await restarted.execute(owner, "sessions", {}))["sessions"]
            }
            assert report[approved_id]["attached"] == "codex"
            assert report[approved_id]["harness"] == "codex"
            assert report[approved_id]["wake_capable"] is True
            assert store.session(*approved_id)["harness"] == "codex"
            assert report[pending_id]["attached"] == "codex"
            assert report[static_id]["attached"] == "codex"
            assert report[rejected_id]["attached"] is None

            # Retiring the approved session clears its persisted Codex lease.
            await restarted.execute(
                install["binding_key"],
                "retire_identity",
                {},
                {"kind": "codex", "id": approved_thread},
            )
            assert approved_id not in restarted._leases
            assert approved_id not in store.session_leases()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["os", "sqlite"])
def test_storage_failure_names_what_failed_without_the_folder(kind, monkeypatch, capsys):
    import sqlite3

    import teamup_client.main as entry

    def open_local_store(*args, **kwargs):
        if kind == "os":
            error = PermissionError(13, "Access is denied", "/private-folder/client.db")
            error.winerror = 32
            raise error
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(entry, "login", open_local_store)

    assert entry.main(["login", "--config", "/private-folder/client.json", "--username", "alice"]) == 1

    output = capsys.readouterr()
    assert not output.out
    first, detail = output.err.splitlines()
    assert first == "Could not access the Client socket or local storage"
    assert "in open_local_store (test_client.py:" in detail
    assert "private-folder" not in detail
    if kind == "os":
        assert detail.startswith("Cause: PermissionError errno=13 winerror=32 filename=client.db ")
    else:
        assert detail.startswith("Cause: OperationalError ")
