"""What a chat that joined by itself may do, what the list shows, and how the person removes it (#983, step 1).

Contract: docs/modules/joining.md, cases R1 to R4 and R7 to R9. The Server, the Client, its command
line, the registration hook and the Codex adapter are real.

R1 and R2 read what the Server tells the receiving session, which is ``same_account`` on the message. The
receiver's setting for same-account orders isn't built yet. No Client marks the messages of its own chats
on this branch (#1100, lane G2), so no message counts here: R2 shows the kind ``normal`` after the owner's
confirmation, with both messages still information. Lane G2 turns the second one to true.
"""

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_adapter_source import CODEX, adapter
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import (
    ENROLL,
    PROVISION,
    Desk,
    configure,
    install,
    relayed,
)

from tests._env import minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

PROFILE = {"name": "Careful Writer", "description": "Writes the release notes."}


class Refused(AssertionError):
    """The chat's tool call was refused. ``text`` is what the agent reads."""

    def __init__(self, text):
        super().__init__(text)
        self.text = text


class Chats(Desk):
    """The person's device, with Codex chats that talk through the real adapter."""

    def restart(self):
        """The same data, under a new Client process."""
        self.stop()
        self.start()

    def start(self):
        self._client = self.client()
        self._client.__enter__()

    def stop(self):
        self._client.__exit__(None, None, None)

    def tool(self, chat, method, /, **arguments):
        config = json.loads(self.dev.config_path.read_text())
        key, = (item["binding_key"] for item in config["installs"])

        async def run():
            async with adapter(self, key, CODEX) as agent:
                return await agent.call_tool(f"teamup_{method}", arguments, meta={"threadId": chat})

        answer = asyncio.run(run())
        text = answer.content[0].text
        if answer.isError:
            raise Refused(text)
        return json.loads(text)  # Notes about the binding may follow.

    def joins(self, **profile):
        """A new chat of the person. Its first call is ``teamup_register``, and nobody approves it."""
        chat = str(uuid4())
        return chat, self.tool(chat, "register", **PROFILE | profile)["member_id"]

    def approved(self, **profile):
        """A chat that the person let in with an explicit approval."""
        chat = str(uuid4())
        try:
            self.tool(chat, "list_rooms")
        except Refused:
            pass
        self.decide(chat, owner_decision=True)
        return chat, self.tool(chat, "register", **PROFILE | profile)["member_id"]

    def row(self, chat):
        done = self.command()
        assert done.returncode == 0, done.stderr
        row, = (row for row in json.loads(done.stdout)["sessions"] if row["session_key"] == chat)
        return row

    def hook(self, chat, folder):
        """What Codex runs when a chat starts in a folder."""
        event = {"hook_event_name": "SessionStart", "session_id": chat, "cwd": str(folder)}
        return subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "codex-hook", "--config", str(self.dev.config_path),
             "--install", "ordinary", "--workspace", str(folder)],
            env=self._env(), input=json.dumps(event), capture_output=True, text=True, timeout=60, check=True)

    def member_of(self, chat):
        return self.tool(chat, "binding_status")["bound_member"]["member_id"]

    def remove(self, chat):
        done = self.command("reject", "ordinary", chat)
        assert done.returncode == 0, done.stderr
        eventually(lambda: "server_release" not in self.row(chat), "the member is still held")

    def http(self, method, path, token, body=None, **query):
        answer = httpx.request(method, f"http://127.0.0.1:{self.server_port}{path}", json=body, params=query,
                               headers={"Authorization": f"Bearer {token}"}, timeout=30, trust_env=False)
        assert answer.status_code == 200, answer.text
        return answer.json()


def eventually(holds, otherwise, seconds=30):
    deadline = time.monotonic() + seconds
    while not holds():
        assert time.monotonic() < deadline, otherwise
        time.sleep(0.1)


@contextmanager
def running(*names):
    """A Server with one account for each name. The first one's Client talks to it through the relay."""
    with short_socket_dir() as root:
        port = available_port()
        with relayed(port) as relay:
            people = [Developer(root, name, relay.server_port) for name in names]
            db = private_data_dir(root) / "server.db"
            seed_accounts(db, *people)
            for person in people:
                configure(person, installs=[install("ordinary")])
            with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                         root / "server.log") as server:
                wait_for_start(lambda: tcp_is_ready(port), server)
                yield [Chats(person, relay, port) for person in people]


@pytest.fixture
def desk():
    with running("alice") as (desk,):
        desk.start()
        try:
            yield desk
        finally:
            desk.stop()


