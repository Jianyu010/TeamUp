"""A lost answer and the final answers for a child room or an invitation (#1015).

The Server creates the child room or the invitation, the answer is lost on its way back
to the Client, and the person presses again. The second press has to be the same request:
the page keeps the request key while it does not know the outcome (console-focused-rooms.mjs),
the Server answers an identical child-room retry with the same room, and the Client's
room-command queue recovers an invitation's exact original request. A key is dropped after
a success, so a later press is a new request.

The same page has to tell what an answer settled. While the key is kept it says that a
retry repeats the same request; after a final answer it says what happened: the request
was refused, or it was sent but its result cannot be shown, or it was never sent. A
confirmed receipt wins over an older error code, and a request the Client stopped locally
was not sent rather than refused. A final answer sends nothing by itself; a person who
presses again sends a new request with a new key, and the Server and the queue decide.

The page is the console's own console-focused-rooms.mjs, driven by
_focused_room_page.mjs against the real Console listener of a real Client, which talks
to a real Server through a relay that can lose one answer. page_relay stands in only for
answers the real Client does not produce in a single run; each case says which.
"""

import json
import re
import shutil
import subprocess
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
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
INVITATIONS = "/api/room-invitations"
RETRY = "A retry repeats the same request."
# Dispositions the Client publishes (ipc.command_disposition).
CONFIRMED = {"state": "confirmed", "reason": "confirmed", "holds_slot": False, "can_retry": False}
NEVER_SENT = {"state": "never_sent", "reason": "not_sent", "holds_slot": True, "can_retry": True}
BLOCKED = {"state": "never_sent", "reason": "not_sent", "holds_slot": False, "can_retry": False}


@contextmanager
def focused_stack(ws, server_args=()):
    """A real Server behind a relay, and one Client profile with a member and a guest."""
    server = Server(ws, {}, server_args=server_args)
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
            login_key=key,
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


@contextmanager
def page_relay(console, *, answer=None, edit=None, after=None):
    """A relay in front of the Console listener that can replace one answer.

    ``answer`` maps a request to a body answered without reaching the Console;
    ``edit`` maps a request to a change made to the Console's own answer; ``after``
    maps a request to a step taken once the Console answered it, before the page
    sees the answer. Each applies to the first matching request only; everything
    else is forwarded.
    """
    host = str(console.base_url).split("://", 1)[1]
    upstream = httpx.Client(base_url=str(console.base_url), timeout=60, trust_env=False)
    state = SimpleNamespace(
        answer=dict(answer or {}), edit=dict(edit or {}), after=dict(after or {})
    )

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self._forward()

        do_POST = do_GET

        def _forward(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else None
            request = (self.command, self.path.split("?")[0])
            if request in state.answer:
                self._send(503, json.dumps(state.answer.pop(request)).encode())
                return
            headers = {
                "Authorization": self.headers["Authorization"],
                "Host": host,
                "Origin": f"http://{host}",
                **({"Content-Type": "application/json"} if body is not None else {}),
            }
            response = upstream.request(
                self.command, self.path, content=body, headers=headers
            )
            payload = response.content
            if request in state.edit:
                payload = json.dumps(state.edit.pop(request)(response.json())).encode()
            if request in state.after:
                state.after.pop(request)()
            self._send(response.status_code, payload)

        def _send(self, status, payload):
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener:
        listener.daemon_threads = True
        thread = Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(origin=f"http://127.0.0.1:{listener.server_port}")
        finally:
            listener.shutdown()
            thread.join(timeout=5)
            upstream.close()


def press(console, session, room, steps, name="Investigation", origin=None):
    """Run the real page against the Console listener; return what it showed and sent."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required to run the console page"
    plan = json.dumps({"session": session, "room": room, "name": name, "steps": steps})
    result = subprocess.run(
        [
            node,
            str(DRIVER),
            str(PAGE),
            origin or str(console.base_url).rstrip("/"),
            plan,
        ],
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


def says_refused(status):
    return re.search(r"\brefused\b", status, re.IGNORECASE) is not None


def says_not_sent(status):
    return re.search(r"\bnot sent\b", status, re.IGNORECASE) is not None


def says_result_unavailable(status):
    return (
        "result" in status.lower()
        and re.search(r"unavailable|can(?:no|')?t be shown", status, re.IGNORECASE) is not None
        and re.search(r"do not (?:resend|send it again)", status, re.IGNORECASE)
        is not None
    )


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
        first, second = sent(page, INVITATIONS)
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
        first, second = sent(page, INVITATIONS)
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


def test_an_unknown_answer_without_a_disposition_keeps_the_key(ws):
    """An older Client names no disposition: nobody knows whether the invitation arrived."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # The real Client answers command_outcome_unknown with a disposition;
            # the stand-in takes only that field out of its answer.
            with (
                stack.relay.pause_exchange(COMMANDS, "POST", drop=True) as paused,
                page_relay(
                    console,
                    edit={("POST", INVITATIONS): lambda answer: {
                        key: value for key, value in answer.items() if key != "disposition"
                    }},
                ) as relay,
            ):
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
            assert paused.kind == "invite"
        first, second = sent(page, INVITATIONS)
        assert RETRY in page["steps"][0]["inviteStatus"]
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        commands = stack.relay.calls(COMMANDS, "POST")
        assert [command.operation_id for command in commands] == [
            commands[0].operation_id
        ] * 2
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]
        assert page["steps"][1]["inviteStatus"].startswith("Invitation sent to Guest")


