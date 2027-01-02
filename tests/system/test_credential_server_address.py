"""A member credential reaches only the Server address it belongs to (#854).

Everything runs through published entry points. A relay in front of the second
address keeps every byte the Client sent there, so each assertion covers all
requests, streams, headers and bodies of the whole run.
"""

import asyncio
import json
import socket
import sqlite3
import threading
from contextlib import closing, suppress
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.scenarios._binding_handoff import Installation
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import (
    Api,
    Developer,
    Server,
    Workspace,
    allow,
    new_secret,
    tool,
    wait_for,
)
from tests.system.test_rejected_session_member import account_stack


class Relay:
    """Forward one loopback port to a Server and keep what the Client sent."""

    def __init__(self, server):
        self.target = server.port
        self.sent = bytearray()
        self.lose = None  # The start of a request whose answer never arrives.
        self.lost = 0
        self.lock = threading.Lock()  # For what the threads of several connections change.
        self.accepted = {}  # The port of each connection, with the thread that keeps its bytes.
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        with suppress(OSError):
            while True:
                client, (_, port) = self.listener.accept()
                try:
                    server = socket.create_connection(("127.0.0.1", self.target))
                except OSError:
                    server = None  # What the Client sends is kept all the same.
                losing = threading.Event()
                keeper = threading.Thread(
                    target=self._keep, args=(client, server, losing), daemon=True
                )
                keeper.start()
                self.accepted[port] = keeper
                if server is None:
                    client.shutdown(socket.SHUT_WR)
                else:
                    threading.Thread(
                        target=self._answer, args=(server, client, losing), daemon=True
                    ).start()

    def _keep(self, client, server, losing):
        """Read until the Client has closed, also when the Server is gone."""
        stream = bytearray()
        with client, suppress(OSError):
            while data := client.recv(65536):
                with self.lock:
                    self.sent += data
                lose = self.lose  # A test can change it at any time.
                # A request can arrive in pieces. Only what is new counts.
                since = max(0, len(stream) - len(lose or b"") + 1)
                stream += data
                if lose is not None and lose in stream[since:]:
                    losing.set()
                if server is not None:
                    with suppress(OSError):
                        server.sendall(data)
        if server is not None:
            with suppress(OSError):
                server.shutdown(socket.SHUT_WR)

    def _answer(self, server, client, losing):
        with server, suppress(OSError):
            while data := server.recv(65536):
                if losing.is_set():  # The Server has done it by now.
                    with self.lock:
                        self.lost += 1
                    break
                client.sendall(data)
        with suppress(OSError):
            client.shutdown(socket.SHUT_WR)

    def all_sent(self):
        """Everything that was sent here. The Client must have stopped."""
        # Connections are accepted in order, so after this one none is left waiting.
        with socket.create_connection(self.listener.getsockname()) as last:
            port = last.getsockname()[1]
            wait_for(lambda: port in self.accepted, what="the relay to accept every connection")
        for keeper in list(self.accepted.values()):
            keeper.join(allow(20))
            assert not keeper.is_alive(), "a connection of the Client is still open"
        with self.lock:
            return bytes(self.sent)

    def close(self):
        self.listener.close()


@pytest.fixture
def relays():
    opened = []

    def relay(server):
        opened.append(Relay(server))
        return opened[-1]

    yield relay
    for one in opened:
        one.close()


@pytest.fixture
def elsewhere():
    """A folder of its own for the second Server: Windows provisions one for each Server."""
    workspace = Workspace()
    yield workspace
    workspace.close()


def another_server(ws, name):
    """A second, unrelated Server and a signed-in account on it."""
    server, password = Server(ws, {}), new_secret()
    account_cli(server, "create", name, password=password)
    server.start()
    with closing(Api(server.url, trust_env=False)) as api:
        return server, api.call(
            "POST", "/v1/auth/login", json={"username": name, "password": password}
        )["access_token"]


def stored_credentials(client):
    path = client.socket_path.with_name("client.sock.notices.sqlite3")
    with closing(sqlite3.connect(path)) as db:
        return {
            row[0]
            for table in ("sessions", "session_member_bindings", "pending_member_binds")
            for row in db.execute(f"SELECT member_token FROM {table}")
        }