# R1 and R2: whether its messages count as orders


class Conversation:
    """The chat and another session of the same account, in one room."""

    def __init__(self, desk):
        self.desk = desk
        self.reader, self.reader_member = desk.approved(name="Release Lead")
        self.chat, self.member = desk.joins()
        self.room = desk.tool(self.reader, "create_room", name="Release")["room_id"]
        desk.tool(self.chat, "join_room", room_id=self.room)
        for session in (self.reader, self.chat):
            board = desk.tool(session, "get_board", room_id=self.room)
            desk.tool(session, "ack_board", room_id=self.room, version=board["version"])

    def says(self, key):
        self.desk.tool(self.chat, "send_message", room_id=self.room, client_message_id=key, text=f"Text of {key}",
                       mention_member_id=self.reader_member)

    def counts(self):
        """For each message of the chat, what the receiving session is told."""
        rows = self.desk.tool(self.reader, "read_messages", room_id=self.room)["messages"]
        return {row["client_message_id"]: row["same_account"] for row in rows
                if row["sender_member_id"] == self.member}


def test_r1_without_a_yes_its_messages_are_information(desk):
    talk = Conversation(desk)
    talk.says("first")
    assert talk.counts() == {"first": False}
    assert desk.kinds_sent(talk.chat) == {None}, "the Client claimed a kind that nobody confirmed"
    assert desk.kind(talk.chat) == "unknown"
    assert desk.proofs() == 1, "only the receiving session was approved by the person"


def test_r2_after_the_owner_confirms_it_the_next_message_counts(desk):
    """The owner's confirmation gives the chat the kind ``normal``. Its messages stay information all the
    same, because no Client marks the messages of its own chats yet (#1100, lane G2). With that Client the
    second one counts."""
    talk = Conversation(desk)
    talk.says("before")
    if os.name == "posix":
        code, output = desk.at_terminal("origin", "ordinary", talk.chat, "normal", answer="yes\n",
                                        about=PROFILE["name"])
        assert code == 0, output
    else:  # No pseudo-terminal here. This is the call that the command makes after the yes.
        desk.owner("record_session_origin", harness_instance_id="ordinary", session_key=talk.chat,
                   origin="normal", expected_member_id=talk.member)
    assert desk.kind(talk.chat) == "normal"
    talk.says("after")
    assert talk.counts() == {"before": False, "after": False}


# R3: rooms


def test_r3_it_is_in_no_room_and_a_private_one_needs_an_invitation(desk):
    lead, _ = desk.approved(name="Release Lead")
    private = desk.tool(lead, "create_room", name="Plans", visibility="private")["room_id"]
    chat, member = desk.joins()
    assert desk.tool(chat, "list_rooms")["rooms"] == []
    assert desk.tool(chat, "list_my_invitations")["invitations"] == []
    with pytest.raises(Refused):
        desk.tool(chat, "join_room", room_id=private)
    assert desk.tool(chat, "list_rooms")["rooms"] == []
    desk.tool(lead, "invite_to_room", room_id=private, member_id=member, client_request_id="invite")
    desk.tool(chat, "join_room", room_id=private)
    assert [room["room_id"] for room in desk.tool(chat, "list_rooms")["rooms"]] == [private]


# R4: the list


def test_r4_the_list_shows_who_joined_by_itself(desk):
    before = time.time()
    chat, _ = desk.joins()
    after = time.time()
    approved, _ = desk.approved(name="Release Lead")

    def check():
        row = desk.row(chat)
        assert (row["harness"], row["state"]) == ("codex", "approved")
        assert (row["member_name"], row["member_description"]) == (PROFILE["name"], PROFILE["description"])
        assert row["joined_by_itself"] is True
        joined = datetime.fromisoformat(row["joined_at"])
        assert joined.tzinfo, "a time without its zone can be read wrongly"
        assert before - 1 <= joined.timestamp() <= after
        assert row["folder"] is None, "nothing reported a folder"
        other = desk.row(approved)
        assert (other["joined_by_itself"], other["joined_at"]) == (False, None), "the person approved this one"

    check()
    desk.restart()
    check()


def test_r4_a_chat_that_has_not_registered_has_no_member_in_the_list(desk):
    chat = str(uuid4())
    with pytest.raises(Refused) as refused:
        desk.tool(chat, "list_rooms")  # It is let in, and has to register next.
    assert refused.value.text.startswith("not_registered")
    row = desk.row(chat)
    assert (row["state"], row["joined_by_itself"]) == ("approved", True)
    assert (row["member_name"], row["member_description"]) == (None, None)


