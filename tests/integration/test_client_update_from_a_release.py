"""An update of the Client from a published release: what it keeps on the computer goes on (#1065).

The release's own Client makes the files, against the Server of this checkout. Then the Client of this
checkout takes them over, and at last the release gets them back, as after an update that is undone.
The Server's own database has the same guard in tests/system/test_update_from_a_release.py. The queue of
unanswered requests has more cases in tests/client/shared/src/teamup_client/test_room_command_outcomes.py.
"""

import asyncio
import json
import os
import secrets
import time
from contextlib import contextmanager
from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError, call
from test_codex_wake import FakeCodex
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_managed_workers import harnesses, launch
from test_member_origin_approval import relayed
from test_member_origin_released_clients import PROFILE, STATIC, Device, install

from tests._env import short_socket_dir
from tests._old_release import RELEASES, client_paths, unpack
from tests._schema import schema

CHATS = "codex@mac"


@pytest.fixture(scope="module", params=RELEASES)
def released(request, tmp_path_factory):
    return client_paths(unpack(RELEASES[request.param], tmp_path_factory.mktemp("release")))


class Profile(Device):
    """One throwaway profile, a Server that can go away, and a teammate without a Client."""

    def __init__(self, root):
        port = available_port()
        super().__init__(Developer(root, "alice", port), port, [])
        self.root, self.db = root, private_data_dir(root) / "server.db"
        seed_accounts(self.db, self.dev)
        self.codex, self.peer = FakeCodex(root), secrets.token_urlsafe(32)
        self.configure(installs=[install(CHATS)], codex_command=self.codex.command)

    @contextmanager
    def server(self):
        port = available_port()
        with process("teamup_server.main", "server/src", ["--db", self.db, "--port", port],
                     self.root / "server.log") as child:
            wait_for_start(lambda: tcp_is_ready(port), child)
            with relayed(port, self.port) as relay:
                yield relay

    def mention(self, room, member, text):
        self.http("POST", f"/v1/rooms/{room}/messages", self.peer,
                  {"client_message_id": text, "text": text, "mention_member_id": member})

    def woken(self, text):
        until(lambda: any(text in argv[-1] for argv in self.codex.calls()), f"no chat was woken for {text!r}")

    def answer(self, chat, room, text):
        """The chat reads the mention, answers it and ends its turn."""
        rows = {row["message_id"]: row["text"] for row in self.ask(chat, "read_messages", room_id=room)["messages"]}
        event, = (row["event_id"] for row in self.ask(chat, "notifications")["notifications"]
                  if rows.get(row.get("message_id")) == text)
        self.ask(chat, "send_message", room_id=room, client_message_id=f"wake-{event}", wake_event_id=event,
                 text=f"Answer to {text}")
        key, = (item["binding_key"] for item in self.config["installs"])
        asyncio.run(call(self.dev.socket_path, key, "turn_settled", {"outcome": "completed"},
                         session={"kind": "codex", "id": chat[1]}))

    def decisions(self):
        result = self.command()
        assert result.returncode == 0, result.stderr
        return {row["session_key"]: row["state"] for row in json.loads(result.stdout)["sessions"]}

    def refusals(self, *chats):
        return [refusal(lambda chat=chat: self.ask(chat, "list_rooms")) for chat in chats]

    def history(self, room):
        return [row["text"] for row in self.http("GET", f"/v1/rooms/{room}/messages", self.peer)["messages"]]

    def stores(self):
        """Every database next to the socket, and what it looks like inside."""
        return {path.name: schema(path) for path in self.dev.socket_path.parent.glob("*.sqlite3")}


def refusal(action):
    with pytest.raises(ClientError) as error:
        action()
    return error.value.code


