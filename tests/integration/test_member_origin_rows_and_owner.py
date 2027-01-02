"""What the read tools show, the one-time call without a terminal, and the way back to v0.5.3 (#983, part B1).

Contract: docs/modules/member-origin.md and docs/modules/same-account-orders.md. The Server, the
Client, its command line, the MCP adapter and the released Client v0.5.3 are all real.
"""

import asyncio
import json
import os
import secrets
import select
import subprocess
import sys
import time
from uuid import uuid4

import httpx
import pytest
from teamup_client.ipc import ClientError, call
from test_adapter_source import CODEX, adapter, older_client, release  # noqa: F401 - a fixture
from test_member_origin_approval import (
    PROVISION,
    Desk,
    desk,  # noqa: F401 - a fixture
    posix_terminal,
    posix_workers,
    static_member,
    undecided,
    unknown_member,
    worker_desk,  # noqa: F401 - a fixture
)
from test_worker_client_loss import client, lab  # noqa: F401 - a fixture

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

PLACES = pytest.mark.parametrize("place", ["room", "dm"])
SENT = {
    "room": {"message_id", "room_id", "sender_member_id", "client_message_id", "text", "mention_member_id",
             "created_at"},
    "dm": {"message_id", "dm_id", "sender_member_id", "client_message_id", "text", "created_at"},
}


# The rows of the two read tools


class Pair:
    """A reader's chat on this device, and another session of the same account that only the Server knows.

    The sender talks to the Server itself, because this part of the Client doesn't mark messages yet.
    """

    def __init__(self, desk: Desk):  # noqa: F811
        self.desk = desk
        self.token = secrets.token_urlsafe(32)
        config = json.loads(desk.dev.config_path.read_text())
        self.key, = (item["binding_key"] for item in config["installs"])
        self.sender = self.http(PROVISION, config["account_token"], {
            "harness_instance_id": "elsewhere", "session_key": "sender", "member_token": self.token,
            "origin": "normal", "name": "Sender", "description": "Sends."})["member_id"]
        self.session = str(uuid4())
        with pytest.raises(ClientError) as refused:
            self.ask("list_rooms")
        assert refused.value.code == "not_registered"  # It has joined by itself (joining.md, the rule).
        self.reader = self.ask("register", name="Careful Reader", description="Reads.")["member_id"]
        room = self.ask("create_room", name="Review")["room_id"]
        self.ask("ack_board", room_id=room, version=self.ask("get_board", room_id=room)["version"])
        self.http(f"/v1/rooms/{room}/join", self.token, {})
        board = self.http(f"/v1/rooms/{room}/board", self.token)
        self.http(f"/v1/rooms/{room}/board/ack", self.token, {"version": board["version"]})
        self.where = {"room": {"room_id": room}, "dm": {"dm_id": self.ask("open_dm", member_id=self.sender)["dm_id"]}}

    def ask(self, method, **params):
        """A call of the reader's chat, with the session that its Codex adapter names."""
        return asyncio.run(call(self.desk.dev.socket_path, self.key, method, params,
                                {"kind": "codex", "id": self.session}))

    def http(self, path, token, body=None):
        response = httpx.request(
            "GET" if body is None else "POST", f"http://127.0.0.1:{self.desk.server_port}{path}", json=body,
            headers={"Authorization": f"Bearer {token}"}, timeout=30, trust_env=False)
        assert response.status_code == 200, response.text
        return response.json()

    def path(self, place):
        (kind, value), = self.where[place].items()
        return f"/v1/{'rooms' if kind == 'room_id' else 'dms'}/{value}/messages"

    def arrives(self, place, key, **mark):
        return self.http(self.path(place), self.token, {"client_message_id": key, "text": f"Text of {key}", **mark})

    def say(self, place, key):
        return self.ask("send_message" if place == "room" else "send_dm", client_message_id=key,
                        text=f"Text of {key}", **self.where[place])

    def with_tools(self, use):
        """Run ``use`` with the chat's MCP tools. An answer comes back as the tool gave it."""
        async def run():
            async with adapter(self.desk, self.key, CODEX) as agent:
                async def tool(name, **arguments):
                    answer = await agent.call_tool(f"teamup_{name}", arguments, meta={"threadId": self.session})
                    assert not answer.isError, answer.content
                    return json.loads(answer.content[0].text)  # Notes about the binding may follow.

                return await use(tool)

        return asyncio.run(run())

    def read_with_the_tool(self, place):
        name = "read_messages" if place == "room" else "read_dm"
        rows = self.with_tools(lambda tool: tool(name, **self.where[place]))["messages"]
        return {row["client_message_id"]: row for row in rows if row["sender_member_id"] in {self.sender, self.reader}}