def configure(client, **changes):
    config = json.loads(client.config_path.read_text())
    config.update(changes)
    client.config_path.write_text(json.dumps(config))


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), allow(90)))


def sent_none_of(relay, credentials):
    sent = relay.all_sent()
    assert sent and credentials
    assert not [value for value in credentials if value.encode() in sent]


@pytest.fixture
def raw_relay():
    """A relay to a Server that answers each piece it receives."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        def serve():
            with suppress(OSError):
                while True:
                    threading.Thread(target=answer, args=listener.accept()[:1], daemon=True).start()

        def answer(connection):
            with connection, suppress(OSError):
                while connection.recv(65536):
                    connection.sendall(b"answer")

        threading.Thread(target=serve, daemon=True).start()
        relay = Relay(SimpleNamespace(port=listener.getsockname()[1]))
        yield relay
        relay.close()


def test_a_credential_sent_last_is_seen(raw_relay, monkeypatch):
    """The relay is slow, and the Client has already stopped."""
    address, keep, connect = raw_relay.listener.getsockname(), raw_relay._keep, socket.create_connection
    with connect(address) as first:
        first.sendall(b"harmless")
        assert first.recv(64) == b"answer"

    copy = threading.Event()

    def slow(*args):
        copy.wait()
        keep(*args)

    monkeypatch.setattr(raw_relay, "_keep", slow)
    with connect(address) as last:
        last.sendall(b"the credential")
    assert raw_relay.sent == b"harmless"  # Not copied yet.
    # The check starts first in nearly every run. It has to wait for the copy in all of them.
    release = threading.Timer(0.1, copy.set)
    release.start()
    with pytest.raises(AssertionError, match="the credential"):
        sent_none_of(raw_relay, {"the credential"})


def test_an_answer_is_lost_also_if_the_request_arrives_in_pieces(raw_relay):
    with socket.create_connection(raw_relay.listener.getsockname()) as client:
        client.sendall(b"POST /v1/members HTTP/1.1")  # An earlier one does not count.
        assert client.recv(64) == b"answer"
        raw_relay.lose = b"POST /v1/members "
        for piece in (b"GET /v1/other POST /v1", b"/mem"):
            client.sendall(piece)
            assert client.recv(64) == b"answer"
        client.sendall(b"bers HTTP/1.1")
        assert client.recv(64) == b""
    assert raw_relay.lost == 1


@pytest.mark.parametrize("way", ["edited_in_place", "inherited_directory"])
def test_another_server_never_receives_a_stored_member_credential(ws, elsewhere, relays, way):
    server_a, client, _ = account_stack(ws, "owner854a")
    server_b, token_b = another_server(elsewhere, "owner854b")
    relay = relays(server_b)
    agent, rotated, rejected = (str(uuid4()) for _ in range(3))
    seen = {}

    async def at_server_a():
        async with (
            client.session(thread=agent) as call,
            client.session(thread=rotated) as second,
            client.session(thread=rejected) as third,
        ):
            seen["member"] = (await call("register", name="First", description="Works."))["member_id"]
            seen["room"] = (await call("create_room", name="Room 854"))["room_id"]
            moved = (await second("register", name="Second", description="Rotates."))["member_id"]
            await second("release_binding")
            await second("connect_binding", member_id=moved)
            seen["rotated"] = moved
            await third("register", name="Third", description="Is rejected.")
            await client.owner("wake", client.name, agent, "--room", seen["room"])

    async def reject():
        answer = json.loads(await client.owner("sessions", "reject", client.name, rejected))
        assert answer["server_release"] == "pending"

    async def at_server_b():
        for thread in (agent, rotated):
            async with client.session(thread=thread) as call:
                refusal = await call("list_rooms", error="binding_unbound")
                assert "another Server address" in refusal and "server-moved" in refusal
                assert (await call("binding_status"))["state"] == "unbound"
        async with client.session(thread=rejected) as call:
            await call("list_rooms", error="unauthorized")
        rows = json.loads(await client.owner("sessions"))["sessions"]
        # Still owed to Server A, whatever Server B would answer.
        assert next(r for r in rows if r["session_key"] == rejected)["server_release"] == "pending"

    async def join_server_b():
        async with client.session(thread=agent) as call:
            joined = await call("register", name="At B", description="A new member.")
            assert joined["member_id"] != seen["member"]
            assert (await call("list_rooms"))["rooms"] == []

    async def back_at_server_a():
        for thread, member in ((agent, seen["member"]), (rotated, seen["rotated"])):
            async with client.session(thread=thread) as call:
                status = await call("binding_status")
                assert status["bound_member"]["member_id"] == member
        async with client.session(thread=agent) as call:
            assert [r["room_id"] for r in (await call("list_rooms"))["rooms"]] == [seen["room"]]

    client.start()
    run(at_server_a)
    server_a.stop()  # The release that the rejection owes cannot be made.
    run(reject)
    client.power_off()
    credentials = stored_credentials(client)
    original = client.config_path.read_text()

    if way == "edited_in_place":
        configure(client, server_url=relay.url)
        client.start()
        run(at_server_b)
        client.power_off()
        sent_none_of(relay, credentials)
        configure(client, account_token=token_b)
    else:
        client.config_path.unlink()
        client.config_path.touch(mode=0o600)
        client.config_path.write_text(original)
        configure(client, server_url=relay.url, account_token=token_b)
    client.start()
    run(at_server_b)
    run(join_server_b)
    client.power_off()
    client.start()  # The session's new credential survives a restart.
    run(join_server_b)
    client.power_off()
    sent_none_of(relay, credentials)
    assert token_b.encode() in relay.all_sent()

    server_a.start()
    client.config_path.write_text(original)
    client.start()
    run(back_at_server_a)
    client.power_off()


def test_the_owner_keeps_the_members_of_a_server_that_moved(ws, relays):
    server, client, _ = account_stack(ws, "owner854m")
    relay = relays(server)
    agent = str(uuid4())
    seen = {}

    async def first():
        async with client.session(thread=agent) as call:
            seen["member"] = (await call("register", name="First", description="Works."))["member_id"]
            seen["room"] = (await call("create_room", name="Room 854"))["room_id"]
        await client.owner("wake", client.name, agent, "--room", seen["room"])

    async def withheld():
        async with client.session(thread=agent) as call:
            await call("list_rooms", error="binding_unbound")
            # The Server still holds the session's earlier credential.
            refusal = await call("register", name="Again", description="Again.", error="conflict")
            assert "server-moved" in refusal
            await call("connect_binding", member_id=seen["member"], error="conflict")
            assert "server-moved" in await call("list_rooms", error="binding_unbound")
        row = json.loads(await client.owner("sessions"))["sessions"][0]
        assert row["withheld"] == {
            "reason": "other_server_address", "belongs_to": [server.url],
        }

    async def move():
        listed = json.loads(await client.owner("server-moved"))
        assert listed == {"server": relay.url, "other_addresses": [
            {"address": server.url, "label": server.url},
        ]}
        assert json.loads(await client.owner("server-moved", "--from", server.url + "/")) == {
            "server": relay.url, "from": server.url, "sessions": 1,
        }

    async def same_member():
        async with client.session(thread=agent) as call:
            assert (await call("binding_status"))["bound_member"]["member_id"] == seen["member"]
            assert [r["room_id"] for r in (await call("list_rooms"))["rooms"]] == [seen["room"]]
        rows = json.loads(await client.owner("sessions"))["sessions"]
        assert rows[0]["wake"]["rooms"] == [seen["room"]]

    client.start()
    run(first)
    client.power_off()
    credentials = stored_credentials(client)
    configure(client, server_url=relay.url)
    client.start()
    run(withheld)
    assert "1 agent session(s) hold a credential for another Server address" in client.proc.text()
    client.power_off()
    sent_none_of(relay, credentials)

    run(move)
    client.start()
    run(same_member)
    client.power_off()
    configure(client, server_url=server.url)
    client.start()
    run(same_member)
    client.power_off()


@pytest.mark.parametrize("released", [False, True])
def test_a_move_keeps_a_member_that_joined_at_the_new_address(ws, relays, released):
    """The earlier credential holds no member, so the newer one is the only way back."""
    server, client, _ = account_stack(ws, "owner854n")
    relay = relays(server)
    agent, other = str(uuid4()), str(uuid4())
    seen = {}

    async def first():
        async with client.session(thread=other) as call:
            await call("register", name="Other", description="Works.")
        async with client.session(thread=agent) as call:
            if released:
                await call("register", name="First", description="Is released.")
                await call("release_binding")
            else:
                await call("list_rooms", error="not_registered")

    async def join():
        async with client.session(thread=agent) as call:
            joined = await call("register", name="Joined", description="At the new address.")
            seen["member"] = joined["member_id"]

    async def move():
        moved = json.loads(await client.owner("server-moved", "--from", server.url))
        assert moved["sessions"] == 1  # Only the other session.

    async def works():
        async with client.session(thread=agent) as call:
            assert (await call("binding_status"))["bound_member"]["member_id"] == seen["member"]
            assert (await call("list_rooms"))["rooms"] == []
        async with client.session(thread=other) as call:
            assert (await call("list_rooms"))["rooms"] == []

    client.start()
    run(first)
    client.power_off()
    configure(client, server_url=relay.url)
    client.start()
    run(join)
    client.power_off()
    run(move)
    client.start()
    run(works)
    client.power_off()


def test_a_connection_without_an_answer_completes_after_a_move(ws, relays):
    """The Server took the connection, whose credential is not the session's earlier one."""
    server, client, _ = account_stack(ws, "owner854u")
    old, new = relays(server), relays(server)
    agent = str(uuid4())
    seen = {}

    async def lose_the_answer():
        async with client.session(thread=agent) as call:
            seen["member"] = (await call("register", name="First", description="Works."))["member_id"]
            seen["before"] = stored_credentials(client)
            await call("release_binding")
            old.lose = b" /v1/members/"  # The connection, and every question about it.
            with pytest.raises(AssertionError):
                await call("connect_binding", member_id=seen["member"])
        assert old.lost

    async def move():
        moved = json.loads(await client.owner("server-moved", "--from", old.url))
        assert moved["sessions"] == 1

    async def completes():
        async with client.session(thread=agent) as call:
            await call("connect_binding", member_id=seen["member"])
            assert (await call("list_rooms"))["rooms"] == []
            assert (await call("binding_status"))["bound_member"]["member_id"] == seen["member"]

    configure(client, server_url=old.url)
    client.start()
    run(lose_the_answer)
    client.power_off()
    (candidate,) = stored_credentials(client) - seen["before"]
    with closing(sqlite3.connect(server.db)) as db:
        bound = "SELECT bound, binding_epoch FROM member_bindings WHERE member_id = ?"
        before = db.execute(bound, (seen["member"],)).fetchone()
    assert before[0] == 1  # Only the answer was lost.
    configure(client, server_url=new.url)
    run(move)
    client.start()
    run(completes)
    client.power_off()
    assert candidate.encode() in new.all_sent()
    assert stored_credentials(client) == seen["before"] | {candidate}
    with closing(sqlite3.connect(server.db)) as db:
        assert db.execute(bound, (seen["member"],)).fetchone() == before


