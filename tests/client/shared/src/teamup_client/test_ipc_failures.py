"""How a caller sees a TeamUp Client that is slow, absent or broken (#640)."""

import asyncio
import os
import tempfile
from pathlib import Path

import pytest
from teamup_client import ipc
from teamup_client._local import listen

from tests._private import private_data_dir

KEY = "k" * 43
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