@pytest.fixture
def pair(desk):  # noqa: F811
    with desk.client():
        yield Pair(desk)


@PLACES
def test_the_read_tools_show_who_is_on_the_same_account(pair, place):
    marked = pair.arrives(place, "marked", from_own_chat=True)
    plain = pair.arrives(place, "plain")
    pair.say(place, "own")
    rows = pair.read_with_the_tool(place)
    assert rows["marked"] == marked | {"same_account": True}
    assert rows["plain"] == plain | {"same_account": False}
    assert rows["own"].pop("same_account") is False, "nobody is another session of oneself"
    assert set(rows["own"]) == SENT[place]


@PLACES
def test_a_row_of_an_older_server_is_never_shown_as_the_same_account(pair, place):
    """It leaves the field out. The tool may leave it out too or say no, and the rest stays as it is."""
    message = pair.arrives(place, "marked", from_own_chat=True)

    def as_before(answer):
        for row in answer["messages"]:
            del row["same_account"]
        return answer

    pair.desk.relay.edits["GET", pair.path(place)] = as_before
    row = pair.read_with_the_tool(place)["marked"]
    assert row.pop("same_account", False) is False
    assert row == message


@PLACES
def test_the_answer_to_sending_stays_as_it_is_today(pair, place):
    """It has no reader, so it says nothing about one: not the first time and not for a repeat."""
    name = "send_message" if place == "room" else "send_dm"

    async def twice(tool):
        request = {"client_message_id": "own", "text": "Text of own", **pair.where[place]}
        return [await tool(name, **request) for _ in range(2)]

    first, repeat = pair.with_tools(twice)
    assert set(first) == SENT[place]
    assert repeat == first
    assert pair.read_with_the_tool(place)["own"] == first | {"same_account": False}


# The one-time call over the owner's connection


def record(desk, session, member, install="ordinary", **fields):  # noqa: F811
    """The operation, for the member that the owner's question showed."""
    return desk.owner("record_session_origin", harness_instance_id=install, session_key=session,
                      expected_member_id=member, **fields)


def kind_of(desk, member):  # noqa: F811
    """The kind of a member that no session here may hold any more."""
    account = json.loads(desk.dev.config_path.read_text())["account_token"]
    listed = httpx.get(f"http://127.0.0.1:{desk.server_port}{PROVISION}?include_origin=true",
                       headers={"Authorization": f"Bearer {account}"}, timeout=30, trust_env=False).json()["members"]
    kind, = (row["origin"] for row in listed if row["member_id"] == member)
    return kind


def free_member(desk, name):  # noqa: F811
    """A member of this device that no session holds."""
    session, member = unknown_member(desk, name=name)
    desk.ask(session, "release_binding")
    return member


def changes_to(desk, session, member):  # noqa: F811
    desk.ask(session, "release_binding")
    desk.ask(session, "connect_binding", member_id=member)
    assert desk.ask(session, "binding_status")["bound_member"]["member_id"] == member


def asked_the_server(desk):  # noqa: F811
    """Every one-time call that left this device, for one member or for a list."""
    return [(path, body) for path, body in desk.relay.posts if path.endswith("/origin")]


@pytest.mark.parametrize("kind", ["normal", "worker"])
def test_the_owners_connection_records_a_kind(desk, kind):  # noqa: F811
    with desk.client():
        session, member = unknown_member(desk)
        fields = {"origin": kind} | ({"requester_member_id": str(uuid4())} if kind == "worker" else {})
        answer = record(desk, session, member, **fields)
        assert asked_the_server(desk) == [(f"{PROVISION}/{member}/origin", fields)]
        assert (answer["member_id"], answer["origin"]) == (member, kind)
        assert desk.recorded(session) == (kind, answer["cutoff_message_id"])
        # It counts once. The Server refuses a second one, also the same.
        with pytest.raises(ClientError) as refused:
            record(desk, session, member, **fields)
        assert refused.value.code == "conflict"
        assert desk.kind(session) == kind


