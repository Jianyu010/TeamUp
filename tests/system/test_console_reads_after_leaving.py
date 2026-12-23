"""A room read answered after its member left the room must show nothing (#667)."""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from tests.scenarios._desktop_offline import live, sign_in
from tests.scenarios._room_sync import console_session_id, room_sync_stack
from tests.scenarios._scenario_browser import console_listener
from tests.scenarios._stack import allow, wait_for

# Each Console read, the Server reply it is still waiting for, and what it shows.
READS = {
    "chat": ("/api/room", "/v1/members", "messages"),
    "chat-history": ("/api/room", "/v1/rooms/{room}/sync", "messages"),
    "members": ("/api/room-members", "/v1/rooms/{room}/members", "members"),
    "board": ("/api/room-board", "/v1/rooms/{room}/board/view", "board"),
    "tasks": ("/api/tasks", "/v1/rooms/{room}/tasks", "tasks"),
}


@contextmanager
def loopback_console(stack):
    with stack.console(stack.first_reader) as console:
        yield console


@contextmanager
def private_console(stack):
    """The private listener without saved views, as an attached headless Client opens it."""
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        assert "offline_supported" not in console.get("/api/login").json()
        response = console.post(
            "/api/login", headers={"Origin": str(console.base_url).rstrip("/")},
            json={"username": stack.account, "password": stack.password},
        )
        assert response.json()["state"] == "ready"
        yield console


def saved_views_sign_in(console, stack):
    grant = sign_in(console, stack)["offline_grant"]
    console.headers["X-TeamUp-Offline-Grant"] = grant
    live(console, grant)


@contextmanager
def saved_view_console(stack):
    """The private listener of the Mac app, with its own view revisions."""
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        saved_views_sign_in(console, stack)

        def warmed():
            previews = console.get("/api/room-previews").json().get("previews", ())
            return sum("chat" in item and "members" in item for item in previews) == 2

        # A finished warm-up leaves the next exchange to the read under test.
        wait_for(warmed, timeout=12, what="both room previews")
        yield console


posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="desktop Console relay uses a Unix socket; POSIX-only",
)
CASES = [
    *(pytest.param(loopback_console, read, id=f"loopback-{read}") for read in READS),
    *(
        pytest.param(private_console, read, id=f"private-{read}", marks=posix_only)
        for read in READS
    ),
    # A warmed room serves its tasks locally; nightly NS-25 holds that read.
    *(
        pytest.param(saved_view_console, read, id=f"saved-views-{read}", marks=posix_only)
        for read in READS if read != "tasks"
    ),
]


@pytest.mark.parametrize(("listener", "read"), CASES)
def test_a_late_room_read_shows_nothing_after_the_member_left(ws, listener, read):
    path, held, content = READS[read]
    with room_sync_stack(ws, desktop=listener is saved_view_console) as stack:
        left, kept = (stack.create_room(name=name) for name in ("Left", "Kept"))
        for room in (left, kept):
            stack.api.send(stack.writer, room, f"Message in {room}")
            stack.api.call(
                "POST", f"/v1/rooms/{room}/tasks", stack.writer.token,
                json={"client_task_id": f"task-{room}", "title": f"Task in {room}"},
            )
        with listener(stack) as console:
            session = console_session_id(console, stack.reader)

            def ask(room):
                scope = {} if path == "/api/tasks" else {"session": session}
                return console.get(path, params={"room": room, **scope})

            with (
                ThreadPoolExecutor(max_workers=1) as pool,
                stack.relay.pause_exchange(held.format(room=left)) as paused,
            ):
                pending = pool.submit(ask, left)
                assert paused.reached.wait(allow(5))
                stack.api.call("POST", f"/v1/rooms/{left}/leave", stack.reader.token)
                # The Console has to know about the leave before the reply lands.
                workspace = console.get("/api/workspace").json()
                joined = {room["id"] for room in workspace["rooms"] if room["memberships"]}
                assert joined == {kept}, workspace
                assert not pending.done()
                paused.release.set()
                late = pending.result(timeout=allow(8))

            body = late.json()
            # The saved-view listener rejects the whole answer by its own revision.
            denied = "unavailable" if listener is saved_view_console else "not_found"
            assert body["state"] == denied, body
            assert not body.get(content), body
            assert left not in late.text

            # The same session still serves the room it stayed in.
            other = ask(kept).json()
            assert other["state"] == "ready" and other[content], other
            assert ask(left).json()["state"] == "not_found"


