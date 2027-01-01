"""What an answer settles for an invitation, on the real page, Client and Server (#1015).

The page keeps the request key of an invitation while nobody knows whether it arrived,
and drops it once an answer settles the request. The queue's own word decides
(docs/modules/client-console.md):

| What the queue says | `can_retry` | Key | What the page says |
| --- | --- | --- | --- |
| `refused` | any | goes | "The invitation was refused." plus the reason: `refusalReason`, otherwise the known text for that code |
| `confirmed`, but no result to show | any | goes | "The invitation was sent, but its result can't be shown. Do not send it again." |
| `never_sent` or `temporary` | `true` | stays | "The invitation was not sent. A retry repeats the same request." |
| `never_sent` or `temporary` | `false` | goes | "The invitation was not sent." |
| `unknown` | `true` | stays | "TeamUp could not confirm the request. A retry repeats the same request." |
| `unknown` | `false` | goes | "TeamUp can't find out whether the invitation arrived. Check the pending invitations before you send a new one." The page also reloads that list. |

Unless the invitation was refused or confirmed, only `can_retry` decides whether the key
stays.

Without a word from the queue the page never says "refused": a code that ends the
request drops the key and shows only the known text for that code; an unsent code keeps
the key; everything else keeps the key with neutral words. A final answer sends nothing
by itself: a person who presses again sends a new request with a new key.

The page is the console's own console-focused-rooms.mjs, driven by
_focused_room_page.mjs against the real Console listener of a real Client, which talks
to a real Server through a relay that can lose one answer. page_relay stands in only for
answers the real Client does not produce in a single run; each case says which.
"""