@pytest.mark.parametrize("who", ["the session", "its installation", "a static binding", "nobody"])
def test_nobody_but_the_owner_records_a_kind(desk, who):  # noqa: F811
    """An agent holds the key of its installation, never the owner's."""
    with desk.client():
        session, member = unknown_member(desk)
        config = json.loads(desk.dev.config_path.read_text())
        ordinary, = (item["binding_key"] for item in config["installs"])
        key, reference = {
            "the session": (ordinary, {"kind": "dsh", "id": session}),
            "its installation": (ordinary, None),
            "a static binding": (desk.dev.binding_key, None),
            "nobody": (secrets.token_urlsafe(32), None),
        }[who]
        request = {"harness_instance_id": "ordinary", "session_key": session, "origin": "normal",
                   "expected_member_id": member}
        with pytest.raises(ClientError) as refused:
            asyncio.run(call(desk.dev.socket_path, key, "record_session_origin", request, reference))
        assert refused.value.code in {"unauthorized", "invalid_request"}, refused.value
        assert not asked_the_server(desk)
        assert desk.kind(session) == "unknown"
        record(desk, session, member, origin="normal")  # The same request, from the owner.
        assert desk.kind(session) == "normal"


@pytest.mark.parametrize("fields", [
    {"origin": None}, {"origin": "unknown"}, {"origin": "worker"}, {"origin": "worker", "requester_member_id": "me"},
    {"requester_member_id": str(uuid4())}, {"expected_member_id": None}, {"expected_member_id": "Reviewer"},
    {"note": "please"},
], ids=["no kind", "unknown", "worker without requester", "malformed requester", "normal with requester",
        "no member", "a name as the member", "another field"])
def test_a_malformed_call_of_the_owner_changes_nothing(desk, fields):  # noqa: F811
    with desk.client():
        session, member = unknown_member(desk)
        request = {"harness_instance_id": "ordinary", "session_key": session, "origin": "normal",
                   "expected_member_id": member} | fields
        with pytest.raises(ClientError) as refused:
            desk.owner("record_session_origin", **{name: value for name, value in request.items() if value is not None})
        assert refused.value.code == "invalid_request"
        assert not asked_the_server(desk)
        assert desk.kind(session) == "unknown"
        record(desk, session, member, origin="normal")
        assert desk.kind(session) == "normal"


def test_the_owners_word_counts_for_the_member_that_was_shown(desk):  # noqa: F811
    """The session changes from A to B before the call. B must not get the kind that was meant for A."""
    with desk.client():
        session, first = unknown_member(desk, name="Careful Reader")
        second = free_member(desk, "Quick Writer")
        changes_to(desk, session, second)
        desk.relay.posts.clear()
        with pytest.raises(ClientError) as refused:
            record(desk, session, first, origin="normal")
        assert refused.value.code == "conflict"
        desk.ask(session, "release_binding")
        for member in (first, second):  # The session has no member any more.
            with pytest.raises(ClientError) as refused:
                record(desk, session, member, origin="normal")
            assert refused.value.code == "conflict"
        assert not asked_the_server(desk)
        assert [kind_of(desk, first), kind_of(desk, second)] == ["unknown", "unknown"]
        desk.ask(session, "connect_binding", member_id=second)
        record(desk, session, second, origin="normal")
        assert [path for path, _ in asked_the_server(desk)] == [f"{PROVISION}/{second}/origin"]
        assert [kind_of(desk, first), kind_of(desk, second)] == ["unknown", "normal"]


def member_elsewhere(desk, session):  # noqa: F811
    """A real member of the same account, on another device."""
    account = json.loads(desk.dev.config_path.read_text())["account_token"]
    return httpx.post(
        f"http://127.0.0.1:{desk.server_port}{PROVISION}", headers={"Authorization": f"Bearer {account}"},
        json={"harness_instance_id": "elsewhere", "session_key": session, "member_token": secrets.token_urlsafe(32),
              "name": "Far Away", "description": "Works elsewhere."}, timeout=30, trust_env=False,
    ).raise_for_status().json()["member_id"]


def test_the_owners_connection_refuses_what_the_command_refuses(desk):  # noqa: F811
    """The checks belong to the Client, not to the question at the terminal. Each call names the real member,
    so that only the session is wrong.
    """
    with desk.client():
        far, near = member_elsewhere(desk, "their session"), unknown_member(desk)[1]
        shared = static_member(desk, "Shared Chats")
        for install, session, member, code in (
            ("elsewhere", "their session", far, "not_found"),  # Another device.
            ("ordinary", str(uuid4()), near, "not_found"),  # No such session.
            ("desktop", "test-agent", shared, "binding_pinned"),  # A static binding, which several chats can share.
        ):
            with pytest.raises(ClientError) as refused:
                record(desk, session, member, install, origin="normal")
            assert refused.value.code == code, session
        assert not asked_the_server(desk)
        assert [kind_of(desk, member) for member in (far, near, shared)] == ["unknown"] * 3
        session, member = unknown_member(desk)
        record(desk, session, member, origin="normal")
        assert desk.kind(session) == "normal"