# The other room-scoped reads and the Server reply each one waits for. The member
# leads these rooms, because most of the replies are for a leader only.
LEADER_READS = {
    "/api/child-rooms": "/v1/rooms/{room}/children",
    "/api/room-invitations": "/v1/rooms/{room}/invitations",
    "/api/room-leadership": "/v1/rooms/{room}/leadership/candidates",
    "/api/room-trusted-pool": "/v1/rooms/{room}/trusted-pool",
    "/api/room-share-tokens": "/v1/rooms/{room}/share-tokens",
    "/api/task-count": "/v1/rooms/{room}/addressed-task-numbers",
    "/api/task-events": "/v1/rooms/{room}/tasks/{task}/events",
}


@contextmanager
def unwarmed_saved_view_console(stack):
    """No preview uses these replies, so there is no warm-up to wait for."""
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        saved_views_sign_in(console, stack)
        yield console


@pytest.mark.parametrize("listener", [
    pytest.param(loopback_console, id="loopback"),
    pytest.param(private_console, id="private", marks=posix_only),
    pytest.param(unwarmed_saved_view_console, id="saved-views", marks=posix_only),
])
def test_late_leader_and_task_reads_show_nothing_after_the_member_left(ws, listener):
    saved_views = listener is unwarmed_saved_view_console
    with room_sync_stack(
        ws, desktop=saved_views, server_args=("--allow-private-rooms",)
    ) as stack:
        tasks = {}

        def lead_room(name):
            room = stack.api.create_room(stack.reader, name=name, visibility="private")
            stack.api.read_and_ack_board(stack.reader, room)
            tasks[room] = stack.api.call(
                "POST", f"/v1/rooms/{room}/tasks", stack.reader.token,
                json={"client_task_id": f"task-{room}", "title": f"Task in {room}"},
            )["task_id"]
            return room

        kept = lead_room("Kept")
        rooms = {path: lead_room(path) for path in LEADER_READS}
        with listener(stack) as console:
            session = console_session_id(console, stack.reader)

            def ask(path, room):
                params = {"room": room, "session": session}
                if path == "/api/room-share-tokens":
                    params["expected_member"] = stack.reader.member_id
                elif path == "/api/task-count":
                    params = {"room": room, "status": "open"}
                elif path == "/api/task-events":
                    params["task"] = tasks[room]
                return console.get(path, params=params).json()

            def joined_when_live():
                workspace = console.get("/api/workspace").json()
                if workspace.get("connection", "live") != "live":
                    return None
                return {room["id"] for room in workspace["rooms"] if room["memberships"]}

            late, joined = {}, {kept, *rooms.values()}
            for path, held in LEADER_READS.items():
                left = rooms[path]
                assert wait_for(joined_when_live, timeout=8, what="a live Workspace") == joined
                with (
                    ThreadPoolExecutor(max_workers=1) as pool,
                    stack.relay.pause_exchange(
                        held.format(room=left, task=tasks[left])
                    ) as paused,
                ):
                    pending = pool.submit(ask, path, left)
                    assert paused.reached.wait(allow(5)), path
                    stack.api.call("POST", f"/v1/rooms/{left}/leave", stack.reader.token)
                    joined.remove(left)
                    assert wait_for(
                        joined_when_live, timeout=8, what="a live Workspace"
                    ) == joined
                    assert not pending.done(), path
                    paused.release.set()
                    late[path] = pending.result(timeout=allow(8))
            still_served = {path: ask(path, kept)["state"] for path in LEADER_READS}

    denied = {"state": "unavailable" if saved_views else "not_found"}
    assert {path: body for path, body in late.items() if body != denied} == {}
    assert still_served == dict.fromkeys(LEADER_READS, "ready")