import json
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
# The sentences of the table.
UNCONFIRMED = "TeamUp could not confirm the request. A retry repeats the same request."
NOT_SENT = "The invitation was not sent."
NOT_SENT_RETRY = NOT_SENT + " A retry repeats the same request."
REFUSED = "The invitation was refused."
SENT_NO_RESULT = (
    "The invitation was sent, but its result can't be shown. Do not send it again."
)
CLOSED = (
    "TeamUp can't find out whether the invitation arrived. "
    "Check the pending invitations before you send a new one."
)
# The page's known text for a code (console-focused-rooms.mjs `failures`) and for a
# refusal reason (console-hidden-rooms.mjs `reasons`).
KNOWN = {
    "conflict": "The room, lease or request changed. Review the current state and try again.",
    "forbidden": "This session no longer leads the room.",
    "not_found": "The room or member is unavailable to the selected session.",
    "room_archived": "This room is archived.",
}
REASON = "This account created the room, so it always stays on the list."
# Dispositions the Client publishes (ipc.command_disposition).
CONFIRMED = {"state": "confirmed", "reason": "confirmed", "holds_slot": False, "can_retry": False}
NEVER_SENT = {"state": "never_sent", "reason": "not_sent", "holds_slot": True, "can_retry": True}
# What the queue answers for an entry it blocked itself and never sent.
BLOCKED = {
    "state": "refused", "reason": "membership_changed", "holds_slot": False,
    "can_retry": False,
}
REFUSAL = {"state": "refused", "reason": "server_conflict", "holds_slot": False, "can_retry": False}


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
    maps a request to ``(nth, step)``: the step runs once the Console answered the
    nth such request, before the page sees the answer. Each applies once; everything
    else is forwarded.
    """
    host = str(console.base_url).split("://", 1)[1]
    upstream = httpx.Client(base_url=str(console.base_url), timeout=60, trust_env=False)
    state = SimpleNamespace(
        answer=dict(answer or {}),
        edit=dict(edit or {}),
        after=dict(after or {}),
        seen={},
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
            state.seen[request] = state.seen.get(request, 0) + 1
            if request in state.after:
                nth, step = state.after[request]
                if state.seen[request] == nth:
                    del state.after[request]
                    step()
            self._send(response.status_code, payload)

        def _send(self, status, payload):
            with suppress(BrokenPipeError, ConnectionResetError):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    class _Server(ThreadingHTTPServer):
        # A Client connects to this as its Server, and a start opens many connections at once;
        # the default backlog of 5 loses the excess.
        request_queue_size = 128

    with _Server(("127.0.0.1", 0), Handler) as listener:
        listener.daemon_threads = True
        thread = Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(origin=f"http://127.0.0.1:{listener.server_port}")
        finally:
            listener.shutdown()
            thread.join(timeout=5)
            upstream.close()


def press(console, session, room, steps, name="Investigation", origin=None, stale=None):
    """Run the real page against the Console listener; return what it showed and sent."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required to run the console page"
    plan = json.dumps(
        {
            "session": session,
            "room": room,
            "name": name,
            "steps": steps,
            **({"stale": stale} if stale else {}),
        }
    )
    result = subprocess.run(
        [node, str(DRIVER), str(PAGE), origin or str(console.base_url).rstrip("/"), plan],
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


def answers(page, method, path):
    return [call for call in page["calls"] if call[:2] == [method, path]]


def invitations_of(stack, room):
    return stack.api.call(
        "GET", f"/v1/rooms/{room}/invitations", stack.member.token
    )["invitations"]


def invites(stack, room):
    return sorted(
        (row["invitee_member_id"], row["status"]) for row in invitations_of(stack, room)
    )


def private_room_with_a_member(stack):
    """A private room whose guest joined through an invitation made outside the page."""
    room = stack.api.create_room(stack.member, name="Release", visibility="private")
    stack.api.read_and_ack_board(stack.member, room)
    stack.api.call(
        "POST",
        f"/v1/rooms/{room}/invitations",
        stack.member.token,
        json={"member_id": stack.guest.member_id, "client_request_id": "setup"},
    )
    stack.api.join(stack.guest, room)
    return room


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
        # A child room is not a queue command: the Client answers unavailable, with no word.
        answer = answers(page, "POST", "/api/child-rooms")[0]
        assert answer[2:4] == [503, "unavailable"] and answer[4] is None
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
        assert page["steps"][0]["inviteStatus"] == UNCONFIRMED
        # The queue's own word for an ordinary lost answer: unknown, and retryable.
        answer = answers(page, "POST", INVITATIONS)[0]
        assert answer[2:4] == [503, "command_outcome_unknown"]
        assert answer[4]["state"] == "unknown" and answer[4]["can_retry"] is True
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        # The queue recovered the exact original request instead of sending another.
        commands = stack.relay.calls(COMMANDS, "POST")
        assert [command.operation_id for command in commands] == [
            commands[0].operation_id
        ] * 2
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]
        # The person now learns that the invitation arrived.
        assert page["steps"][1]["inviteStatus"] == "Invitation sent to Guest."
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
        assert page["steps"][2]["inviteStatus"] == "Invitation sent to Guest."


def test_one_press_sends_one_invitation(ws):
    """The plain case stays as it is today."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            page = press(console, session, room, ["invite"])
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]
        assert page["steps"][0]["inviteStatus"] == "Invitation sent to Guest."
        assert page["steps"][0]["pendingHidden"] is False
        assert len(page["steps"][0]["pending"]) == 1


def test_an_unknown_answer_without_a_disposition_keeps_the_key(ws):
    """An older Client names no disposition: nothing is known, so the key stays."""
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
        assert page["steps"][0]["inviteStatus"] == UNCONFIRMED
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        commands = stack.relay.calls(COMMANDS, "POST")
        assert [command.operation_id for command in commands] == [
            commands[0].operation_id
        ] * 2
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]
        assert page["steps"][1]["inviteStatus"] == "Invitation sent to Guest."


def test_a_code_the_page_does_not_know_keeps_the_key(ws):
    """A code from a newer Client, without a disposition: the key stays, the words are neutral."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: no Client of today sends this code.
            with page_relay(
                console,
                answer={("POST", INVITATIONS): {"state": "a_code_from_a_newer_client"}},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        assert page["steps"][0]["inviteStatus"] == UNCONFIRMED
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        # The repeated request went through: the Server created the invitation.
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]
        assert page["steps"][1]["inviteStatus"] == "Invitation sent to Guest."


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
        assert page["steps"][0]["inviteStatus"] == NOT_SENT_RETRY
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        # The second press is the same request, and the Server created one invitation.
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]
        assert page["steps"][1]["inviteStatus"] == "Invitation sent to Guest."


