"""Creating a hidden room through the durable command (room-visibility.md#callers).

A Client in service creates rooms with the stored ``create_room`` command. These tests
use the real store and command submission behind the real coordinator; only the Server is
recorded.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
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
        self.late = None  # an event to wait for before the next refusal is answered
        self.waiting = asyncio.Event()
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
        rooms = {self.room_id(operation): created for operation, created in self.rooms.items()}
        room_id = path.split("/")[2] if verb == "GET" else None
        if room_id in rooms and path.endswith("/membership-state"):
            return {
                "server_generation": "g1", "member_id": MEMBER, "room_id": room_id,
                "membership_id": MEMBERSHIP, "membership_revision": 1,
            }
        if room_id in rooms:
            created = rooms[room_id]
            hidden = "visible_to" in created
            return {
                "room_id": room_id, "name": created["name"], "history_policy": "since_joining", "rules": "r",
                **({"visible_to_enabled": True, "visible_to": ["alice", *created["visible_to"]]} if hidden else {}),
            }
        if (verb, path) != ("POST", "/room-commands"):
            self.direct.append((verb, path, body))
            return {"room_id": ROOM, "name": body["name"]}
        self.sent.append(body)
        failure, self.failure = self.failure, None
        if failure is None and not self.offers and "visible_to" in body["parameters"] and (
            body["operation_id"] not in self.rooms
        ):
            # The receipt comes first, then the request is refused as an unknown field is.
            if self.late is not None:
                late, self.late = self.late, None
                self.waiting.set()
                await late.wait()
            raise ClientError("invalid_request", "The request is invalid.")
        if failure is None or self.commit_first:
            self.rooms[body["operation_id"]] = body["parameters"]
        if failure is not None:
            raise ClientError(failure, "lost")
        return {
            "operation_id": body["operation_id"], "server_generation": "g1",
            "receipt": {
                "kind": "create_room", "room_id": self.room_id(body["operation_id"]), "membership_id": MEMBERSHIP,
            },
        }

    def room_id(self, operation_id):
        """ROOM for the first room, and another ID for each later one."""
        return f"00000000-0000-4000-8000-{3 + list(self.rooms).index(operation_id):012}"


@asynccontextmanager
async def running(tmp_path, server=None):
    """A Client on the store in ``tmp_path``. Several can run there, each like a process of its own."""
    config = SimpleNamespace(
        server_url="http://127.0.0.1", account_token=None, enrollment_key=None, secure_private=True,
        bindings=(Binding("key-a", "token-a", *IDENTITY),), installs=(), socket_path=tmp_path / "c.sock",
    )
    server = server or Server()
    with open_store(config.socket_path) as notices, open_room_store(config.socket_path) as store:
        client = build_coordinator(config, server, notices, None, None, {})
        commands = RoomCommands(store, server.request, client.binding_current)
        client.set_room_commands(commands)

        async def create(**params):
            return await client.execute("key-a", "create_room", params)

        async def reconnect():
            await commands.retry_pending(client.bindings.binding_snapshot(client._sessions[IDENTITY]))

        yield SimpleNamespace(
            client=client, server=server, commands=commands, create=create, reconnect=reconnect
        )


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


def lost(app, *, committed):
    """The next command's answer is lost, after or before it took effect.

    ``outcome_unknown`` is what the Client's transport raises for a sent command.
    """
    app.server.failure, app.server.commit_first = "outcome_unknown", committed


async def lose_the_answer(app, *, committed):
    """A hidden room is asked for, the answer is lost, and the Server stops offering them."""
    lost(app, committed=committed)
    assert (await refused(app.create(**HIDDEN))).code == "command_outcome_unknown"
    app.server.offers = False


def operations(app):
    return [body["operation_id"] for body in app.server.sent]


@scenario
async def test_repeating_a_creation_that_took_effect_returns_its_room(app):
    await lose_the_answer(app, committed=True)
    assert (await app.create(**HIDDEN))["room_id"] == ROOM
    assert len(app.server.rooms) == 1 and len(operations(app)) == 2 and len(set(operations(app))) == 1
    # It is settled: the next request is a new one, and is refused without being sent.
    assert (await refused(app.create(**HIDDEN))).code == "unsupported_capability"
    assert len(app.server.sent) == 2


@scenario
async def test_repeating_a_creation_that_never_took_effect_says_so_and_ends_it(app):
    await lose_the_answer(app, committed=False)
    error = await refused(app.create(**HIDDEN))
    assert error.code == "unsupported_capability"
    assert "your earlier request created no room" in error.message
    assert "nothing was sent" not in error.message  # it was
    assert app.server.rooms == {} and len(set(operations(app))) == 1
    # Offered again, the same request is a new command and not the ended one.
    app.server.offers = True
    await app.create(**HIDDEN)
    assert len(app.server.rooms) == 1 and len(set(operations(app))) == 2


@pytest.mark.parametrize("committed", [True, False])
def test_an_ordinary_creation_settles_a_lost_hidden_one_first(tmp_path, committed):
    async def go():
        async with running(tmp_path) as app:
            await lose_the_answer(app, committed=committed)
            await app.reconnect()  # sends only what was never sent
            assert len(app.server.sent) == 1
            # A different hidden room is refused here and settles nothing.
            assert (await refused(app.create(name="Other", visible_to=[]))).code == "unsupported_capability"
            assert len(app.server.sent) == 1

            await app.create(name="Open")
            first, repeated, ordinary = app.server.sent
            assert repeated == first
            assert ordinary["parameters"]["name"] == "Open" and "visible_to" not in ordinary["parameters"]
            assert [room["name"] for room in app.server.rooms.values()] == ["Plan", "Open"][not committed:]
            await app.create(name="Second")  # and nothing holds up the next one
            assert len(app.server.sent) == 4

            if committed:  # the first caller still gets its room, without another request
                found = await app.create(**HIDDEN)
                assert (found["room_id"], found["visible_to"]) == (ROOM, ["alice", "bobby"])
                assert len(app.server.sent) == 4

    asyncio.run(go())


@scenario
async def test_without_a_clear_answer_the_lost_creation_stays_and_nothing_is_created(app):
    await lose_the_answer(app, committed=True)
    lost(app, committed=True)
    assert (await refused(app.create(name="Open"))).code == "command_pending"
    lost(app, committed=True)
    assert (await refused(app.create(**HIDDEN))).code == "command_outcome_unknown"
    assert len(set(operations(app))) == 1 and len(app.server.sent) == 3
    await app.create(name="Open")  # as soon as the Server answers
    assert len(app.server.rooms) == 2


@pytest.mark.parametrize("failure", ["outcome_unknown", "not_sent"])
def test_a_repeated_creation_without_an_answer_is_not_called_uncreated(tmp_path, failure):
    """The first attempt created the room; whatever stops the second one proves nothing."""
    async def go():
        async with running(tmp_path) as app:
            await lose_the_answer(app, committed=True)
            app.server.failure, app.server.commit_first = failure, False
            error = await refused(app.create(**HIDDEN))
            assert error.code == "command_outcome_unknown"
            assert "created no room" not in error.message
            assert (await app.create(**HIDDEN))["room_id"] == ROOM
            assert len(set(operations(app))) == len(app.server.rooms) == 1

    asyncio.run(go())


#: What the Client's transport raises for 401, 403, 404, 409 and 429.
@pytest.mark.parametrize("failure", ["not_registered", "forbidden", "not_found", "conflict", "rate_limited"])
@pytest.mark.parametrize("repeated_by", ["the same request", "an ordinary creation"])
def test_another_refusal_of_the_repeated_creation_proves_nothing_and_blocks_it(tmp_path, failure, repeated_by):
    async def go():
        async with running(tmp_path) as app:
            await lose_the_answer(app, committed=True)
            app.server.failure, app.server.commit_first = failure, False
            if repeated_by == "the same request":
                error = await refused(app.create(**HIDDEN))
                assert error.code == "command_outcome_unknown"
                assert "created no room" not in error.message
            await app.create(name="Open")
            assert (await refused(app.create(**HIDDEN))).code == "command_outcome_unknown"
            assert [body["parameters"]["name"] for body in app.server.sent] == ["Plan", "Plan", "Open"]

    asyncio.run(go())


@scenario
async def test_an_ordinary_creation_waits_while_hidden_rooms_are_offered(app):
    lost(app, committed=True)
    await refused(app.create(**HIDDEN))
    assert (await refused(app.create(name="Open"))).code == "command_pending"
    assert len(app.server.sent) == 1


@pytest.mark.parametrize("answered", [True, False])
def test_a_late_refusal_does_not_undo_what_another_client_created_since(tmp_path, answered):
    async def go():
        async with running(tmp_path) as first, running(tmp_path, first.server) as second:
            server = first.server
            await lose_the_answer(first, committed=False)
            server.late = late = asyncio.Event()
            repeating = asyncio.create_task(refused(first.create(**HIDDEN)))
            await server.waiting.wait()

            server.offers = True  # and the other Client process repeats the same command
            if answered:
                assert (await second.create(**HIDDEN))["room_id"] == ROOM
            else:
                lost(second, committed=True)
                assert (await refused(second.create(**HIDDEN))).code == "command_outcome_unknown"
            late.set()
            error = await repeating
            assert error.code == "command_outcome_unknown"
            assert "created no room" not in error.message

            if not answered:
                assert (await first.create(**HIDDEN))["room_id"] == ROOM
            assert len(set(operations(first))) == len(server.rooms) == 1

    asyncio.run(go())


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


@pytest.mark.parametrize("noticed_by", ["the same request", "an ordinary creation", "reconnection"])
def test_a_creation_another_client_takes_over_is_not_called_unsent(tmp_path, monkeypatch, noticed_by):
    """The other process sends it right after this one claimed it in order to refuse it."""
    async def go():
        async with running(tmp_path) as first, running(tmp_path, first.server) as second:
            server = first.server
            server.failure = "not_sent"
            assert (await refused(first.create(**HIDDEN))).code == "command_not_sent"
            server.sent.clear()
            server.offers = False
            claim = first.commands._store.mark_command_dispatch

            def claimed_then_taken_over(command, **options):
                assert claim(command, **options)
                assert second.commands._store.mark_command_dispatch(replace(command, attempts=1))
                server.rooms[command.operation_id] = command.request["parameters"]
                return True

            with monkeypatch.context() as patch:
                patch.setattr(first.commands._store, "mark_command_dispatch", claimed_then_taken_over)
                if noticed_by == "the same request":
                    error = await refused(first.create(**HIDDEN))
                    assert error.code == "command_outcome_unknown"
                    assert "nothing was sent" not in error.message
                elif noticed_by == "an ordinary creation":
                    assert (await refused(first.create(name="Open"))).code == "command_pending"
                else:
                    await first.reconnect()
            assert server.sent == []
            # The command was not ended: asking again finds the room that the other one created.
            assert (await first.create(**HIDDEN))["room_id"] == ROOM
            assert len(server.rooms) == 1

    asyncio.run(go())


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("params", [HIDDEN, {"name": "Open"}], ids=["hidden", "ordinary"])
def test_a_refusal_of_the_first_attempt_is_out_of_date_once_another_client_sent_it_again(tmp_path, params, answered):
    async def go():
        async with running(tmp_path) as first, running(tmp_path, first.server) as second:
            server, send = first.server, first.commands._request

            async def refused_late(verb, path, *arguments, **options):
                if verb != "POST":
                    return await send(verb, path, *arguments, **options)
                first.commands._request = send
                if answered:
                    await second.create(**params)
                else:
                    lost(second, committed=True)
                    assert (await refused(second.create(**params))).code == "command_outcome_unknown"
                raise ClientError("conflict", "Refused")

            first.commands._request = refused_late
            assert (await refused(first.create(**params))).code == "command_outcome_unknown"
            if not answered:  # it was not ended here: asking again finds the room
                assert (await first.create(**params))["room_id"] == ROOM
            assert len(server.rooms) == len(set(operations(first))) == 1

    asyncio.run(go())


@pytest.mark.parametrize("sent", ["before the reconnection", "while it reads the capabilities"])
def test_reconnection_never_takes_a_creation_that_was_already_sent(tmp_path, sent):
    """Its outcome is unknown. Asking for it again settles it, not the reconnection."""
    async def go():
        async with running(tmp_path) as app:
            if sent == "before the reconnection":
                await lose_the_answer(app, committed=True)
                await app.reconnect()
            else:
                app.server.failure = "not_sent"
                await refused(app.create(**HIDDEN))
                ask, reading, answer = app.commands._capabilities, asyncio.Event(), asyncio.Event()

                async def capabilities(binding):
                    app.commands._capabilities = ask  # only the reconnection waits
                    reading.set()
                    await answer.wait()
                    return await ask(binding)

                app.commands._capabilities = capabilities
                reconnecting = asyncio.create_task(app.reconnect())
                await reading.wait()  # it has already chosen what to send
                app.server.sent.clear()
                await lose_the_answer(app, committed=True)
                answer.set()
                await reconnecting
            assert len(app.server.sent) == 1  # the attempt whose answer was lost
            assert (await app.create(**HIDDEN))["room_id"] == ROOM
            assert len(set(operations(app))) == len(app.server.rooms) == 1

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
