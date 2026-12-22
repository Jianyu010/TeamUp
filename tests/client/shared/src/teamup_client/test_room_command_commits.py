"""Which facts of a room command share a commit, and what a kill leaves behind (#670)."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from teamup_client._room_store import CommandScope, open_room_store
from teamup_client.ipc import ClientError
from test_room_commands import MEMBER, ROOM, Binding, Server, send

from tests._env import minimal_env

SCOPE = CommandScope("profile", "account", MEMBER, ROOM)
# Runs one command, reports the Server's state at the named step, then waits to be killed.
CHILD = """
import asyncio, json, sys, time
from pathlib import Path
from teamup_client._room_store import open_room_store
from test_room_commands import Binding, Server
socket_path, step, method, params = sys.argv[1:]
server = Server()
def stop():
    state = {name: getattr(server, name) for name in ("attempts", "receipts", "messages")}
    print(json.dumps(state), flush=True)
    time.sleep(60)
async def request(method, path, token, **kwargs):
    if method == "POST" and step == "dispatched":
        server.attempts.append(kwargs["body"])
        stop()
    result = await server.request(method, path, token, **kwargs)
    if method == "POST" and step == "committed":
        stop()
    return result
async def run():
    from teamup_client._room_commands import RoomCommands
    with open_room_store(Path(socket_path)) as store:
        save = store.save_command_receipt
        def saved(*args):
            save(*args)
            if step == "received":
                stop()
        store.save_command_receipt = saved
        await RoomCommands(store, request, lambda _: True).execute(
            Binding(), method, json.loads(params))
        stop()
asyncio.run(run())
"""


@pytest.fixture
def socket_path(private_test_dir):
    return private_test_dir / "client.sock"


def killed_at(socket_path, step, method, params):
    """Kill a Client at one step and return a Server with the state it had then."""
    paths = [str(Path(__file__).parent), *(path for path in sys.path if path)]
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(socket_path), step, method, json.dumps(params)],
        stdout=subprocess.PIPE, text=True,
        env=minimal_env({"PYTHONPATH": os.pathsep.join(paths)}),
    )
    try:
        state = json.loads(child.stdout.readline())
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
    server = Server()
    for name, value in state.items():
        setattr(server, name, value)
    return server


@pytest.mark.parametrize(
    "step, attempts",
    [("dispatched", 2), ("committed", 2), ("received", 1), ("returned", 1)],
)
def test_killed_client_sends_a_keyed_command_once(socket_path, step, attempts):
    params = {"room_id": ROOM, "client_message_id": "send-1", "text": "Private draft"}
    server = killed_at(socket_path, step, "send_message", params)

    async def retry():
        with open_room_store(socket_path) as store:
            # A command that may have been sent is never resent on its own.
            assert store.reconnect_queue(SCOPE, 10) == []
            assert await send(server.client(store)) == server.messages[0]

    asyncio.run(retry())
    assert len(server.messages) == 1
    assert len(server.attempts) == attempts
    assert len({body["operation_id"] for body in server.attempts}) == 1


@pytest.mark.parametrize("step, operations", [("received", 1), ("returned", 2)])
def test_killed_client_repeats_an_unkeyed_command_only_after_its_result(
    socket_path, step, operations
):
    params = {"room_id": ROOM, "version": 5}
    server = killed_at(socket_path, step, "ack_board", params)

    async def repeat():
        with open_room_store(socket_path) as store:
            await server.client(store).execute(Binding(), "ack_board", params)

    asyncio.run(repeat())
    assert len({body["operation_id"] for body in server.attempts}) == operations


def test_a_new_command_and_its_dispatch_marker_share_a_commit(socket_path):
    async def scenario():
        server = Server()
        with open_room_store(socket_path) as store:
            statements = []
            store._db.set_trace_callback(statements.append)
            await send(server.client(store))
            writes = [s.split()[0] for s in statements if s.split()[0] in ("INSERT", "UPDATE")]
            changed = store._db.execute(
                "SELECT attempts, released FROM room_commands"
            ).fetchall()
        assert writes.count("INSERT") == 1
        # One dispatch, and no release write for a command that has a retry key.
        assert changed == [(1, 0)]
        assert sum(s == "COMMIT" for s in statements) == 3  # The last one changes no row.

    asyncio.run(scenario())


def test_only_a_command_recorded_by_this_call_skips_the_dispatch_marker(tmp_path, monkeypatch):
    async def scenario():
        server = Server()
        with open_room_store(tmp_path / "client.sock") as store:
            marked = []
            mark = store.mark_command_dispatch

            def recorded(command, **kwargs):
                marked.append(command.operation_id)
                return mark(command, **kwargs)

            monkeypatch.setattr(store, "mark_command_dispatch", recorded)
            client = server.client(store)
            server.fail_after_commit = True
            with pytest.raises(ClientError):
                await send(client)
            assert marked == []
            await send(client)
            operation = server.attempts[0]["operation_id"]
            assert marked == [operation]
            assert store._db.execute(
                "SELECT operation_id, attempts FROM room_commands"
            ).fetchall() == [(operation, 2)]
            # The stored receipt answers from here, with nothing sent or marked.
            await send(client)
            assert marked == [operation]
        assert len(server.attempts) == 2

    asyncio.run(scenario())