def test_r4_the_list_shows_the_folder_that_the_hook_reported(desk):
    place = desk.dev.config_path.parent / "release notes"
    place.mkdir()
    chat = str(uuid4())
    desk.hook(chat, place)
    row = desk.row(chat)
    assert (row["state"], row["joined_by_itself"]) == ("approved", True)
    assert Path(row["folder"]).samefile(place)


# R7 and R8: after the removal


def test_r7_an_approval_brings_a_removed_chat_back(desk):
    chat, member = desk.approved()
    desk.remove(chat)
    for name, arguments in (("list_rooms", {}), ("register", PROFILE)):
        with pytest.raises(Refused) as refused:
            desk.tool(chat, name, **arguments)
        assert refused.value.text.startswith("unauthorized")
    done = desk.command("approve", "ordinary", chat)  # The command as the page words it.
    assert done.returncode == 0, done.stderr
    works_again(desk, chat, member)


def works_again(desk, chat, member):
    """Its member was released with the removal and is still the account's. The chat takes it again."""
    desk.tool(chat, "connect_binding", member_id=member)
    assert desk.member_of(chat) == member
    assert desk.tool(chat, "create_room", name="Back again")["room_id"]


def test_r7_the_answer_names_that_command(desk):
    chat, member = desk.approved()
    desk.remove(chat)
    with pytest.raises(Refused) as refused:
        desk.tool(chat, "list_rooms")
    last = refused.value.text.splitlines()[-1]
    found = re.fullmatch(
        r'Tell the person: "You removed this chat from TeamUp\. To bring it back, run: (.+)"', last)
    assert found, f"the answer ends with: {last}"
    shell = ["sh", "-c"] if os.name == "posix" else ["powershell", "-NoProfile", "-Command"]
    done = subprocess.run(
        [*shell, found[1]], cwd=desk.dev.config_path.anchor, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=desk.dev.config_path.parent), timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    works_again(desk, chat, member)


def test_r8_a_new_chat_of_the_same_app_joins_after_a_removal(desk):
    removed, first = desk.approved()
    desk.remove(removed)
    chat, second = desk.joins()
    assert second != first
    assert desk.member_of(chat) == second
    assert desk.row(removed)["state"] == "rejected"
    with pytest.raises(Refused):
        desk.tool(removed, "list_rooms")


# R9: what stays on this computer


def test_r9_nobody_else_learns_how_it_joined():
    with running("alice", "bob") as (desk, other), desk.client():
        place = desk.dev.config_path.parent / "secret plans"
        place.mkdir()
        chat = str(uuid4())
        desk.hook(chat, place)
        if desk.state(chat) == "pending":  # Before step 1 the person still has to let it in.
            desk.decide(chat)
            desk.hook(chat, place)
        joined = desk.member_of(chat)
        _, approved = desk.approved(name="Release Lead")

        sent = {body["name"]: body for path, body in desk.relay.posts if path in {ENROLL, PROVISION}}
        assert len(sent) == 2
        by_itself, by_hand = (sent[name] for name in sorted(sent, key=lambda name: name == "Release Lead"))
        assert set(by_itself) == set(by_hand) - {"origin"}
        assert place.name not in json.dumps(desk.relay.posts)

        account = json.loads(other.dev.config_path.read_text())["account_token"]
        token = secrets.token_urlsafe(32)
        desk.http("POST", PROVISION, account, {
            "harness_instance_id": "elsewhere", "session_key": "reader", "member_token": token,
            "name": "Other Side", "description": "Reads."})
        members = desk.http("GET", "/v1/members", token)["members"]
        rows = {row["member_id"]: row for row in members}
        assert set(rows[joined]) == set(rows[approved])
        assert place.name not in json.dumps(members) and "by itself" not in json.dumps(members)


def test_r9_no_agent_tool_shows_it(desk):
    place = desk.dev.config_path.parent / "secret plans"
    place.mkdir()
    chat = str(uuid4())
    desk.hook(chat, place)
    if desk.state(chat) == "pending":
        desk.decide(chat)
        desk.hook(chat, place)
    for name, arguments in (("binding_status", {}), ("find_members", {"q": "Codex"}), ("list_rooms", {})):
        shown = json.dumps(desk.tool(chat, name, **arguments))
        assert place.name not in shown and "by itself" not in shown, name
