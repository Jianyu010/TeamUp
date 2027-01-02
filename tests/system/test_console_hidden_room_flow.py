"""The Console's hidden-room routes and directory rule on a real Server (#795).

Contract: docs/modules/client-console.md, "Hidden rooms".
"""

import asyncio
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from teamup_client.ipc import call

from tests.scenarios._desktop_offline import live, read, sign_in
from tests.scenarios._room_sync import (
    COMMANDS,
    console_session_id,
    membership_id,
    room_sync_stack,
)
from tests.scenarios._scenario_browser import account_cli, console_listener
from tests.scenarios._stack import (
    Developer,
    allow,
    clean_env,
    command,
    new_secret,
    wait_for,
)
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

    def switch(self, action, room_id, revision):
        answer = self.console.post(
            f"{LIST}/{action}", headers=self.origin, params={"room": room_id}, json={"policy_revision": revision}
        )
        return answer.status_code, answer.json()

    def hide(self, room_id, revision):
        return self.switch("enable", room_id, revision)

    def unhide(self, room_id, revision):
        return self.switch("disable", room_id, revision)

    def visible_to(self, room_id):
        return self.console.get(LIST, params={"session": self.session, "room": room_id}).json()


def saved_rooms(developer):
    """The rooms of the Workspace that this profile saved for offline use."""
    path = developer.socket_path.with_name(f"{developer.socket_path.name}.console.sqlite3")
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT content FROM views WHERE path = '/api/workspace'").fetchall()
    return {room["id"] for (content,) in rows for room in json.loads(content)["rooms"]}


def notices_path(developer):
    return developer.socket_path.with_name(f"{developer.socket_path.name}.notices.sqlite3")


def marked(developer, member):
    """The rooms that the Client knows as hidden for one member."""
    with closing(sqlite3.connect(notices_path(developer))) as db:
        rows = db.execute(
            "SELECT room_id FROM room_kinds JOIN binding_members USING (binding_scope)"
            " WHERE hidden = 1 AND member_id = ?", (member.member_id,),
        ).fetchall()
    return {room for (room,) in rows}


@contextmanager
def attached_console(developer):
    """The Console of a running headless Client, opened as a desktop does: no one signs in to it."""
    argv, env = command("client", developer.bin_dir)
    endpoint = subprocess.run(
        [*argv, "console-endpoint", "--config", str(developer.config_path)],
        capture_output=True, text=True, env=clean_env() | env, timeout=allow(30), check=True,
    ).stdout.split()
    origin, bearer = endpoint[0].split("/#")
    with httpx.Client(
        base_url=origin, headers={"Authorization": f"Bearer {bearer}"}, timeout=21, trust_env=False,
        transport=httpx.HTTPTransport(uds=endpoint[1]) if len(endpoint) > 1 else None,
    ) as console:
        yield console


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


@pytest.mark.parametrize("allowed", [True, False], ids=["allowed", "switched-off"])
def test_a_person_hides_a_room_that_already_exists(ws, allowed):
    arguments = (*hidden_server_args(ws), *(("--allow-room-hiding",) if allowed else ()))
    with room_sync_stack(ws, server_args=arguments) as stack:
        room_id = stack.api.create_room(stack.reader, name="Open until now")
        stack.api.read_and_ack_board(stack.reader, room_id)
        child = stack.api.call(
            "POST", f"/v1/rooms/{room_id}/children", stack.reader.token,
            json={"name": "Side", "client_request_id": "side", "visibility": "public"},
        )["room_id"]

        def found():
            rooms = stack.api.call("GET", "/v1/room-directory", stack.writer.token)["rooms"]
            return {room["room_id"] for room in rooms} & {room_id, child}

        assert found() == {room_id, child}
        with loopback_console(stack) as console:
            page = Page(console, console_session_id(console, stack.reader))
            (session,) = [s for s in page.workspace()["sessions"] if s["id"] == page.session]
            assert session.get("room_hiding") is (True if allowed else None)
            if not allowed:
                assert page.hide(room_id, 1) == (409, {"state": "unsupported"})
                assert "visible_to_enabled" not in page.room(room_id)
                return
            assert page.hide(room_id, 1) == (409, {"state": "conflict"})  # the public child
            stack.api.call("POST", f"/v1/rooms/{child}/archive", stack.reader.token)
            assert page.hide(room_id, 9) == (409, {"state": "conflict"})
            assert found() == {room_id}
            status, hidden = page.hide(room_id, 1)
            assert (status, hidden["state"], hidden["visible_to"]) == (200, "ready", ["reader"])
            assert found() == set()
            wait_for(
                lambda: page.room(room_id).get("visible_to_enabled") is True, timeout=8, what="the Workspace to show it"
            )
            assert page.visible_to(room_id)["visible_to"] == ["reader"]
            assert page.hide(room_id, 2) == (409, {"state": "conflict"})  # it is hidden already