def test_an_unsent_request_that_keeps_its_place_keeps_the_key(ws):
    """The request was not sent and still holds its place: the retry is the same request."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client answers this only when its send fails before
            # the request is written, which a first press cannot reach on its own.
            with page_relay(
                console,
                answer={("POST", INVITATIONS): {
                    "state": "command_not_sent", "disposition": NEVER_SENT,
                }},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        first, second = sent(page, INVITATIONS)
        assert RETRY in page["steps"][0]["inviteStatus"]
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        # The second press is the same request, and the Server created one invitation.
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]
        assert page["steps"][1]["inviteStatus"].startswith("Invitation sent to Guest")


def test_a_refusal_drops_the_key_and_a_later_press_works(ws):
    """The Server refused, the cause is fixed, and the second press is a new request."""
    with focused_stack(ws, server_args=("--allow-private-rooms",)) as stack:
        room = stack.api.create_room(stack.member, name="Release", visibility="private")
        stack.api.read_and_ack_board(stack.member, room)
        stack.api.call(
            "POST",
            f"/v1/rooms/{room}/invitations",
            stack.member.token,
            json={"member_id": stack.guest.member_id, "client_request_id": "setup"},
        )
        stack.api.join(stack.guest, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # When the refusal has reached the page, the invitee leaves the room: the
            # cause of the refusal is fixed before the person presses again.
            with page_relay(
                console,
                after={("POST", INVITATIONS): lambda: stack.api.call(
                    "POST", f"/v1/rooms/{room}/leave", stack.guest.token
                )},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        status = page["steps"][0]["inviteStatus"]
        assert says_refused(status), status
        assert RETRY not in status, status
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        # The new request works: the Server created the invitation.
        assert sorted(row["status"] for row in invitations_of(stack, room)) == [
            "accepted",
            "pending",
        ]
        assert page["steps"][1]["inviteStatus"].startswith("Invitation sent to Guest")


@pytest.mark.parametrize(
    "disposition", [None, CONFIRMED], ids=["without-disposition", "confirmed"]
)
def test_a_confirmed_result_that_is_not_available_drops_the_key(ws, disposition):
    """The request was sent and its result cannot be shown: no key, and advice not to resend."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client answers this after a concurrent receipt or a
            # binding that changed while the request ran.
            answer = {"state": "command_result_unavailable"}
            if disposition is not None:
                answer["disposition"] = disposition
            with page_relay(console, answer={("POST", INVITATIONS): answer}) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        status = page["steps"][0]["inviteStatus"]
        assert says_result_unavailable(status), status
        assert RETRY not in status, status
        # A final answer locks nothing: the second press is a new request.
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]


@pytest.mark.parametrize("state", ["command_outcome_unknown", "unavailable"])
def test_a_confirmed_disposition_ends_the_request(ws, state):
    """A receipt that won against an older error code settles the request."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client answers this when a concurrent attempt's
            # receipt wins against the refusal of this one (_room_commands.py).
            with page_relay(
                console,
                answer={("POST", INVITATIONS): {
                    "state": state, "disposition": CONFIRMED,
                }},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        status = page["steps"][0]["inviteStatus"]
        assert says_result_unavailable(status), status
        assert RETRY not in status, status
        # A final answer locks nothing: the second press is a new request.
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]


@pytest.mark.parametrize(
    "answer",
    [
        {"state": "command_blocked", "disposition": BLOCKED},
        {"state": "private_transport_unavailable"},
    ],
    ids=["blocked-command", "private-transport-unavailable"],
)
def test_a_request_that_was_not_sent_says_so(ws, answer):
    """A request the Client stopped before any send was not sent, and was not refused."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client answers command_blocked for a command an earlier
            # event blocked, and private_transport_unavailable for a profile that refuses
            # private operations, which leaves this Console without a session.
            with page_relay(console, answer={("POST", INVITATIONS): answer}) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        status = page["steps"][0]["inviteStatus"]
        assert says_not_sent(status), status
        assert not says_refused(status), status
        assert RETRY not in status, status
        # A final answer locks nothing: the second press is a new request.
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert [
            (row["invitee_member_id"], row["status"])
            for row in invitations_of(stack, room)
        ] == [(stack.guest.member_id, "pending")]


def test_an_earlier_request_that_is_not_settled_keeps_the_key(ws):
    """The queue holds an unconfirmed invitation: a press for another member keeps its key."""
    with focused_stack(ws) as stack:
        other = stack.api.enroll(
            stack.login_key, "Other", harness="other-harness", session="other-session"
        )
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            with stack.relay.pause_exchange(COMMANDS, "POST", drop=True) as paused:
                page = press(
                    console,
                    session,
                    room,
                    [
                        f"invite:{stack.guest.member_id}",
                        f"invite:{other.member_id}",
                        f"invite:{other.member_id}",
                    ],
                )
            assert paused.kind == "invite"
        first, second, third = sent(page, INVITATIONS)
        # The second press is another request, and the queue has not settled the first.
        assert second["body"]["member_id"] == other.member_id
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert [INVITATIONS, 503, "command_pending"] in page["calls"]
        assert RETRY in page["steps"][1]["inviteStatus"]
        # The key of the request that was not queued stays: pressing again repeats it.
        assert third["body"]["client_request_id"] == second["body"]["client_request_id"]