@pytest.mark.parametrize("lost_at", ["new_address", "old_address"])
def test_a_registration_without_an_answer_is_never_cut_off_by_a_move(ws, relays, lost_at):
    """The Server took a registration, and only the credential in the store shows it."""
    server, client, _ = account_stack(ws, "owner854l")
    old, new = relays(server), relays(server)
    lossy = new if lost_at == "new_address" else old
    agent, other = str(uuid4()), str(uuid4())
    description = {"name": "Joined", "description": "Its answer is lost."}

    async def lose_the_answer():
        async with client.session(thread=other) as call:
            await call("register", name="Other", description="Works.")
        async with client.session(thread=agent) as call:
            lossy.lose = b"POST /v1/members "
            with pytest.raises(AssertionError):
                await call("register", **description)
            lossy.lose = None
        assert lossy.lost

    async def visit():
        async with client.session(thread=other) as call:
            await call("register", name="Other", description="Works.")
        async with client.session(thread=agent) as call:
            await call("list_rooms", error="not_registered")

    async def refused():
        async with client.session(thread=agent) as call:
            assert "server-moved" in await call("register", **description, error="conflict")

    async def move():
        await client.owner("server-moved", "--from", old.url)

    async def works():
        async with client.session(thread=agent) as call:
            await call("register", **description)
            assert (await call("list_rooms"))["rooms"] == []

    configure(client, server_url=old.url)
    client.start()
    run(visit if lost_at == "new_address" else lose_the_answer)
    client.power_off()
    configure(client, server_url=new.url)
    client.start()
    if lost_at == "new_address":
        async def join():
            async with client.session(thread=agent) as call:
                new.lose = b"POST /v1/members "
                with pytest.raises(AssertionError):
                    await call("register", **description)
                new.lose = None
            assert new.lost
        run(join)
    else:
        run(refused)
    client.power_off()
    run(move)
    client.start()
    run(works)
    client.power_off()