@pytest.mark.parametrize("allowed", [True, False], ids=["allowed", "switched-off"])
def test_a_person_opens_a_hidden_room_again(ws, allowed):
    """One operator switch covers hiding and opening. The running Client then clears its own mark of the room."""
    arguments = (*hidden_server_args(ws), *(("--allow-room-hiding",) if allowed else ()))
    with room_sync_stack(ws, server_args=arguments) as stack:
        room_id = stack.api.create_room(stack.reader, name="Hidden until now", visible_to=[])
        other = stack.api.create_room(stack.writer, name="Not the reader's", visible_to=["reader"])
        unseen = stack.api.create_room(stack.writer, name="Unseen", visible_to=[])

        def found():
            rooms = stack.api.call("GET", "/v1/room-directory", stack.writer.token)["rooms"]
            return {room["room_id"]: room for room in rooms}.get(room_id)

        assert found() is None
        with loopback_console(stack) as console:
            page = Page(console, console_session_id(console, stack.reader))
            (session,) = [s for s in page.workspace()["sessions"] if s["id"] == page.session]
            assert (session.get("room_hiding"), session.get("room_unhiding")) == ((True, True) if allowed else (None, None))
            if not allowed:
                assert page.unhide(room_id, 1) == (409, {"state": "unsupported"})
                assert found() is None
                return
            wait_for(lambda: room_id in marked(stack.first_reader, stack.reader), timeout=8, what="the mark")
            assert page.unhide(room_id, 9) == (409, {"state": "conflict"})
            assert page.unhide(other, 1) == (403, {"state": "forbidden"})  # listed, not trusted
            assert page.unhide(unseen, 1) == (404, {"state": "not_found"})
            assert found() is None
            status, opened = page.unhide(room_id, 1)
            assert (status, opened["state"], opened["visible_to_enabled"], opened["visibility"]) == (
                200, "ready", False, "private")
            assert found()["visibility"] == "private" and "visible_to_enabled" not in found()
            wait_for(
                lambda: "visible_to_enabled" not in page.room(room_id), timeout=8, what="the Workspace to show it"
            )
            assert page.unhide(room_id, opened["policy_revision"]) == (409, {"state": "conflict"})
            again = page.hide(room_id, opened["policy_revision"])
            assert (again[0], again[1]["visible_to"]) == (200, ["reader"])
            again = page.unhide(room_id, again[1]["policy_revision"])
            assert again[1]["state"] == "ready"
        client = stack.first_reader.start()  # a check runs as soon as its stream is open
        try:
            wait_for(
                lambda: marked(stack.first_reader, stack.reader) == {other}, timeout=20, what="the mark to be cleared"
            )
        finally:
            client.stop()