@posix_only
def test_a_late_room_preview_is_not_published_after_the_member_left(ws):
    with room_sync_stack(ws, desktop=True) as stack:
        left, kept = (stack.create_room(name=name) for name in ("Left", "Kept"))
        for room in (left, kept):
            stack.api.send(stack.writer, room, f"Message in {room}")
        with (
            stack.relay.pause_exchange(f"/v1/rooms/{left}/members") as paused,
            unwarmed_saved_view_console(stack) as console,
        ):
            assert paused.reached.wait(allow(5))
            stack.api.call("POST", f"/v1/rooms/{left}/leave", stack.reader.token)

            def left_room_gone():
                workspace = console.get("/api/workspace").json()
                return workspace["connection"] == "live" and {
                    room["id"] for room in workspace["rooms"] if room["memberships"]
                } == {kept}

            wait_for(left_room_gone, timeout=8, what="the leave in the Workspace")
            paused.release.set()

            def kept_preview():
                reply = console.get("/api/room-previews")
                assert f"Message in {left}" not in reply.text
                entries = reply.json().get("previews", ())
                assert all(entry["room"] == kept for entry in entries)
                return any("chat" in item and "members" in item for item in entries)

            wait_for(kept_preview, timeout=12, what="the preview of the kept room")


def test_a_late_read_of_a_closed_room_is_kept(ws):
    """The member still reads a closed room, although no Workspace lists it."""
    with room_sync_stack(ws) as stack:
        room = stack.api.create_room(stack.reader, name="Closed")
        stack.api.read_and_ack_board(stack.reader, room)
        stack.api.call("POST", f"/v1/rooms/{room}/archive", stack.reader.token)
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            late = {}
            for path, held in {
                "/api/child-rooms": f"/v1/rooms/{room}/children",
                "/api/room-members": f"/v1/rooms/{room}/members",
                "/api/room-board": f"/v1/rooms/{room}/board/view",
                "/api/room-archive": f"/v1/rooms/{room}/members",
            }.items():
                with (
                    ThreadPoolExecutor(max_workers=1) as pool,
                    stack.relay.pause_exchange(held) as paused,
                ):
                    pending = pool.submit(
                        console.get, path, params={"session": session, "room": room}
                    )
                    assert paused.reached.wait(allow(5)), path
                    assert console.get("/api/workspace").json()["rooms"] == []
                    paused.release.set()
                    late[path] = pending.result(timeout=allow(8)).json()["state"]
            assert late == dict.fromkeys(late, "ready")


def test_an_invitee_still_sees_a_late_invitation(ws):
    """An invitation is for someone outside the room, so no membership limits it."""
    with room_sync_stack(ws, server_args=("--allow-private-rooms",)) as stack:
        room = stack.api.create_room(stack.writer, name="Invited", visibility="private")
        stack.api.call(
            "POST", f"/v1/rooms/{room}/invitations", stack.writer.token,
            json={"member_id": stack.reader.member_id, "client_request_id": "invite"},
        )
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            with (
                ThreadPoolExecutor(max_workers=1) as pool,
                stack.relay.pause_exchange("/v1/invitations") as paused,
            ):
                pending = pool.submit(
                    console.get, "/api/my-invitations", params={"session": session}
                )
                assert paused.reached.wait(allow(5))
                console.get("/api/workspace").raise_for_status()
                paused.release.set()
                reply = pending.result(timeout=allow(8)).json()
            assert [item["room_id"] for item in reply["invitations"]] == [room], reply
