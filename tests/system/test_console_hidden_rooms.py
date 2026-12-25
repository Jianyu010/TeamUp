"""The Console's hidden-room routes and directory rule on a real Server (#795).

Contract: docs/modules/client-console.md, "Hidden rooms".
"""

from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.scenarios._room_sync import COMMANDS, console_session_id, room_sync_stack
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import allow, new_secret, wait_for
from tests.system.test_console_reads_after_leaving import (
    loopback_console,
    posix_only,
    private_console,
)

CREATE, LIST = "/api/hidden-rooms", "/api/room-visible-to"


def hidden_server_args(ws):
    return ("--allow-private-rooms", "--reconciliation-ledger", str(ws.path("reconciliation.jsonl")))


class Page:
    """What the page does: reads with the launch credential and writes with its Origin."""

    def __init__(self, console, session):
        self.console, self.session = console, session
        self.origin = {"Origin": str(console.base_url).rstrip("/")}

    def workspace(self):
        return self.console.get("/api/workspace").json()

    def room(self, room_id):
        return next((room for room in self.workspace()["rooms"] if room["id"] == room_id), None)

    def create(self, **body):
        answer = self.console.post(CREATE, headers=self.origin, params={"session": self.session}, json=body)
        return answer.status_code, answer.json()

    def change(self, action, room_id, username):
        answer = self.console.post(
            f"{LIST}/{action}", headers=self.origin, params={"room": room_id}, json={"username": username}
        )
        return answer.status_code, answer.json()

    def visible_to(self, room_id):
        return self.console.get(LIST, params={"session": self.session, "room": room_id}).json()


def account_token(stack, username, password):
    return stack.api.call("POST", "/v1/auth/login", json={"username": username, "password": password})["access_token"]


@pytest.mark.parametrize("listener", [
    pytest.param(loopback_console, id="loopback"),
    pytest.param(private_console, id="private", marks=posix_only),
])
def test_a_person_creates_reads_widens_and_narrows_a_hidden_room(ws, listener):
    with room_sync_stack(ws, server_args=hidden_server_args(ws)) as stack:
        account_cli(stack.relay.upstream, "create", "third", password=new_secret())
        with listener(stack) as console:
            page = Page(console, console_session_id(console, stack.reader))
            (session,) = [s for s in page.workspace()["sessions"] if s["id"] == page.session]
            assert session["hidden_rooms"] is True

            status, created = page.create(name="Quiet work", visible_to=["writer"], rules="Be kind")
            assert (status, created["state"]) == (200, "ready")
            assert created["visible_to_enabled"] is True and created["visible_to"] == ["reader", "writer"]
            room_id = created["room_id"]
            shown = page.room(room_id)
            assert shown["visible_to_enabled"] is True and shown["memberships"], shown
            listed = page.visible_to(room_id)
            assert listed["state"] == "ready" and listed["can_grant"] is True
            assert {item["username"]: item["source"] for item in listed["accounts"]} == {
                "reader": "creator", "writer": "grant",
            }
            assert all(item["fenced"] is False for item in listed["accounts"])

            # The Server's refusals keep their documented reason; an unknown name is only invalid.
            assert page.change("grant", room_id, "third")[1]["state"] == "ready"
            assert page.visible_to(room_id)["visible_to"] == ["reader", "third", "writer"]
            assert page.change("grant", room_id, "nobody") == (422, {"state": "invalid_request"})
            assert page.change("revoke", room_id, "reader") == (409, {"state": "conflict", "reason": "creator"})
            assert page.change("revoke", room_id, "third")[1]["state"] == "ready"
            assert page.visible_to(room_id)["visible_to"] == ["reader", "writer"]
            stack.api.join(stack.writer, room_id)
            assert page.change("revoke", room_id, "writer") == (409, {"state": "conflict", "reason": "has_members"})

            # A hidden room is the only kind this route makes.
            for body in ({"name": "Open"}, {"name": "Open", "visible_to": None},
                         {"name": "Open", "visible_to": [], "visibility": "public"},
                         {"name": "Open", "visible_to": ["x"] * 51}):
                assert page.create(**body)[0] == 400, body
            assert {room["id"] for room in page.workspace()["rooms"]} == {room_id}


def test_the_directory_shows_a_hidden_room_only_while_the_account_can_see_it(ws):
    with room_sync_stack(ws, server_args=hidden_server_args(ws)) as stack:
        own = account_token(stack, stack.writer_account, stack.writer_password)
        listed = stack.api.create_room(stack.writer, name="For the reader", visible_to=["reader"])
        other = stack.api.create_room(stack.writer, name="Not for the reader", visible_to=[])
        with stack.console(stack.first_reader) as console:
            page = Page(console, console_session_id(console, stack.reader))
            room = page.room(listed)
            assert room["visible_to_enabled"] is True and room["memberships"] == []
            assert page.room(other) is None
            # Only a member reads the list, and nothing tells the two rooms' refusals apart.
            assert page.visible_to(other) == {"state": "not_found"}
            assert page.change("grant", other, "reader") == (404, {"state": "not_found"})
            stack.api.call(
                "POST", f"/v1/account/rooms/{listed}/visible-to/revoke", own, json={"username": "reader"}
            )
            wait_for(lambda: page.room(listed) is None, timeout=8, what="the room to leave the Workspace")
            assert page.workspace()["directory_available"] is True


def test_without_its_ledger_the_server_offers_nothing_but_the_list_stays_readable(ws):
    with room_sync_stack(ws, server_args=hidden_server_args(ws)) as stack:
        with stack.console(stack.first_reader) as console:
            page = Page(console, console_session_id(console, stack.reader))
            room_id = page.create(name="Quiet work", visible_to=[])[1]["room_id"]
        stack.relay.upstream.server_args = ("--allow-private-rooms",)
        stack.relay.upstream.restart()
        with stack.console(stack.first_reader) as console:
            page = Page(console, console_session_id(console, stack.reader))
            assert not any("hidden_rooms" in session for session in page.workspace()["sessions"])
            before = {room["id"] for room in page.workspace()["rooms"]}
            assert before == {room_id}
            assert page.create(name="Second", visible_to=[]) == (409, {"state": "unsupported"})
            for action in ("grant", "revoke"):
                assert page.change(action, room_id, "writer") == (409, {"state": "unsupported"})
            assert page.visible_to(room_id)["visible_to"] == ["reader"]
            assert {room["id"] for room in page.workspace()["rooms"]} == before


def test_a_creation_whose_answer_was_lost_is_repeated_and_not_doubled(ws):
    with (
        room_sync_stack(ws, server_args=hidden_server_args(ws)) as stack,
        stack.console(stack.first_reader) as console,
    ):
        page = Page(console, console_session_id(console, stack.reader))
        entries = {"name": "Quiet work", "visible_to": ["writer"]}
        with stack.relay.pause_exchange(COMMANDS, "POST", drop=True) as lost, ThreadPoolExecutor(1) as pool:
            first = pool.submit(page.create, **entries)
            assert lost.reached.wait(allow(8)), "The Server never committed the creation"
            lost.release.set()
            assert first.result(timeout=allow(30)) == (503, {"state": "command_outcome_unknown"})
        status, again = page.create(**entries)
        (room,) = stack.api.call("GET", "/v1/rooms", stack.reader.token)["rooms"]
        assert (status, again["room_id"]) == (200, room["room_id"]), again
        # Once it is confirmed, the same entries are a new wish and make a new room.
        assert page.create(**entries)[1]["room_id"] != room["room_id"]