def test_one_headless_client_keeps_the_directories_of_two_accounts_apart(ws):
    """The saved account decides whose rooms can be found; what a session joined stays in view."""
    with room_sync_stack(ws, server_args=hidden_server_args(ws)) as stack:
        accounts = {
            stack.writer_account: account_token(stack, stack.writer_account, stack.writer_password),
            stack.account: account_token(stack, stack.account, stack.password),
        }
        both = Developer(
            ws, "both", stack.relay, bindings=2, bin_dir=stack.bin_dir, credentials=False, notify=False,
        )
        # The other account's session comes first, so the wrong rule would read its directory.
        members = [
            stack.api.enroll(
                accounts[account], f"Agent of {account}", harness=binding["harness_instance_id"],
                session=binding["session_key"], token=binding["member_token"],
                pinned=True,  # as a Client registers the bindings of its configuration
            )
            for account, binding in zip(accounts, both.bindings, strict=True)
        ]
        account_cli(stack.relay.upstream, "create", "third", password=new_secret())
        writers = stack.api.create_room(stack.writer, name="Only the writer", visible_to=[])
        shared = stack.api.create_room(stack.reader, name="Only the reader", visible_to=[])
        joined = stack.api.create_room(stack.writer, name="Joined by the writer's agent", visible_to=[])
        stack.api.join(members[0], joined)
        for account, found, kept_away in (
            (stack.account, shared, writers), (stack.writer_account, writers, shared),
        ):
            config = json.loads(both.config_path.read_text())
            both.config_path.write_text(json.dumps({**config, "account_token": accounts[account]}))
            both.start()
            try:
                for binding in both.bindings:  # Both agents work, whichever account is saved.
                    status = asyncio.run(call(both.socket_path, binding["binding_key"], "binding_status", {}))
                    assert status["state"] == "bound"
                with attached_console(both) as console:
                    for member in members:
                        console_session_id(console, member)
                    workspace = console.get("/api/workspace")
                    assert {room["id"] for room in workspace.json()["rooms"]} == {found, joined}, account
                    assert kept_away not in workspace.text
                    # A grant and a revoke act as the saved account, never as a session: the
                    # other account may change its room, and its session here does not help.
                    page = Page(console, None)
                    for action in ("grant", "revoke"):
                        assert page.change(action, found, "third")[1]["state"] == "ready", (account, action)
                        assert page.change(action, kept_away, "third") == (404, {"state": "not_found"}), account
            finally:
                both.stop()


@posix_only
def test_a_revoked_account_keeps_no_saved_entry_of_a_room_it_only_listed(ws):
    """The Console is closed, so the Client in service has to clean up the saved Workspace alone."""
    with room_sync_stack(ws, desktop=True, server_args=hidden_server_args(ws)) as stack:
        writer = account_token(stack, stack.writer_account, stack.writer_password)
        listed, joined = (
            stack.api.create_room(stack.writer, name=name, visible_to=["reader"]) for name in ("Listed", "Joined")
        )
        ordinary = stack.create_room(name="Ordinary")
        stack.api.join(stack.reader, joined)

        def saved(grant):
            with console_listener(stack.first_reader, desktop=True) as (console, _):
                return {room["id"] for room in read(console, "/api/workspace", grant)["rooms"]}

        with console_listener(stack.first_reader, desktop=True) as (console, _):
            grant = sign_in(console, stack)["offline_grant"]
            assert {room["id"] for room in live(console, grant)["rooms"]} == {listed, joined, ordinary}
        stack.relay.online.clear()
        assert saved(grant) == {listed, joined, ordinary}
        stack.api.call("POST", f"/v1/rooms/{joined}/leave", stack.reader.token)
        for room in (listed, joined):
            stack.api.call(
                "POST", f"/v1/account/rooms/{room}/visible-to/revoke", writer, json={"username": "reader"}
            )
        stack.relay.online.set()
        client = stack.first_reader.start()
        try:
            wait_for(lambda: saved_rooms(client) == {ordinary}, timeout=12, what="the saved Workspace to lose both rooms")
        finally:
            client.stop()
        stack.relay.online.clear()
        assert saved(grant) == {ordinary}