def test_the_owner_frees_a_place_and_the_member_keeps_what_it_had(ws, relays):
    """The way back for one session, also when the answer to the release was lost."""
    server, client, _ = account_stack(ws, "owner854f")
    relay = relays(server)
    agent, other = str(uuid4()), str(uuid4())
    seen = {}
    release = "sessions", "release", client.name, agent

    async def first():
        async with (
            client.session(thread=agent) as call, client.session(thread=other) as peer,
        ):
            seen["member"] = (await call("register", name="First", description="Works."))["member_id"]
            seen["room"] = (await call("create_room", name="Room 854"))["room_id"]
            await peer("register", name="Other", description="Works.")
            await peer("join_room", room_id=seen["room"])
            for each in (call, peer):
                board = await each("get_board", room_id=seen["room"])
                await each("ack_board", room_id=seen["room"], version=board["version"])

    async def freed():
        async with (
            client.session(thread=agent) as call, client.session(thread=other) as peer,
        ):
            refusal = await call("register", name="Again", description="Again.", error="conflict")
            assert f"release {client.name} {agent}" in refusal
            relay.lose = f"POST /v1/account/members/{seen['member']}/release ".encode()
            with pytest.raises(AssertionError):
                await client.owner(*release)
            relay.lose = None
            assert relay.lost
            # The Server has done it. The same command again finishes the Client's part.
            assert json.loads(await client.owner(*release)) == {
                "member_id": None, "released": False,
            }
            await client.owner("sessions", "release", client.name, other)
            members = (await peer("binding_status"))["account_members"]
            assert {row["name"]: row["bound"] for row in members} == {"First": False, "Other": False}
            peer_id = next(row["member_id"] for row in members if row["name"] == "Other")
            await peer("connect_binding", member_id=peer_id)
            await peer(
                "send_message", room_id=seen["room"], client_message_id="while-away",
                text="Read this", mention_member_id=seen["member"],
            )
            await call("connect_binding", member_id=seen["member"])
            assert [r["room_id"] for r in (await call("list_rooms"))["rooms"]] == [seen["room"]]
            assert (await call("binding_status"))["bound_member"]["member_id"] == seen["member"]
            deadline = asyncio.get_running_loop().time() + allow(20)
            while len(unread := (await call("notifications"))["notifications"]) < 2:
                assert asyncio.get_running_loop().time() < deadline, f"only {unread} is left"
                await asyncio.sleep(0.1)
            # One that the Client had stored under the earlier address, and one from meanwhile.
            assert unread[0]["kind"] == "member_joined" and unread[1]["message_id"] == 1

    client.start()
    run(first)
    client.power_off()
    credentials = stored_credentials(client)
    configure(client, server_url=relay.url)
    client.start()
    run(freed)
    client.power_off()
    sent_none_of(relay, credentials)