def test_an_earlier_request_that_is_not_settled_keeps_the_key(ws):
    """The queue holds an unconfirmed invitation: every press repeats its own key."""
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
                        f"invite:{stack.guest.member_id}",
                        f"invite:{other.member_id}",
                    ],
                )
            assert paused.kind == "invite"
        first, second, third, fourth = sent(page, INVITATIONS)
        # The second press is another request, and the queue has not settled the first.
        assert second["body"]["member_id"] == other.member_id
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        waiting = answers(page, "POST", INVITATIONS)[1]
        assert waiting[2:4] == [503, "command_pending"]
        assert waiting[4]["state"] == "temporary" and waiting[4]["can_retry"] is True
        assert page["steps"][1]["inviteStatus"] == NOT_SENT_RETRY
        # The first person's key survived the second person's press, and both arrive.
        assert third["body"]["client_request_id"] == first["body"]["client_request_id"]
        assert fourth["body"]["client_request_id"] == second["body"]["client_request_id"]
        assert invites(stack, room) == sorted(
            [(stack.guest.member_id, "pending"), (other.member_id, "pending")]
        )
        assert page["steps"][2]["inviteStatus"] == "Invitation sent to Guest."
        assert page["steps"][3]["inviteStatus"] == "Invitation sent to Other."


def test_a_closed_request_drops_the_key_and_says_where_to_look(ws):
    """The queue cannot recover the request any more: the key goes and the page advises."""
    with focused_stack(ws, server_args=("--allow-private-rooms",)) as stack:
        room = private_room_with_a_member(stack)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # The first answer is lost; after the second one the invitee leaves the room,
            # so that the third press has its cause fixed.
            with (
                stack.relay.pause_exchange(COMMANDS, "POST", drop=True) as paused,
                page_relay(
                    console,
                    after={("POST", INVITATIONS): (2, lambda: stack.api.call(
                        "POST", f"/v1/rooms/{room}/leave", stack.guest.token
                    ))},
                ) as relay,
            ):
                page = press(
                    console, session, room, ["invite"] * 3, origin=relay.origin
                )
            assert paused.kind == "invite"
        first, second, third = sent(page, INVITATIONS)
        assert page["steps"][0]["inviteStatus"] == UNCONFIRMED
        # The second press repeated the first, and the queue closed the request.
        assert second["body"]["client_request_id"] == first["body"]["client_request_id"]
        closed = answers(page, "POST", INVITATIONS)[1]
        assert closed[2:4] == [503, "command_outcome_unknown"]
        assert closed[4]["state"] == "unknown" and closed[4]["can_retry"] is False
        assert page["steps"][1]["inviteStatus"] == CLOSED
        # The page reads the pending invitations again, so that the advice can be followed.
        posts = [
            index
            for index, call in enumerate(page["calls"])
            if call[:2] == ["POST", INVITATIONS]
        ]
        assert any(
            call[:2] == ["GET", INVITATIONS]
            for call in page["calls"][posts[1] + 1 : posts[2]]
        )
        # The third press is a new request, and it arrives.
        assert third["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert page["steps"][2]["inviteStatus"] == "Invitation sent to Guest."
        assert invites(stack, room) == sorted(
            [(stack.guest.member_id, "accepted"), (stack.guest.member_id, "pending")]
        )


def test_a_refusal_drops_the_key_and_a_later_press_works(ws):
    """The Server refused, the cause is fixed, and the second press is a new request."""
    with focused_stack(ws, server_args=("--allow-private-rooms",)) as stack:
        room = private_room_with_a_member(stack)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # When the refusal has reached the page, the invitee leaves the room: the
            # cause of the refusal is fixed before the person presses again.
            with page_relay(
                console,
                after={("POST", INVITATIONS): (1, lambda: stack.api.call(
                    "POST", f"/v1/rooms/{room}/leave", stack.guest.token
                ))},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        assert page["steps"][0]["inviteStatus"] == REFUSED + " " + KNOWN["conflict"]
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        # The new request works: the Server created the invitation.
        assert invites(stack, room) == sorted(
            [(stack.guest.member_id, "accepted"), (stack.guest.member_id, "pending")]
        )
        assert page["steps"][1]["inviteStatus"] == "Invitation sent to Guest."


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"state": "forbidden", "disposition": {**REFUSAL, "reason": "forbidden"}},
         REFUSED + " " + KNOWN["forbidden"]),
        ({"state": "room_archived", "disposition": {**REFUSAL, "reason": "access_lost"}},
         REFUSED + " " + KNOWN["room_archived"]),
        ({"state": "conflict", "reason": "creator", "disposition": REFUSAL},
         REFUSED + " " + REASON),
    ],
    ids=["forbidden", "room_archived", "reason"],
)
def test_a_refusal_says_why(ws, answer, expected):
    """A refusal keeps the Server's reason, or the known text for the code, beside it."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client sends these with a refused disposition only for
            # a request the Server refused; the reason of a hidden room is the page's own.
            with page_relay(console, answer={("POST", INVITATIONS): answer}) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        assert page["steps"][0]["inviteStatus"] == expected
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        # The new request went through: the Server created the invitation.
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]


def test_the_chosen_session_that_is_gone(ws):
    """The Console does not know the session: the page shows the code's text, never "refused"."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # The page keeps a session the Console no longer knows; the driver holds
            # that stale view, so that a second press can be seen.
            gone = session[:-1] + ("0" if session[-1] != "0" else "1")
            steps = [f"invite:{stack.guest.member_id}"] * 2
            page = press(console, session, room, steps, stale=gone)
        assert answers(page, "POST", INVITATIONS)[0][2:4] == [404, "not_found"]
        assert page["steps"][0]["inviteStatus"] == KNOWN["not_found"]
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert invitations_of(stack, room) == []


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
        assert page["steps"][0]["inviteStatus"] == SENT_NO_RESULT
        # A final answer locks nothing: the second press is a new request.
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]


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
        assert page["steps"][0]["inviteStatus"] == SENT_NO_RESULT
        # A final answer locks nothing: the second press is a new request.
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]