@posix_only
def test_a_listed_room_leaves_the_saved_workspace_although_the_session_that_read_it_retired(ws):
    """Another session of the account takes the check over; the account's last one ends it."""
    with room_sync_stack(ws, desktop=True, server_args=hidden_server_args(ws)) as stack:
        writer = account_token(stack, stack.writer_account, stack.writer_password)
        developer = stack.first_reader
        developer.bindings.append(developer._init_binding(1))
        config = json.loads(developer.config_path.read_text())
        config["bindings"] = developer.bindings
        developer.config_path.write_text(json.dumps(config))
        binding = developer.bindings[1]
        second = stack.api.enroll(
            account_token(stack, stack.account, stack.password), "Second",
            harness=binding["harness_instance_id"], session=binding["session_key"], token=binding["member_token"],
        )
        first, last = (
            stack.api.create_room(stack.writer, name=name, visible_to=["reader"]) for name in ("First", "Last")
        )
        ordinary = stack.create_room(name="Ordinary")

        with console_listener(developer, desktop=True) as (console, _):
            grant = sign_in(console, stack)["offline_grant"]
            assert {room["id"] for room in live(console, grant)["rooms"]} == {first, last, ordinary}
        # The one that read the directory goes; which one that is, is the Client's choice.
        with closing(sqlite3.connect(notices_path(developer))) as db:
            marks = db.execute(
                "SELECT DISTINCT member_id FROM room_kinds JOIN binding_members USING (binding_scope) WHERE hidden = 1"
            ).fetchall()
        members = {member.member_id: member for member in (stack.reader, second)}
        gone = members.pop(marks[0][0])
        (other,) = members.values()
        assert len(marks) == 1
        stack.api.call("POST", "/v1/members/me/retire", gone.token)
        client = developer.start()
        try:
            wait_for(lambda: marked(developer, other) == {first, last}, timeout=20, what="the other session to take over")
            assert saved_rooms(client) == {first, last, ordinary}
            stack.api.call("POST", f"/v1/account/rooms/{first}/visible-to/revoke", writer, json={"username": "reader"})
        finally:
            client.stop()
        client = developer.start()
        try:
            wait_for(lambda: saved_rooms(client) == {last, ordinary}, timeout=20, what="the revoked room to go")
            stack.api.call("POST", "/v1/members/me/retire", other.token)
            wait_for(lambda: saved_rooms(client) == {ordinary}, timeout=20, what="the account's last session to end")
        finally:
            client.stop()


PAGES = ("/api/room", "/api/tasks", "/api/task-events")


def saved_pages(developer):
    """Every room page that this profile saved for offline use, as (path, room)."""
    path = developer.socket_path.with_name(f"{developer.socket_path.name}.console.sqlite3")
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("SELECT path, query FROM views WHERE path != '/api/workspace'").fetchall()
    return {(path, parse_qs(query)["room"][0]) for path, query in rows}