@posix_workers
def test_the_owners_connection_refuses_a_worker_installation(worker_desk):  # noqa: F811
    """Also when it no longer runs workers."""
    desk = worker_desk  # noqa: F811

    def refused():
        session, member = unknown_member(desk, "workers", "Busy Hand")
        with pytest.raises(ClientError) as refusal:
            record(desk, session, member, "workers", origin="normal")
        assert refusal.value.code == "conflict"
        assert not asked_the_server(desk)
        assert desk.kind(session, "workers") == "unknown"

    with client(desk.lab, "workers"):
        refused()
    with desk.client():
        refused()
        session, member = unknown_member(desk)
        record(desk, session, member, origin="normal")
        assert desk.kind(session) == "normal"


# The question at a terminal, while the session gets another member


def talk(desk, *args, steps):  # noqa: F811
    """The owner's command at a terminal, with one step for each question: what it names, what happens
    while it is open, and the answer. Any further question gets a no. The result is the text of each part.
    """
    attach = "import os, sys; os.login_tty(0); os.execv(sys.executable, sys.argv[1:])"
    argv = [sys.executable, "-m", "teamup_client.main", "sessions", "--config", str(desk.dev.config_path), *args]
    owner_side, command_side = os.openpty()
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", attach, *argv], stdin=command_side, stdout=command_side, stderr=command_side,
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=desk.dev.config_path.parent))
    finally:
        os.close(command_side)
    parts, steps, deadline = [""], list(steps), time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if select.select([owner_side], [], [], 1)[0]:
                try:
                    chunk = os.read(owner_side, 4096)
                except OSError:  # The command has ended.
                    chunk = b""
                if not chunk:
                    break
                parts[-1] += chunk.decode(errors="replace")
            elif steps and steps[0][0] in parts[-1]:
                _, happens, answer = steps.pop(0)
                happens()
                parts.append("")
                os.write(owner_side, answer.encode())
            elif not steps and parts[-1].strip() not in {"", "yes", "no"}:
                parts.append("")
                os.write(owner_side, b"no\n")
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        os.close(owner_side)
    assert not steps, f"no question names {steps[0][0]!r}: {parts}"
    return parts


@posix_terminal
@pytest.mark.parametrize("again", ["yes\n", "no\n"], ids=["then yes", "then no"])
def test_a_changed_member_is_asked_about_again(desk, again):  # noqa: F811
    with desk.client():
        session, first = unknown_member(desk, name="Careful Reader")
        second = free_member(desk, "Quick Writer")
        desk.relay.posts.clear()
        between = []
        parts = talk(desk, "origin", "ordinary", session, "normal", steps=[
            ("Careful Reader", lambda: changes_to(desk, session, second), "yes\n"),
            ("Quick Writer", lambda: between.extend(asked_the_server(desk)), again),
        ])
        assert first in parts[0] and second in parts[1], "each question shows the member's ID beside the name"
        assert not between, "the first yes was for another member"
        expected = "normal" if again == "yes\n" else "unknown"
        assert [kind_of(desk, first), kind_of(desk, second)] == ["unknown", expected]
        assert [path for path, _ in asked_the_server(desk)] == (
            [f"{PROVISION}/{second}/origin"] if again == "yes\n" else [])


@posix_terminal
def test_a_list_goes_on_without_the_member_that_changed(desk):  # noqa: F811
    with desk.client():
        session, first = unknown_member(desk, name="Careful Reader")
        other, stays = unknown_member(desk, name="Steady Hand")
        second = free_member(desk, "Quick Writer")
        parts = talk(desk, "origin", steps=[
            ("Steady Hand", lambda: changes_to(desk, session, second), "yes\n")])
        assert "Careful Reader" in parts[0] and first in parts[0] and stays in parts[0]
        said = "".join(parts[1:])
        assert first in said or "Careful Reader" in said, f"the one that changed has to be named: {said}"
        assert [kind_of(desk, member) for member in (first, second, stays)] == ["unknown", "unknown", "normal"]
        assert desk.kind(other) == "normal"


# The command without a terminal


