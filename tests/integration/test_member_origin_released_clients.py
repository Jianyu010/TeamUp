"""The Server's record and its new field with Clients that know neither (#983, step 1).

Contracts: docs/modules/member-origin.md and docs/modules/same-account-orders.md. The Server and the
Client are real. A case about what an older Client can't do runs with the real v0.5.3 only, and every
other case with the Client of this checkout too. Giving a member a kind and marking a message, which
v0.5.3 never does, is done here over HTTP. What the Client of this checkout does itself is in
test_member_origin_approval.py and test_member_origin_rows_and_owner.py.

The Server's own rules are in tests/server/src/teamup_server/test_member_origin.py and
tests/server/src/teamup_server/test_message_chat_marks.py.
"""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from teamup_client._config import owner_key, read_config
from teamup_client.ipc import ClientError, call
from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)

from tests._env import minimal_env, short_socket_dir
from tests._old_release import V0_5_3, client_paths, unpack
from tests._source import CLIENT_PYTHONPATH

ENROLL, PROVISION = "/v1/members", "/v1/account/members"
PROFILE = {"name": "Careful Reader", "description": "Reads."}
STATIC = ("desktop", "test-agent")


@pytest.fixture(scope="module", params=["this checkout", "v0.5.3"])
def sources(request, tmp_path_factory):
    """What goes first on the Client's path: nothing, or the older release."""
    if request.param == "this checkout":
        return []
    return client_paths(unpack(V0_5_3, tmp_path_factory.mktemp("v0.5.3")))