@posix_only
@pytest.mark.parametrize("directory", [True, False], ids=["directory", "no-directory"])
@pytest.mark.parametrize("ending", ["revoked", "retired"])
def test_the_saved_pages_of_a_hidden_room_and_its_child_go_whoever_opened_them(ws, monkeypatch, ending, directory):
    """Each room is forgotten through its own mark (room-visibility.md#callers).

    The agents join while the Console is open and the Client stops before its next check, so
    only what the Console read can have marked the rooms. The directory can be out of reach.
    """
    with room_sync_stack(ws, desktop=True, server_args=hidden_server_args(ws)) as stack:
        writer = account_token(stack, stack.writer_account, stack.writer_password)
        developer = stack.first_reader
        developer.bindings.append(developer._init_binding(1))
        config = json.loads(developer.config_path.read_text())
        config["bindings"] = developer.bindings
        developer.config_path.write_text(json.dumps(config))
        binding = developer.bindings[1]
        second = stack.api.enroll(
            account_token(stack, stack.account, stack.password), "Second",
            harness=binding["harness_instance_id"], session=binding["session_key"], token=binding["member_token"],
        )
        ordinary = stack.create_room(name="Ordinary")
        forward = stack.relay.forward

        def without_directory(handler):
            if urlsplit(handler.path).path == "/v1/room-directory":
                handler.close_connection = True
                return
            forward(handler)

        opened = {}  # room: who opens it
        with console_listener(developer, desktop=True) as (console, _):
            grant = sign_in(console, stack)["offline_grant"]
            live(console, grant)
            actors = {member.member_id: console_session_id(console, member) for member in (stack.reader, second)}
            if not directory:
                monkeypatch.setattr(stack.relay, "forward", without_directory)
            for number, member in enumerate((stack.reader, second)):
                root = stack.api.create_room(stack.writer, name=f"Root {number}", visible_to=["reader"])
                stack.api.read_and_ack_board(stack.writer, root)
                child = stack.api.call(
                    "POST", f"/v1/rooms/{root}/children", stack.writer.token,
                    json={"name": f"Child {number}", "client_request_id": f"child-{number}"},
                )["room_id"]
                stack.api.read_and_ack_board(stack.writer, child)
                # There is no third level that could be left behind.
                stack.api.call(
                    "POST", f"/v1/rooms/{child}/children", stack.writer.token,
                    json={"name": "Deeper", "client_request_id": f"deeper-{number}"}, error="conflict",
                )
                for room in (root, child):
                    stack.api.join(member, room)
                    stack.api.read_and_ack_board(member, room)
                    opened[room] = member

            def shown(room):
                entries = read(console, "/api/workspace", grant)["rooms"]
                return any(entry["id"] == room and entry["memberships"] for entry in entries)

            for room, member in {**opened, ordinary: stack.reader}.items():
                task = stack.api.call(
                    "POST", f"/v1/rooms/{room}/tasks", member.token,
                    json={"client_task_id": f"task-{room}", "title": "Quiet work"},
                )["task_id"]
                wait_for(lambda room=room: shown(room), timeout=12, what="the joined room in the Workspace")
                session = actors[member.member_id]
                for path, params in zip(PAGES, (
                    {"session": session}, {"status": "open"}, {"session": session, "task": task},
                ), strict=True):
                    assert read(console, path, grant, room=room, **params)["state"] == "ready", path
        everything = {(path, room) for path in PAGES for room in (*opened, ordinary)}
        assert saved_pages(developer) == everything
        monkeypatch.setattr(stack.relay, "forward", forward)
        if ending == "revoked":
            for room, member in reversed(opened.items()):
                stack.api.call("POST", f"/v1/rooms/{room}/leave", member.token)
            for root in list(opened)[::2]:
                stack.api.call(
                    "POST", f"/v1/account/rooms/{root}/visible-to/revoke", writer, json={"username": "reader"}
                )
        else:
            for member in (stack.reader, second):
                stack.api.call("POST", "/v1/members/me/retire", member.token)
        client = developer.start()
        try:
            kept = {(path, ordinary) for path in PAGES}
            wait_for(lambda: not saved_pages(client) & (everything - kept), timeout=20, what="every hidden page to go")
            assert saved_pages(client) == kept
            assert saved_rooms(client) == {ordinary}
        finally:
            client.stop()