@pytest.mark.parametrize("form", ["one session", "a worker", "all sessions"])
def test_the_command_records_nothing_without_a_terminal(desk, form):  # noqa: F811
    """Nobody can answer its question there, and no answer writes nothing."""
    with desk.client():
        session, _ = unknown_member(desk, name="Careful Reader")
        arguments = {
            "one session": ["ordinary", session, "normal"],
            "a worker": ["ordinary", session, "worker", "--requester", str(uuid4())],
            "all sessions": [],
        }[form]
        known = desk.command("origin", "--help")
        assert known.returncode == 0, known.stderr
        done = desk.command("origin", *arguments)
        said = done.stdout + done.stderr
        assert said.strip() and "Traceback" not in said, f"it has to say that nothing was recorded: {said!r}"
        assert not asked_the_server(desk)
        assert desk.kind(session) == "unknown"


# The empty device as input. A Windows console program takes `NUL` for a terminal, but nobody can answer there.


def said_in_one_line(done, *shown):
    """The one line on standard error. It asks nothing, so it shows none of what a question names."""
    line, = (line for line in done.stderr.splitlines() if line.strip())
    assert "terminal" in line and "?" not in line, line
    assert not [name for name in shown if name in done.stdout + done.stderr]


def test_an_approval_with_the_empty_device_as_input_is_written(desk):  # noqa: F811
    with undecided(desk) as session:
        done = desk.command("approve", "ordinary", session)
        assert done.returncode == 0, done.stderr
        assert (desk.state(session), desk.proofs()) == ("approved", 0)
        assert json.loads(done.stdout) == {"state": "approved"}, "a script reads this"
        said_in_one_line(done, session)


@pytest.mark.parametrize("form", ["one session", "a worker", "all sessions"])
def test_with_the_empty_device_as_input_no_question_about_a_kind_appears(desk, form):  # noqa: F811
    with desk.client():
        session, member = unknown_member(desk, name="Careful Reader")
        done = desk.command("origin", *{
            "one session": ["ordinary", session, "normal"],
            "a worker": ["ordinary", session, "worker", "--requester", str(uuid4())],
            "all sessions": [],
        }[form])
        assert done.stdout == ""
        said_in_one_line(done, member, "Careful Reader")
        assert not asked_the_server(desk)
        assert desk.kind(session) == "unknown"


# Back to v0.5.3 and forward again


def vouched(desk):  # noqa: F811
    """Another session that the owner has approved as their own."""
    before = desk.proofs()
    session = desk.knock()
    desk.decide(session, owner_decision=True)
    assert desk.proofs() == before + 1
    return session


def test_the_proof_survives_the_released_client_only_where_nothing_was_decided(desk, release):  # noqa: F811
    """The real v0.5.3 opens the same database. It knows neither the proofs nor their trigger."""
    with desk.client():
        normal, waiting, decided, enrolled = (vouched(desk) for _ in range(4))
        member = desk.register(normal)
        assert desk.recorded(normal) == ("normal", 0)
        assert desk.proofs() == 4

    with older_client(desk, release):
        assert desk.ask(normal, "binding_status")["bound_member"]["member_id"] == member
        assert desk.ask(normal, "create_room", name="Goes on")["room_id"]
        for state in ("rejected", "approved"):
            desk.decide(decided, state)
        older_member = desk.register(enrolled, name="Quick Writer")
        assert {body.get("origin") for _, body in desk.enrollments(enrolled)} == {None}
        late = desk.knock(waits=True)  # A row that v0.5.3 writes itself.
        desk.decide(late)
        assert desk.sql("SELECT COUNT(*) FROM session_proofs WHERE session_key IN (?, ?)", decided, late) == [(0,)]
        assert desk.sql("SELECT COUNT(*) FROM session_proofs WHERE session_key = ?", waiting) == [(1,)]

    desk.relay.posts.clear()
    with desk.client():
        # Nobody decided anything about this one in between, so the owner's word still stands.
        desk.register(waiting)
        assert desk.kinds_sent(waiting) == {"normal"}
        for session in (decided, late):
            desk.register(session)
            assert desk.kinds_sent(session) == {None}
        # A member that v0.5.3 enrolled stays what it is, and goes on. A proof doesn't promote it.
        assert desk.ask(enrolled, "binding_status")["bound_member"]["member_id"] == older_member
        assert desk.ask(enrolled, "create_room", name="Goes on too")["room_id"]
        assert desk.ask(normal, "binding_status")["bound_member"]["member_id"] == member
        kinds = [desk.kind(session) for session in (normal, waiting, decided, late, enrolled)]
        assert kinds == ["normal", "normal", "unknown", "unknown", "unknown"]
        assert not asked_the_server(desk)
        # The trigger works after the way back as before it.
        desk.decide(waiting, "rejected")
        assert desk.sql("SELECT COUNT(*) FROM session_proofs WHERE session_key = ?", waiting) == [(0,)]
        vouched(desk)