def account_token(server, name):
    password = new_secret()
    account_cli(server, "create", name, password=password)
    with closing(Api(server.url, trust_env=False)) as api:
        return api.call(
            "POST", "/v1/auth/login", json={"username": name, "password": password}
        )["access_token"]


async def let_in(client, agent):
    """A chat of a Client that only has the old shared key waits for its owner."""
    async with client.session(thread=agent) as call:
        await call("list_rooms", error="session_pending")
    await client.owner("sessions", "approve", client.name, agent)
    async with client.session(thread=agent) as call:
        await call("list_rooms", error="not_registered")


@pytest.mark.parametrize("registered_with", ["enrollment_key", "account"])
def test_another_account_cannot_cut_a_working_agent_off(ws, registered_with):
    key = new_secret()
    server = Server(ws, {"legacy": key}).start()
    first, second = (account_token(server, f"owner854{name}") for name in ("x", "y"))
    client = Installation(ws, "codex-one", server, first, codex_mode="fallback")
    agent, seen = str(uuid4()), {}
    release = "sessions", "release", client.name, agent

    def sign_in(credential):
        config = json.loads(client.config_path.read_text())
        for name in ("account_token", "enrollment_key"):
            config.pop(name, None)
        config["enrollment_key" if credential == key else "account_token"] = credential
        client.config_path.write_text(json.dumps(config))

    async def register():
        if registered_with == "enrollment_key":
            await let_in(client, agent)
        async with client.session(thread=agent) as call:
            seen["member"] = (await call("register", name="First", description="Works."))["member_id"]
            seen["room"] = (await call("create_room", name="Room 854"))["room_id"]

    async def works():
        async with client.session(thread=agent) as call:
            assert [r["room_id"] for r in (await call("list_rooms"))["rooms"]] == [seen["room"]]

    async def refused():
        await works()
        with pytest.raises(AssertionError) as failure:
            await client.owner(*release)
        message = str(failure.value)
        assert "Nothing was changed" in message and "another account" in message
        assert seen["member"] not in message and "legacy" not in message
        await works()

    async def released():
        assert json.loads(await client.owner(*release))["member_id"] == seen["member"]
        async with client.session(thread=agent) as call:
            await call("connect_binding", member_id=seen["member"])
        await works()

    owner = key if registered_with == "enrollment_key" else first
    sign_in(owner)
    client.start()
    run(register)
    client.power_off()
    sign_in(second)
    client.start()
    run(refused)
    client.power_off()
    sign_in(owner)
    client.start()
    run(works if owner == key else released)
    client.power_off()


