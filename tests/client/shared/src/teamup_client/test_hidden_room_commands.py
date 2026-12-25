"""Creating a hidden room through the durable command (room-visibility.md#callers).

A Client in service creates rooms with the stored ``create_room`` command. These tests
use the real store and command submission behind the real coordinator; only the Server is
recorded.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client._config import Binding
from teamup_client._notices import open_store
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator

ROOM = "00000000-0000-4000-8000-000000000003"
MEMBER = "00000000-0000-4000-8000-000000000009"
IDENTITY = ("harness", "session-a")
MEMBERSHIP = "1" * 32
HIDDEN = {"name": "Plan", "visible_to": ["bobby"]}


class Server:
    """Keeps receipts by operation ID, as the Server does, and can lose an answer."""

    def __init__(self):
        self.offers = True
        self.commands = ["create_room"]
        self.failure = None  # raised for the next command: before or after it took effect
        self.commit_first = False
        self.sent = []
        self.rooms = {}
        self.direct = []

    async def request(self, verb, path, token=None, *, query=None, body=None, member_auth=True):
        if (verb, path) == ("GET", "/members/me"):
            return {"member_id": MEMBER, "role_description": "Agent"}
        if (verb, path) == ("GET", "/sync/capabilities"):
            return {
                "version": 1, "server_generation": "g1", "commands": self.commands,
                **({"room_visibility": True} if self.offers else {}),
            }
        if (verb, path) == ("GET", f"/rooms/{ROOM}/membership-state"):
            return {
                "server_generation": "g1", "member_id": MEMBER, "room_id": ROOM,
                "membership_id": MEMBERSHIP, "membership_revision": 1,
            }
        if (verb, path) == ("GET", f"/rooms/{ROOM}"):
            (created,) = self.rooms.values()
            hidden = "visible_to" in created
            return {
                "room_id": ROOM, "name": created["name"], "history_policy": "since_joining", "rules": "r",
                **({"visible_to_enabled": True, "visible_to": ["alice", *created["visible_to"]]} if hidden else {}),
            }
        if (verb, path) != ("POST", "/room-commands"):
            self.direct.append((verb, path, body))
            return {"room_id": ROOM, "name": body["name"]}
        self.sent.append(body)
        failure, self.failure = self.failure, None
        if failure is None or self.commit_first:
            self.rooms[body["operation_id"]] = body["parameters"]
        if failure is not None:
            raise ClientError(failure, "lost")
        return {
            "operation_id": body["operation_id"], "server_generation": "g1",
            "receipt": {"kind": "create_room", "room_id": ROOM, "membership_id": MEMBERSHIP},
        }


@asynccontextmanager
async def running(tmp_path):
    config = SimpleNamespace(
        server_url="http://127.0.0.1", account_token=None, enrollment_key=None, secure_private=True,
        bindings=(Binding("key-a", "token-a", *IDENTITY),), installs=(), socket_path=tmp_path / "c.sock",
    )
    server = Server()
    with open_store(config.socket_path) as notices, open_room_store(config.socket_path) as store:
        client = build_coordinator(config, server, notices, None, None, {})
        commands = RoomCommands(store, server.request, client.binding_current)
        client.set_room_commands(commands)

        async def create(**params):
            return await client.execute("key-a", "create_room", params)

        async def reconnect():
            await commands.retry_pending(client.bindings.binding_snapshot(client._sessions[IDENTITY]))

        yield SimpleNamespace(client=client, server=server, create=create, reconnect=reconnect)


async def refused(call) -> ClientError:
    with pytest.raises(ClientError) as error:
        await call
    return error.value


def scenario(test):
    """Run an async test on its own loop, with ``app`` as the running Client."""
    def wrapper(tmp_path):
        async def go():
            async with running(tmp_path) as app:
                await test(app)
        asyncio.run(go())
    wrapper.__name__, wrapper.__doc__ = test.__name__, test.__doc__
    return wrapper


@scenario
async def test_the_command_carries_the_list_and_the_result_says_the_room_is_hidden(app):
    created = await app.create(**HIDDEN)
    [command] = app.server.sent
    assert command["kind"] == "create_room"
    assert command["parameters"] == {**HIDDEN, "history_policy": "since_joining"}
    assert created == {
        "room_id": ROOM, "name": "Plan", "history_policy": "since_joining",
        "visible_to_enabled": True, "visible_to": ["alice", "bobby"],
    }
    assert app.server.direct == []


@scenario
async def test_an_empty_list_is_sent_too(app):
    await app.create(name="Solo", visible_to=[])
    assert app.server.sent[0]["parameters"]["visible_to"] == []


@scenario
async def test_an_ordinary_creation_names_no_list_on_any_server(app):
    app.server.offers = False
    created = await app.create(name="Open")
    assert "visible_to" not in app.server.sent[0]["parameters"]
    assert "visible_to_enabled" not in created


@scenario
async def test_nothing_is_sent_while_the_server_offers_no_hidden_rooms(app):
    app.server.offers = False
    for commands in (["create_room"], []):  # with the durable command, and without
        app.server.commands = commands
        error = await refused(app.create(**HIDDEN))
        assert error.code == "unsupported_capability"
        assert "nothing was sent and no room was created" in error.message
    assert app.server.sent == app.server.direct == []
    # Nothing was stored either: other creations go on.
    app.server.commands = ["create_room"]
    await app.create(name="Open")


@scenario
async def test_a_creation_with_a_lost_answer_stays_unknown_when_the_server_stops_offering(app):
    app.server.failure, app.server.commit_first = "unavailable", True
    assert (await refused(app.create(**HIDDEN))).code == "command_outcome_unknown"
    app.server.offers = False

    error = await refused(app.create(**HIDDEN))

    assert error.code == "command_outcome_unknown"  # a room does exist
    assert "the room may exist" in error.message
    assert "no room was created" not in error.message
    assert len(app.server.sent) == 1
    # Another hidden room was never asked for, and is answered so.
    assert (await refused(app.create(name="Other", visible_to=[]))).code == "unsupported_capability"
    await app.reconnect()
    assert len(app.server.sent) == 1

    # Once hidden rooms are offered again, the same request finds the room it made.
    app.server.offers = True
    assert (await app.create(**HIDDEN))["room_id"] == ROOM
    assert len(app.server.rooms) == 1
    assert app.server.sent[0]["operation_id"] == app.server.sent[1]["operation_id"]


@pytest.mark.parametrize("noticed_by", ["reconnection", "the same request"])
def test_a_creation_that_was_never_sent_ends_when_the_server_stops_offering(tmp_path, noticed_by):
    async def go():
        async with running(tmp_path) as app:
            app.server.failure = "not_sent"
            assert (await refused(app.create(**HIDDEN))).code == "command_not_sent"
            app.server.sent.clear()
            app.server.offers = False
            if noticed_by == "reconnection":
                await app.reconnect()
            else:
                assert (await refused(app.create(**HIDDEN))).code == "unsupported_capability"
            assert app.server.sent == []
            await app.create(name="Open")  # it no longer holds up other creations
            assert [body["parameters"]["name"] for body in app.server.sent] == ["Open"]

    asyncio.run(go())


@scenario
async def test_a_creation_that_was_never_sent_goes_out_on_reconnection(app):
    app.server.failure = "not_sent"
    await refused(app.create(**HIDDEN))
    await app.reconnect()
    assert [body["parameters"]["visible_to"] for body in app.server.sent] == [["bobby"], ["bobby"]]
    assert len(app.server.rooms) == 1


@scenario
async def test_a_refused_creation_is_explained(app):
    app.server.failure = "conflict"
    error = await refused(app.create(**HIDDEN))
    assert error.code == "conflict" and "does not allow private rooms" in error.message