@posix_only
def test_a_room_that_no_list_names_is_answered_and_not_saved(ws):
    """A closed child is in no list, so a Client that never saw it open has no mark for it."""
    with room_sync_stack(ws, desktop=True, server_args=hidden_server_args(ws)) as stack:
        root = stack.api.create_room(stack.writer, name="Root", visible_to=["reader"])
        stack.api.read_and_ack_board(stack.writer, root)
        child = stack.api.call(
            "POST", f"/v1/rooms/{root}/children", stack.writer.token,
            json={"name": "Closed child", "client_request_id": "child"},
        )["room_id"]
        ordinary = stack.create_room(name="Ordinary")
        tasks = {}
        for room in (child, ordinary):
            if room == child:
                stack.api.read_and_ack_board(stack.writer, room)
                stack.api.join(stack.reader, room)
                stack.api.read_and_ack_board(stack.reader, room)
            tasks[room] = stack.api.call(
                "POST", f"/v1/rooms/{room}/tasks", stack.writer.token,
                json={"client_task_id": f"task-{room}", "title": "Quiet work"},
            )["task_id"]
        stack.api.call("POST", f"/v1/rooms/{child}/archive", stack.writer.token)
        with console_listener(stack.first_reader, desktop=True) as (console, _):
            grant = sign_in(console, stack)["offline_grant"]
            assert child not in {room["id"] for room in live(console, grant)["rooms"]}
            session = console_session_id(console, stack.reader)
            for room, task in tasks.items():
                answer = read(console, "/api/task-events", grant, session=session, room=room, task=task)
                assert answer["state"] == "ready", room
        assert saved_pages(stack.first_reader) == {("/api/task-events", ordinary)}


def test_a_grant_on_the_parent_lets_an_account_back_into_a_child_room_but_never_the_own_account(ws):
    """The Server rules that the page's wording rests on (room-visibility.md#removal-and-the-rejoin-fence)."""
    with room_sync_stack(ws, server_args=hidden_server_args(ws)) as stack:
        parent = stack.api.create_room(stack.reader, name="Parent", visible_to=["writer"])
        stack.api.read_and_ack_board(stack.reader, parent)
        child = stack.api.call(
            "POST", f"/v1/rooms/{parent}/children", stack.reader.token,
            json={"name": "Child", "client_request_id": "child-1"},
        )["room_id"]
        stack.api.read_and_ack_board(stack.reader, child)
        second = stack.api.enroll(
            account_token(stack, stack.account, stack.password), "Second", harness="other", session="second"
        )
        for member, room in ((stack.writer, child), (second, parent)):
            stack.api.join(member, room)
            stack.api.call(
                "POST", f"/v1/rooms/{room}/members/{member.member_id}/remove", stack.reader.token,
                json={"membership_id": membership_id(stack.api, member, room)},
            )
        with stack.console(stack.first_reader) as console:
            page = Page(console, console_session_id(console, stack.reader))

            def fenced(room):
                return {item["username"]: item["fenced"] for item in page.visible_to(room)["accounts"]}

            assert [item["username"] for item in page.visible_to(parent)["accounts"] if item.get("own")] == ["reader"]
            # Only the child's list shows its fence, and only the parent takes the grant that lifts it.
            assert fenced(parent) == {"reader": True, "writer": False}
            assert fenced(child)["writer"] is True
            assert page.change("grant", child, "writer")[1]["state"] == "conflict"
            stack.api.call("POST", f"/v1/rooms/{child}/join", stack.writer.token, error="forbidden")
            assert page.change("grant", parent, "writer")[1]["state"] == "ready"
            assert fenced(child)["writer"] is False
            stack.api.join(stack.writer, child)
            # Accepted and without effect on one's own account, which is trusted and not held out anyway.
            assert page.change("grant", parent, "reader")[1]["state"] == "ready"
            assert fenced(parent)["reader"] is True
            stack.api.join(second, parent)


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
            assert first.result(timeout=allow(30)) == (503, {
                "state": "command_outcome_unknown",
                "disposition": {
                    "state": "unknown", "reason": "outcome_unknown", "holds_slot": True, "can_retry": True,
                    "can_withdraw": False, "can_stop_trying": False,
                },
            })
        status, again = page.create(**entries)
        (room,) = stack.api.call("GET", "/v1/rooms", stack.reader.token)["rooms"]
        assert (status, again["room_id"]) == (200, room["room_id"]), again
        # Once it is confirmed, the same entries are a new wish and make a new room.
        assert page.create(**entries)[1]["room_id"] != room["room_id"]