@pytest.mark.parametrize("first_call", ["register", "connect_binding"])
def test_a_member_retired_while_its_session_is_withheld_is_archived(ws, relays, first_call):
    server, client, token = account_stack(ws, "owner854r")
    relay = relays(server)
    agent, other = str(uuid4()), str(uuid4())
    seen = {}

    async def first():
        for thread, name in ((agent, "First"), (other, "Other")):
            async with client.session(thread=thread) as call:
                seen[name] = (await call("register", name=name, description="Works."))["member_id"]
                if name == "Other":
                    await call("release_binding")

    async def archived():
        assert json.loads(await client.owner("sessions", "release", client.name, agent)) == {
            "member_id": None, "released": False,
        }
        arguments = {
            "register": {"name": "Again", "description": "Again."},
            "connect_binding": {"member_id": seen["Other"]},
        }[first_call]
        async with client.session(thread=agent) as call:
            assert "open a new chat" in await call(first_call, **arguments, error="member_retired")
            await call("list_rooms", error="member_retired")

    async def after_a_restart():
        async with client.session(thread=agent) as call:
            await call("list_rooms", error="member_retired")
        async with client.session(thread=str(uuid4())) as call:
            await call("connect_binding", member_id=seen["Other"])
            assert (await call("list_rooms"))["rooms"] == []

    client.start()
    run(first)
    client.power_off()
    credentials = stored_credentials(client)
    with closing(Api(server.url, trust_env=False)) as api:
        api.call("POST", f"/v1/members/{seen['First']}/retire", token)
    configure(client, server_url=relay.url)
    client.start()
    run(archived)
    client.power_off()
    client.start()
    run(after_a_restart)
    client.power_off()
    sent_none_of(relay, credentials)


