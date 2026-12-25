"""How a caller sees a TeamUp Client that is slow, absent or broken (#640)."""

import asyncio
import json
import os
import tempfile
from pathlib import Path

import pytest
from teamup_client import ipc
from teamup_client._local import listen

from tests._private import private_data_dir

KEY = "k" * 43
PROFILE_KEY = "A" * 43  # Canonical base64 of 32 zero bytes.
SESSION = {"id": "session", "kind": "claude-code"}


@pytest.fixture
def endpoint():
    short = None if os.name == "nt" else "/tmp"  # Unix socket path limit
    with tempfile.TemporaryDirectory(prefix="tu-ipc-", dir=short) as directory:
        yield private_data_dir(Path(directory)) / "client.sock"


async def attach(endpoint):
    async with ipc.attach(endpoint, KEY, SESSION, "address", "token"):
        pass


CALLS = {
    "call": lambda endpoint: ipc.call(endpoint, KEY, "join_room", {}),
    "history": lambda endpoint: ipc.call(endpoint, KEY, "read_messages", {}),
    "attach": attach,
}


def failure(endpoint, call, handle=None):
    async def run():
        if handle is None:
            return await CALLS[call](endpoint)
        async with listen(endpoint, handle):
            return await CALLS[call](endpoint)

    with pytest.raises(ipc.ClientError) as error:
        asyncio.run(run())
    assert error.value.code == "unavailable"
    return error.value.message


@pytest.mark.parametrize("call", CALLS)
def test_a_client_that_does_not_answer_in_time_says_so(endpoint, monkeypatch, call):
    monkeypatch.setattr(ipc, "CALL_SECONDS", 0.5)
    monkeypatch.setattr(ipc, "HISTORY_CALL_SECONDS", 0.5)

    async def stall(reader, writer):
        try:
            await reader.readline()
            await asyncio.sleep(30)
        finally:
            writer.close()

    message = failure(endpoint, call, stall)
    assert message == (
        "TeamUp Client did not answer in time; the request may still have taken effect"
    )


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize("reply", [b"", b"not JSON\n"], ids=["closed", "invalid"])
def test_a_missing_or_invalid_reply_is_not_called_a_timeout(endpoint, call, reply):
    async def answer(reader, writer):
        try:
            await reader.readline()
            writer.write(reply)
            await writer.drain()
        finally:
            writer.close()

    assert failure(endpoint, call, answer) == "TeamUp Client is unavailable"


@pytest.mark.parametrize("reply", [b"", b"not JSON\n"], ids=["closed", "invalid"])
def test_an_attachment_without_a_valid_reply_is_closed(endpoint, monkeypatch, reply):
    writers = []
    connect = ipc.open_endpoint

    async def recording(*args, **options):
        reader, writer = await connect(*args, **options)
        writers.append(writer)
        return reader, writer

    async def answer(reader, writer):
        try:
            await reader.readline()
            writer.write(reply)
            await writer.drain()
        finally:
            writer.close()

    async def run():
        async with listen(endpoint, answer):
            with pytest.raises(ipc.ClientError):
                await attach(endpoint)
            [writer] = writers
            assert writer.is_closing()

    monkeypatch.setattr(ipc, "open_endpoint", recording)
    asyncio.run(run())


@pytest.mark.parametrize("call", CALLS)
def test_an_absent_client_is_not_called_a_timeout(endpoint, call):
    assert failure(endpoint, call) == "TeamUp Client is unavailable"


def test_the_time_limits_are_unchanged():
    assert (ipc.CALL_SECONDS, ipc.HISTORY_CALL_SECONDS) == (15, 60)


def write_profile(path, socket_path):
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"socket_path": str(socket_path), "binding_key": PROFILE_KEY}, stream)


@pytest.mark.parametrize("folder", ["as typed", "absolute"])
def test_a_profile_path_without_a_known_home_is_refused_like_any_other(
    folder, unresolved_home, private_test_dir, monkeypatch
):
    # A usable profile that really has this name, below the working directory,
    # is not what the owner meant and is never opened (#808). It names its socket
    # as each way of reading the path would expect, so nothing else refuses it.
    monkeypatch.chdir(private_test_dir)
    path = Path(unresolved_home + "/profile.json")
    path.parent.mkdir()
    parent = path.parent if folder == "as typed" else Path.cwd() / path.parent
    write_profile(path, parent / "client.sock")
    with pytest.raises(ipc.ClientError) as error:
        ipc.profile_binding(str(path))
    assert error.value.code == "unauthorized"
    assert error.value.message == "Cannot open the private TeamUp connection profile."


def test_a_profile_path_with_a_home_name_that_cannot_be_encoded_is_refused_like_any_other():
    # POSIX raises UnicodeEncodeError while it looks this user up (#808).
    with pytest.raises(ipc.ClientError) as error:
        ipc.profile_binding("~\ud800/profile.json")
    assert error.value.code == "unauthorized"
    assert error.value.message == "Cannot open the private TeamUp connection profile."


def test_a_profile_path_still_expands_the_home_directory(private_test_dir, monkeypatch):
    home = private_test_dir
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    write_profile(home / "profile.json", home / "client.sock")
    assert ipc.profile_binding("~/profile.json") == (str(home / "client.sock"), PROFILE_KEY)
