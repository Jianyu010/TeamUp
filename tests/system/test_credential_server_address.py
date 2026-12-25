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
from uuid import uuid4

import pytest

from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import Api, Server, allow, new_secret, wait_for
from tests.system.test_rejected_session_member import account_stack


class Relay:
    """Forward one loopback port to a Server and keep what the Client sent."""

    def __init__(self, server):
        self.target = server.port
        self.sent = bytearray()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        with suppress(OSError):
            while True:
                client, _ = self.listener.accept()
                try:
                    server = socket.create_connection(("127.0.0.1", self.target))
                except OSError:
                    client.close()
                    continue
                for source, sink, kept in ((client, server, self.sent), (server, client, None)):
                    threading.Thread(target=self._copy, args=(source, sink, kept), daemon=True).start()

    @staticmethod
    def _copy(source, sink, kept):
        with suppress(OSError):
            while data := source.recv(65536):
                if kept is not None:
                    kept += data
                sink.sendall(data)
        for end in (source, sink):
            with suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)
        source.close()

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


def another_server(ws, name):
    """A second, unrelated Server and a signed-in account on it."""
    server, password = Server(ws, {}, db=ws.path("other.db")), new_secret()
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
    wait_for(lambda: relay.sent, what="a request from the Client")
    assert credentials
    assert not [value for value in credentials if value.encode() in relay.sent]


@pytest.mark.parametrize("way", ["edited_in_place", "inherited_directory"])
def test_another_server_never_receives_a_stored_member_credential(ws, relays, way):
    server_a, client, _ = account_stack(ws, "owner854a")
    server_b, token_b = another_server(ws, "owner854b")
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
    assert token_b.encode() in relay.sent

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
        ], "set_aside": []}
        assert json.loads(await client.owner("server-moved", "--from", server.url + "/")) == {
            "server": relay.url, "from": server.url, "sessions": 1, "set_aside": 1,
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
        assert (moved["sessions"], moved["set_aside"]) == (1, 0)  # Only the other session.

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