@pytest.mark.parametrize("pinned", [None, 0], ids=["from_before_pins", "unpinned"])
def test_a_binding_of_another_account_that_nobody_pinned_still_answers(ws, relays, pinned):
    """The Server refuses this account's request to pin it, not the credential."""
    server = Server(ws, {}).start()
    first, second = (account_token(server, f"owner854{name}") for name in ("p", "q"))
    relay = relays(server)
    client = Developer(ws, "static", server, credentials=False)
    configure(client, server_url=relay.url, account_token=first)
    binding = client.bindings[0]
    place = {name: binding[name] for name in ("harness_instance_id", "session_key", "member_token")}

    def stored():
        with closing(sqlite3.connect(server.db)) as db:
            return db.execute(
                "SELECT binding_pinned, bound, binding_epoch, owner_id FROM member_bindings "
                "JOIN members USING (member_id) WHERE member_id = ?", (member,),
            ).fetchone()

    with closing(Api(server.url, trust_env=False)) as api:
        member = api.call("POST", "/v1/members", second, json={
            "name": "Theirs", "description": "Works.", **place,
        })["member_id"]
        server.stop()
        with closing(sqlite3.connect(server.db)) as db, db:
            db.execute(
                "UPDATE member_bindings SET binding_pinned = ? WHERE member_id = ?",
                (pinned, member),
            )
        server.start()
        before = stored()
        assert before[0] == pinned

        async def answers():
            async with client.agent() as agent:
                for _ in range(3):
                    status = await tool(agent, "binding_status")
                    assert status["state"] == "bound"
                    assert status["bound_member"]["member_id"] == member
                    assert member not in {m["member_id"] for m in status["account_members"]}
                    assert (await tool(agent, "list_rooms"))["rooms"] == []

        client.start()  # On Windows this waits for the status to answer.
        run(answers)
        assert client.proc.text().count("works with a member of another account") == 1
        client.stop()
        assert b"POST /v1/members " not in relay.all_sent()  # The Server says whose member it is.
        # Nothing was pinned or moved, and the signed-in account has no say over the member.
        assert stored() == before
        other = {**place, "session_key": "another", "member_token": new_secret(), "force": True}
        api.call("POST", f"/v1/members/{member}/bind", first, "not_found", json=other)
        api.call("POST", f"/v1/account/members/{member}/release", first, "not_found", json={
            "binding_epoch": before[2], "owner_override": True,
        })
        api.call("POST", "/v1/members/me/release", first, "unauthorized", json={
            "member_token": binding["member_token"],
        })
        assert stored() == before

    configure(client, account_token=second)  # The member's own account records it.
    client.start()
    run(lambda: own_account(client))
    client.stop()
    assert stored()[0] == 1


async def own_account(client):
    async with client.agent() as agent:
        assert (await tool(agent, "binding_status"))["state"] == "bound"


@pytest.mark.parametrize("tried", ["release", "register"])
def test_a_member_of_the_enrollment_key_comes_back_with_its_moved_server(ws, relays, tried):
    key = new_secret()
    server = Server(ws, {"legacy": key}).start()
    account = account_token(server, "owner854k")
    relay = relays(server)
    client = Installation(ws, "codex-one", server, account, codex_mode="fallback")
    config = json.loads(client.config_path.read_text())
    agent, seen = str(uuid4()), {}

    def sign_in(address, **credential):
        rest = {k: v for k, v in config.items() if k != "account_token"}
        client.config_path.write_text(json.dumps({**rest, "server_url": address, **credential}))

    async def register():
        await let_in(client, agent)
        async with client.session(thread=agent) as call:
            seen["member"] = (await call("register", name="First", description="Works."))["member_id"]

    async def attempt():
        if tried == "release":
            answer = await client.owner("sessions", "release", client.name, agent)
            assert json.loads(answer)["released"] is False
        else:
            async with client.session(thread=agent) as call:
                await call("register", name="Again", description="Again.", error="conflict")

    async def works():
        async with client.session(thread=agent) as call:
            assert (await call("binding_status"))["bound_member"]["member_id"] == seen["member"]

    sign_in(server.url, enrollment_key=key)
    client.start()
    run(register)
    client.power_off()
    sign_in(relay.url, **({"account_token": account} if tried == "release" else {"enrollment_key": key}))
    client.start()
    run(attempt)
    client.power_off()
    sign_in(relay.url, enrollment_key=key)
    moved = asyncio.run(client.owner("server-moved", "--from", server.url))
    assert json.loads(moved)["sessions"] == 1
    client.start()
    run(works)
    client.power_off()
