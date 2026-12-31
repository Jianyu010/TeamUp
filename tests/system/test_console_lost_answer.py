"""A lost answer for a child room or an invitation, on the real page, Client and Server (#1015).

The Server creates the child room or the invitation, the answer is lost on its way back
to the Client, and the person presses again. The second press has to be the same request:
the page keeps the request key while it does not know the outcome (console-focused-rooms.mjs),
the Server answers an identical child-room retry with the same room, and the Client's
room-command queue recovers an invitation's exact original request. A key is dropped after
a success, so a later press is a new request.

The page is the console's own console-focused-rooms.mjs, driven by
_focused_room_page.mjs against the real Console listener of a real Client, which talks
to a real Server through a relay that can lose one answer.
"""

import json
import shutil
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

from teamup_server.collaboration import Collaboration

from tests._env import allow, minimal_env
from tests.scenarios._room_sync import LoopbackRelay, console_session_id
from tests.scenarios._scenario_browser import console_listener, console_login
from tests.scenarios._stack import Api, Developer, Server, new_secret

PAGE = (
    Path(__file__).resolve().parents[2]
    / "client/shared/src/teamup_client/console/console-focused-rooms.mjs"
)
DRIVER = Path(__file__).with_name("_focused_room_page.mjs")
COMMANDS = "/v1/room-commands"


@contextmanager
def focused_stack(ws):
    """A real Server behind a relay, and one Client profile with a member and a guest."""
    server = Server(ws, {})
    password = new_secret()
    Collaboration(server.db, {}).create_account("owner", password)
    server.start()
    with LoopbackRelay(server) as relay, closing(Api(server.url, trust_env=False)) as api:
        key = api.call(
            "POST", "/v1/auth/login", json={"username": "owner", "password": password}
        )["access_token"]
        developer = Developer(
            ws, "owner", relay, bin_dir=server.bin_dir, credentials=False, notify=False
        )
        binding = developer.bindings[0]
        member = api.enroll(
            key,
            "Owner",
            harness=binding["harness_instance_id"],
            session=binding["session_key"],
            token=binding["member_token"],
        )
        guest = api.enroll(key, "Guest", harness="guest-harness", session="guest-session")
        yield SimpleNamespace(
            api=api,
            relay=relay,
            developer=developer,
            member=member,
            guest=guest,
            account="owner",
            password=password,
        )


@contextmanager
def console_of(stack):
    """The real Console listener of the stack's Client, signed in."""
    with console_listener(stack.developer) as (console, _):
        console_login(console, stack.account, stack.password)
        yield console


def press(console, session, room, steps, name="Investigation"):
    """Run the real page against the Console listener; return what it showed and sent."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required to run the console page"
    plan = json.dumps({"session": session, "room": room, "name": name, "steps": steps})
    result = subprocess.run(
        [node, str(DRIVER), str(PAGE), str(console.base_url).rstrip("/"), plan],
        env=minimal_env({"TEAMUP_CONSOLE_AUTHORIZATION": console.headers["Authorization"]}),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=allow(180),
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def sent(page, path):
    return [write for write in page["writes"] if write["path"] == path]


def invitations_of(stack, room):
    return stack.api.call(
        "GET", f"/v1/rooms/{room}/invitations", stack.member.token
    )["invitations"]


def test_a_lost_answer_leaves_one_child_room(ws):
    """The Server created the child room, the answer was lost, the person presses again."""
    with focused_stack(ws) as stack:
        parent = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, parent)
        children = f"/v1/rooms/{parent}/children"
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            with stack.relay.pause_exchange(children, "POST", drop=True) as paused:
                page = press(console, session, parent, ["create", "create"])
            assert paused.reached.is_set()
        rooms = stack.api.call("GET", children, stack.member.token)["rooms"]
        assert [room["name"] for room in rooms] == ["Investigation"]
        first, second = sent(page, "/api/child-rooms")
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        # The Server answered both presses; the second one repeated the first.
        assert len(stack.relay.calls(children, "POST")) == 2
        assert page["steps"][1]["status"].startswith("Investigation was created")
        assert len(page["steps"][1]["children"]) == 1


def test_a_lost_answer_keeps_the_key_of_an_invitation(ws):
    """The invitation was created, the answer was lost: the second press is the same one."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            with stack.relay.pause_exchange(COMMANDS, "POST", drop=True) as paused:
                page = press(console, session, room, ["invite", "invite"])
            assert paused.kind == "invite"
        first, second = sent(page, "/api/room-invitations")
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        # The queue recovered the exact original request instead of sending another.
        commands = stack.relay.calls(COMMANDS, "POST")
        assert [command.operation_id for command in commands] == [
            commands[0].operation_id
        ] * 2
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]
        # The person now learns that the invitation arrived.
        assert page["steps"][1]["inviteStatus"].startswith("Invitation sent to Guest")
        assert page["steps"][1]["pendingHidden"] is False
        assert len(page["steps"][1]["pending"]) == 1


def test_a_sent_invitation_drops_its_key(ws):
    """After a success the key is dropped: a revoked invitation can be sent again."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            page = press(console, session, room, ["invite", "revoke", "invite"])
        first, second = sent(page, "/api/room-invitations")
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert sorted(row["status"] for row in invitations_of(stack, room)) == [
            "pending",
            "revoked",
        ]
        assert page["steps"][2]["inviteStatus"].startswith("Invitation sent to Guest")


def test_one_press_sends_one_invitation(ws):
    """The plain case stays as it is today."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            page = press(console, session, room, ["invite"])
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]
        assert page["steps"][0]["inviteStatus"].startswith("Invitation sent to Guest")
        assert page["steps"][0]["pendingHidden"] is False
        assert len(page["steps"][0]["pending"]) == 1
