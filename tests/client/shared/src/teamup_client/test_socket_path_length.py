"""A Client socket path that the system cannot bind gets a named refusal (#776).

Every test runs on every platform. Native Windows has no such socket, so there
the same long path must keep working.
"""

import asyncio
import json
import os
import secrets
import socket
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
from teamup_client import _local, ipc, main, settings
from teamup_client._config import (
    ConfigError,
    create_connection_profile,
    create_original_profile,
    locked_config,
    read_config,
    require_profile_location,
    save_account_token,
)
from teamup_client._local import LocalError, listen, lock_endpoint

from tests._env import short_socket_dir
from tests._private import private_data_dir

WINDOWS = sys.platform == "win32"
# What the system's own bind takes, written out here and not read from the code:
# sun_path is 108 bytes on Linux and 104 on macOS, and one of them is the NUL.
LIMIT = 107 if sys.platform.startswith("linux") else 103
REFUSAL = "Use a shorter Client directory"
NAMES = {"ascii": "d", "two-byte": "\u00e9"}


@pytest.fixture
def root():
    with short_socket_dir() as directory:
        yield private_data_dir(directory)


def folder_for(root, size, fill="d", *, below="client.sock"):
    """An absent folder in which ``below`` has a path of exactly ``size`` encoded bytes."""
    room = size - len(os.fsencode(root / "x" / below)) + 1
    width = len(os.fsencode(fill))
    folder = root / (fill * (room // width) + "d" * (room % width))
    assert len(os.fsencode(folder / below)) == size
    return folder


def refused(error=LocalError):
    """The named refusal, or nothing at all on native Windows."""
    if WINDOWS:
        return nullcontext()
    return pytest.raises(error, match=f"^{REFUSAL}.* {LIMIT + 1} bytes .* {LIMIT}$")


def write_profile(root, socket_path, **extra):
    profile = root / "client.json"
    profile.write_text(json.dumps({
        "server_url": "http://127.0.0.1:1",
        "socket_path": str(socket_path),
        "account_token": secrets.token_urlsafe(32),
        "bindings": [],
        "dsh_state": "",
        **extra,
    }), encoding="utf-8")
    profile.chmod(0o600)
    return profile


async def answer(reader, writer):
    await reader.readline()
    writer.write(b'{"result":{"ok":true}}\n')
    await writer.drain()
    writer.close()


async def served_call(path):
    async with listen(path, answer):
        return await ipc.call(path, "k" * 43, "sessions", {})


@pytest.mark.parametrize("fill", NAMES.values(), ids=NAMES)
def test_the_longest_path_the_system_binds_is_served_and_called(root, fill):
    path = folder_for(root, LIMIT, fill) / "client.sock"
    with lock_endpoint(path, remove_stale_socket=True):
        assert asyncio.run(served_call(path)) == {"ok": True}


@pytest.mark.parametrize("fill", NAMES.values(), ids=NAMES)
def test_one_byte_more_is_refused_by_name_where_the_system_refuses_it(root, fill):
    folder = folder_for(root, LIMIT + 1, fill)
    path = folder / "client.sock"
    with refused(), lock_endpoint(path, remove_stale_socket=True):
        assert asyncio.run(served_call(path)) == {"ok": True}
    if WINDOWS:
        return
    assert not folder.exists()
    folder.mkdir(mode=0o700)
    # The system agrees: the rule refuses nothing that would have worked.
    with socket.socket(socket.AF_UNIX) as raw, pytest.raises(OSError):
        raw.bind(str(path))
    with refused():
        asyncio.run(served_call(path))


def test_a_call_names_the_length_and_not_an_absent_client(root):
    async def attach(path):
        async with ipc.attach(path, "k" * 43, {"kind": "codex", "id": "x"}, "address", "token"):
            pass

    for size in (LIMIT, LIMIT + 1):
        path = folder_for(root, size) / "client.sock"
        for request in (ipc.call(path, "k" * 43, "sessions", {}), attach(path)):
            with pytest.raises(ipc.ClientError) as error:
                asyncio.run(request)
            assert error.value.code == "unavailable"
            named = error.value.message.startswith(REFUSAL)
            assert named is (size > LIMIT and not WINDOWS)
            assert str(root) not in error.value.message


def test_serve_and_owner_commands_name_the_length(root, capsys):
    # A managed SSH profile without the desktop's provider is refused right
    # after the lock is taken, so serve ends here on every platform.
    managed = {"server_socket": str(root / "server.sock"),
               "managed_ssh": {"host": "team", "remote_port": 1}}
    for size in (LIMIT, LIMIT + 1):
        named = size > LIMIT and not WINDOWS
        folder = folder_for(root, size)
        profile = write_profile(root, folder / "client.sock", **managed)

        assert main.main(["sessions", "--config", str(profile)]) == 1
        message = json.loads(capsys.readouterr().err)["error"]["message"]
        assert message.startswith(REFUSAL) is named

        assert main.main(["serve", "--config", str(profile)]) == 1
        error = capsys.readouterr().err
        assert error.startswith(REFUSAL if named else "Open TeamUp.app")
        assert folder.exists() is not named


def test_a_profile_with_a_long_path_can_still_be_read_and_corrected(root):
    path = folder_for(root, LIMIT + 1) / "client.sock"
    profile = write_profile(root, path)
    assert read_config(profile).socket_path == path
    summary = settings.handle({"op": "summary", "configs": [str(profile)]}, Path("unused"))
    assert asyncio.run(summary) == {
        "destinations": [{"transport": "http", "origin": "http://127.0.0.1:1"}]
    }
    # What login does with the profile: lock it, then save the new token.
    token = secrets.token_urlsafe(32)
    with locked_config(profile) as (config, data, contents):
        save_account_token(profile, config, data, contents, token)
    assert read_config(profile).account_token == token


def test_creating_a_profile_uses_the_same_limit(root):
    fits = folder_for(root, LIMIT)
    create_connection_profile(fits / "client.json", "https://team.example")
    assert read_config(fits / "client.json").socket_path == fits / "client.sock"

    long = folder_for(root, LIMIT + 1)
    with refused(ConfigError):
        create_connection_profile(long / "client.json", "https://team.example")
    assert (long / "client.json").exists() is WINDOWS
    assert long.exists() is WINDOWS


def test_the_original_profile_uses_the_same_limit(root):
    # The random name takes the 37 bytes that the name made from the path took,
    # so a home directory that had room before #762 still has it.
    root = root.resolve()
    below = Path(".teamup-0123456789abcdef") / "client.sock"
    fits = folder_for(root, LIMIT, below=below) / "client.json"
    long = folder_for(root, LIMIT + 1, below=below) / "client.json"
    if WINDOWS:  # A drive letter's colon rules this layout out, whatever the length.
        for profile in (fits, long):
            with pytest.raises(ConfigError, match="without colons"):
                require_profile_location(profile)
        return
    assert len(os.fsencode(fits.parent)) == LIMIT - 37
    require_profile_location(fits)
    create_original_profile(fits, "https://team.example")
    assert len(os.fsencode(read_config(fits).socket_path)) == LIMIT
    for refuse in (require_profile_location, lambda path: create_original_profile(path, "https://team.example")):
        with refused(ConfigError):
            refuse(long)
    assert not long.parent.exists()


@pytest.mark.parametrize("platform,limit", [("linux", 107), ("darwin", 103), ("win32", None)])
def test_each_platform_has_its_own_limit(monkeypatch, platform, limit):
    # The rule alone, so that no runner leaves another platform's answer unread.
    monkeypatch.setattr(_local.sys, "platform", platform)
    if limit is None:
        _local.require_socket_path("/" + "d" * 5000)
        return
    _local.require_socket_path("/" + "d" * (limit - 1))
    with pytest.raises(LocalError, match=f"at most {limit}$"):
        _local.require_socket_path("/" + "d" * limit)