def until(condition, problem, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, problem
        time.sleep(0.05)


def same_structure(updated, new):
    assert updated.keys() == new.keys()
    for name in new:
        assert updated[name] == new[name], (
            f"{name} differs from a new one after the update. Does a step skip existing files?\n"
            + "\n".join([*(f"missing after the update: {line}" for line in sorted(new[name] - updated[name])),
                         *(f"only after the update: {line}" for line in sorted(updated[name] - new[name]))]))


@pytest.mark.parametrize("moved", [False, True], ids=["first chat", "moved to another chat"])
def test_chats_go_on_after_the_update_and_after_a_way_back(released, moved):
    with short_socket_dir() as root:
        profile = Profile(root)
        profile.sources = released
        with profile.server() as relay:
            profile.normal_member("peer", profile.peer)
            with profile.client():
                chat = profile.approved(CHATS)
                member = profile.ask(chat, "register", **PROFILE)["member_id"]
                if moved:  # From the second chat on, a start asks the Server which mentions are open.
                    chat = profile.approved(CHATS)
                    profile.ask(chat, "connect_binding", member_id=member, force=True)
                waiting, declined = (CHATS, str(uuid4())), (CHATS, str(uuid4()))
                assert profile.refusals(waiting, declined) == ["session_pending", "session_pending"]
                profile.owner("decide_session", harness_instance_id=CHATS, session_key=declined[1], state="rejected")
                room = profile.room(profile.peer, chat)
                profile.mention(room, member, "Mention one")
                profile.woken("Mention one")
                profile.mention(room, member, "Mention two")  # It waits until the first is answered.
                decisions = profile.decisions()
                relay.lost.add(("POST", "/v1/room-commands"))
                send = {"room_id": room, "client_message_id": "no answer", "text": "Sent without an answer"}
                assert refusal(lambda: profile.ask(chat, "send_message", **send)) == "command_outcome_unknown"
                assert send["text"] in profile.history(room), "only the answer is lost, not the message"

        expected = ["Mention one", "Mention two", send["text"]]
        for start, sources in enumerate(([], released, [])):
            profile.sources = sources
            with profile.server(), profile.client():
                assert profile.decisions() == decisions
                # The update does nothing to the waiting chat. It joins with its own next call and stays in
                # after the way back. The declined one stays out (joining.md, "Updating and going back").
                assert decisions[waiting[1]] == ("approved" if start else "pending")
                assert profile.refusals(waiting, declined) == ["not_registered", "unauthorized"]
                decisions = decisions | {waiting[1]: "approved"}
                assert profile.decisions() == decisions
                status = profile.ask(chat, "binding_status")
                assert (status["state"], status["bound_member"]["member_id"]) == ("bound", member)
                # The request is still known: its key takes no other text, and again it is the same message.
                other = refusal(lambda: profile.ask(chat, "send_message", **send | {"text": "Another text"}))
                assert other == "conflict"
                profile.ask(chat, "send_message", **send)
                assert profile.history(room) == expected
                open_, waiting_ = ("Mention one", "Mention two") if not start else (f"Open {start}", f"Waiting {start}")
                profile.answer(chat, room, open_)
                profile.woken(waiting_)
                profile.answer(chat, room, waiting_)
                expected += [f"Answer to {open_}", f"Answer to {waiting_}"]
                for text in (f"Open {start + 1}", f"Waiting {start + 1}"):
                    profile.mention(room, member, text)
                    expected.append(text)
                    if text.startswith("Open"):
                        profile.woken(text)
                assert profile.history(room) == expected


def test_updated_files_have_the_structure_of_new_ones(released):
    with short_socket_dir() as root:
        profile = Profile(root)
        with profile.server():
            for profile.sources in (released, []):
                with profile.client():
                    profile.ask(STATIC, "register", **PROFILE)
                    profile.ask(STATIC, "create_room", name="Work")
            updated = profile.stores()
            for name in updated:
                (profile.dev.socket_path.parent / name).unlink()
            with profile.client():
                profile.ask(STATIC, "register", **PROFILE)
                profile.ask(STATIC, "create_room", name="Work")
            assert updated
            same_structure(updated, profile.stores())


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")
def test_a_worker_goes_on_after_the_update_and_after_a_way_back(released):
    with short_socket_dir() as root:
        profile = Profile(root)
        harnesses(root)
        controller = profile.config["bindings"][0] | {"harness": "codex"}
        profile.configure(bindings=[controller], installs=[install("workers")])
        profile.sources = released
        policy, workspace = root / "policy.json", root / "workspace"
        workspace.mkdir()

        def texts(word):
            rows = profile.ask(STATIC, "read_messages", room_id=room, limit=100)["messages"]
            return [row for row in rows if word in row["text"]]

        @contextmanager
        def workers(name):
            with launch(profile.dev, policy, root / f"{name}.log", prepend=profile.sources):
                yield

        with profile.server():
            with profile.client():
                profile.ask(STATIC, "register", **PROFILE)
                room = profile.ask(STATIC, "create_room", name="Work", rules="Rules", protocol="Protocol")["room_id"]
                version = profile.ask(STATIC, "get_board", room_id=room)["version"]
                profile.ask(STATIC, "ack_board", room_id=room, version=version)
                granted = profile.command(
                    "--install", "workers", "--lead", *STATIC, "--room", room, "--workspace", workspace,
                    "--quota", "1", "--homes", root, "--allow", "codex", "--output", policy,
                    group=("workers", "authorize"), env={"PATH": str(root / "bin")})
                assert granted.returncode == 0, granted.stderr
                chosen = json.loads(policy.read_text())["harnesses"]["codex"]["executable"]
                assert chosen.startswith(str(root)), "only the stand-in may run"
            with workers("before"):
                profile.ask(STATIC, "create_task", room_id=room, title="[spawn:codex] Review code",
                            description="test task marker", client_task_id="task")
                until(lambda: texts("FIRST"), "the release's worker did not answer")
                (first,) = texts("FIRST")
                # The release writes this after the whole first turn, so a moment after the answer is in the room.
                # If it ends before that, the worker isn't restored: a case of its own (#1095).
                until(lambda: '"worker_supervisor": "active"' in (root / "before.log").read_text(),
                      "the release did not record the worker as active")
            for start, profile.sources in enumerate(([], released, []), 1):
                with workers(f"start{start}"):
                    profile.ask(STATIC, "send_message", room_id=room, client_message_id=f"follow {start}",
                                text="follow-up marker", mention_member_id=first["sender_member_id"])
                    until(lambda: len(texts("SECOND")) == start, f"the worker did not answer at start {start}")  # noqa: B023
                    # The same member answers, and the harness still has the same conversation.
                    assert {(row["sender_member_id"], row["text"].replace("SECOND", "FIRST")) for row in texts("SECOND")
                            } == {(first["sender_member_id"], first["text"])}
            updated = profile.stores()
            for name in updated:
                (profile.dev.socket_path.parent / name).unlink()
            with workers("new"):
                pass
            same_structure({name: updated[name] for name in updated if "workers" in name},
                           {name: lines for name, lines in profile.stores().items() if "workers" in name})