class Device:
    """One Client with its owner and its sessions, and a Server that it reaches directly."""

    def __init__(self, dev, port, sources):
        self.dev, self.port, self.sources = dev, port, sources

    @contextmanager
    def client(self):
        with process("teamup_client.main", "client/shared/src", ["serve", "--config", self.dev.config_path],
                     self.dev.log, home=self.dev.config_path.parent, prepend=self.sources) as child:
            wait_for_start(lambda: client_is_ready(self.dev.socket_path, child), child)
            deadline = time.monotonic() + 15
            while True:  # The socket's file is there a moment before the Client answers on it.
                try:
                    self.owner("server_address")
                    break
                except ClientError as error:
                    assert error.code == "unavailable" and time.monotonic() < deadline, error
                    time.sleep(0.05)
            yield

    @property
    def config(self):
        return json.loads(self.dev.config_path.read_text())

    def configure(self, **fields):
        self.dev.config_path.write_text(json.dumps(self.config | fields))

    def owner(self, method, **params):
        return asyncio.run(call(self.dev.socket_path, owner_key(read_config(self.dev.config_path)), method, params))

    def ask(self, who, method, **params):
        """A call of a session: of the static binding, or of a session with an ID of its own."""
        install, session = who
        key, = (item["binding_key"] for item in [*self.config.get("installs", []), *self.config["bindings"]]
                if item["harness_instance_id"] == install)
        reference = None if who == STATIC else {"kind": "codex", "id": session}
        return asyncio.run(call(self.dev.socket_path, key, method, params, reference))

    def approved(self, install):
        """A new session that the owner has let in."""
        who = install, str(uuid4())
        with pytest.raises(ClientError) as refused:
            self.ask(who, "list_rooms")
        # An older Client asks the owner first. This checkout lets the chat in by itself (joining.md, the rule).
        assert refused.value.code == ("session_pending" if self.sources else "not_registered")
        self.owner("decide_session", harness_instance_id=install, session_key=who[1], state="approved")
        return who

    def command(self, *args, group=("sessions",), env=None):
        """The owner's command, from the same release as the Client."""
        path = os.pathsep.join([*map(str, self.sources), CLIENT_PYTHONPATH])
        return subprocess.run(
            [sys.executable, "-m", "teamup_client.main", *group, "--config", str(self.dev.config_path), *map(str, args)],
            env=minimal_env({"PYTHONPATH": path, **(env or {})}, home=self.dev.config_path.parent),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False,
        )

    # The Server, without a Client

    def http(self, method, path, token, body=None):
        response = httpx.request(method, f"http://127.0.0.1:{self.port}{path}", json=body, timeout=30, trust_env=False,
                                 headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200, response.text
        return response.json()

    def normal_member(self, session, token):
        """As a newer Client enrolls a session of its own."""
        made = self.http("POST", PROVISION, self.config["account_token"], {
            "harness_instance_id": STATIC[0], "session_key": session, "member_token": token,
            "origin": "normal", **PROFILE})
        assert made["origin"] == "normal"
        return made["member_id"]

    def recorded(self, member):
        listed = self.http("GET", f"{PROVISION}?include_origin=true", self.config["account_token"])["members"]
        row, = (row for row in listed if row["member_id"] == member)
        return row["origin"], row["binding_pinned"]

    def room(self, token, *sessions):
        """A room of the member with this token. The sessions join it."""
        room = self.http("POST", "/v1/rooms", token, {"name": "Review"})["room_id"]
        self.confirm(token, room)
        for who in sessions:
            self.ask(who, "join_room", room_id=room)
            self.ask(who, "ack_board", room_id=room, version=self.ask(who, "get_board", room_id=room)["version"])
        return room

    def confirm(self, token, room):
        version = self.http("GET", f"/v1/rooms/{room}/board", token)["version"]
        if version:
            self.http("POST", f"/v1/rooms/{room}/board/ack", token, {"version": version})


@pytest.fixture
def device(sources):
    with short_socket_dir() as root:
        port = available_port()
        dev = Developer(root, "alice", port)
        db = private_data_dir(root) / "server.db"
        seed_accounts(db, dev)
        with process("teamup_server.main", "server/src", ["--db", db, "--port", port], root / "server.log") as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            yield Device(dev, port, sources)


def install(name, **fields):
    return {"harness_instance_id": name, "binding_key": secrets.token_urlsafe(32), **fields}


@pytest.mark.parametrize("sources", ["v0.5.3"], indirect=True)
@pytest.mark.parametrize("way", ["static", "approved", "auto approved"])
def test_a_member_of_such_a_client_is_unknown(device, way):
    device.configure(installs=[install("ordinary", auto_approve=way == "auto approved")])
    with device.client():
        who = {"static": lambda: STATIC, "approved": lambda: device.approved("ordinary"),
               "auto approved": lambda: ("ordinary", str(uuid4()))}[way]()
        member = device.ask(who, "register", **PROFILE)["member_id"]
        assert device.recorded(member)[0] == "unknown"
    with device.client():  # A reconnect gives it no kind either.
        assert device.ask(who, "binding_status")["bound_member"]["member_id"] == member
        assert device.recorded(member)[0] == "unknown"


def static_on_a_normal_member(device):
    """The static binding has the token of a member that is normal. The Server refuses to pin it."""
    binding, = device.config["bindings"]
    return device.normal_member(STATIC[1], binding["member_token"])


def test_a_static_binding_on_a_normal_member_goes_on(device):
    """It works today, so an upgrade of the Server must not stop it."""
    member = static_on_a_normal_member(device)
    peer = secrets.token_urlsafe(32)
    peer_member = device.normal_member("peer", peer)
    room = device.room(peer)
    for start in (1, 2):  # And again after a restart.
        written = device.dev.log.stat().st_size if device.dev.log.exists() else 0
        with device.client():
            assert device.ask(STATIC, "register", **PROFILE)["member_id"] == member
            assert device.ask(STATIC, "binding_status")["state"] == "bound"
            if start == 1:
                device.ask(STATIC, "join_room", room_id=room)
            board = device.ask(STATIC, "get_board", room_id=room)
            device.ask(STATIC, "ack_board", room_id=room, version=board["version"])
            dm = device.ask(STATIC, "open_dm", member_id=peer_member)["dm_id"]
            texts = {"room": f"Room {start}", "dm": f"Private {start}"}
            device.ask(STATIC, "send_message", room_id=room, client_message_id=f"room {start}", text=texts["room"])
            device.ask(STATIC, "send_dm", dm_id=dm, client_message_id=f"dm {start}", text=texts["dm"])
        for place, path in (("room", f"/v1/rooms/{room}/messages"), ("dm", f"/v1/dms/{dm}/messages")):
            row, = (row for row in device.http("GET", path, peer)["messages"] if row["text"] == texts[place])
            assert (row["sender_member_id"], row["same_account"]) == (member, False)
        assert device.recorded(member) == ("normal", False)
        # It took the refusal as "no pin" and says so once, with today's reason.
        log = device.dev.log.read_bytes()[written:].decode(errors="replace")
        assert log.count("works with a member of another account") == 1


@pytest.mark.parametrize("by", ["session", "owner"])
def test_after_a_release_a_session_of_its_own_gets_the_member_back(device, by):
    """The static binding cannot take the member again, and nobody may lose it."""
    member = static_on_a_normal_member(device)
    device.configure(installs=[install("one for each chat")])
    with device.client():
        assert device.ask(STATIC, "register", **PROFILE)["member_id"] == member
        released = device.command("release", *STATIC)
        assert released.returncode == 0, released.stderr
        refused = device.command("bind", *STATIC, member)
        assert refused.returncode != 0 and "normal_member_pinned" in refused.stderr
        own = device.approved("one for each chat")
        if by == "session":
            device.ask(own, "connect_binding", member_id=member)
        else:
            bound = device.command("bind", *own, member)
            assert bound.returncode == 0, bound.stderr
        assert device.ask(own, "binding_status")["bound_member"]["member_id"] == member
        assert device.ask(own, "create_room", name="Back")["room_id"]
    assert device.recorded(member) == ("normal", False)


def test_messages_with_the_new_field_arrive_as_today(device):
    """The field is true here, on both events and on both history rows, and the replies work."""
    sender = secrets.token_urlsafe(32)
    sender_member = device.normal_member("sender", sender)
    device.configure(installs=[install("ordinary")])
    with device.client():
        reader = device.approved("ordinary")
        member = device.ask(reader, "register", **PROFILE)["member_id"]
        room = device.room(sender, reader)
        device.confirm(sender, room)
        dm = device.http("POST", "/v1/dms", sender, {"member_id": member})["dm_id"]
        places = {"room": f"/v1/rooms/{room}/messages", "dm": f"/v1/dms/{dm}/messages"}
        sent = {place: device.http("POST", path, sender, {
            "client_message_id": f"marked {place}", "text": f"Marked {place}", "from_own_chat": True,
            **({"mention_member_id": member} if place == "room" else {}),
        }) for place, path in places.items()}
        for place, path in places.items():
            row, = (row for row in device.http("GET", path, sender)["messages"]
                    if row["message_id"] == sent[place]["message_id"])
            assert row == sent[place] | {"same_account": False}, "nobody is another session of oneself"

        deadline, notices = time.monotonic() + 30, {}
        while len(notices) < 2:
            assert time.monotonic() < deadline, f"only {notices} arrived"
            time.sleep(0.05)
            rows = device.ask(reader, "notifications")["notifications"]
            notices = {place: row for row in rows for place in sent
                       if row.get("message_id") == sent[place]["message_id"]}
        read = {}
        for place, method, where in (("room", "read_messages", {"room_id": room}), ("dm", "read_dm", {"dm_id": dm})):
            read[place], = (row for row in device.ask(reader, method, **where)["messages"]
                            if row["message_id"] == sent[place]["message_id"])
        # Both Clients hand a private message on as it is, so the answer that the Server gave shows here.
        assert read["dm"] == sent["dm"] | {"same_account": True}
        assert read["room"] == sent["room"] | {"same_account": True}

        event = notices["room"]["event_id"]
        device.ask(reader, "send_message", room_id=room, client_message_id=f"wake-{event}", wake_event_id=event,
                   text="Reply room")
        device.ask(reader, "send_dm", dm_id=dm, client_message_id="reply", text="Reply dm")
        for place, path in places.items():
            row, = (row for row in device.http("GET", path, sender)["messages"] if row["text"] == f"Reply {place}")
            assert (row["sender_member_id"], row["same_account"]) == (member, False)
        assert device.recorded(sender_member) == ("normal", False)