def test_a_request_the_client_refused_to_send_says_it_was_not_sent(ws):
    """A request the Client stopped before any send was not sent, and was not refused."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client answers private_transport_unavailable for a profile
            # that refuses private operations, which leaves this Console without a session.
            with page_relay(
                console,
                answer={("POST", INVITATIONS): {"state": "private_transport_unavailable"}},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        assert page["steps"][0]["inviteStatus"] == NOT_SENT
        # A final answer locks nothing: the second press is a new request.
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]


def test_a_blocked_entry_that_was_never_sent_starts_a_new_request(ws):
    """A blocked entry that was never sent: the page says so, and the next press is new."""
    with focused_stack(ws) as stack:
        room = stack.api.create_room(stack.member, name="Release")
        stack.api.read_and_ack_board(stack.member, room)
        with console_of(stack) as console:
            session = console_session_id(console, stack.member)
            # Stand-in: the real Client answers command_blocked with a refused word for
            # an entry an earlier event blocked, which a first press cannot produce.
            with page_relay(
                console,
                answer={("POST", INVITATIONS): {
                    "state": "command_blocked", "disposition": BLOCKED,
                }},
            ) as relay:
                page = press(
                    console, session, room, ["invite", "invite"], origin=relay.origin
                )
        assert page["steps"][0]["inviteStatus"] == NOT_SENT
        assert "refused" not in page["steps"][0]["inviteStatus"].lower()
        first, second = sent(page, INVITATIONS)
        assert second["body"]["client_request_id"] != first["body"]["client_request_id"]
        # The new request went through: the Server created the invitation.
        assert invites(stack, room) == [(stack.guest.member_id, "pending")]
