"""A room read answered after its member left the room must show nothing (#667)."""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from tests.scenarios._desktop_offline import live, sign_in
from tests.scenarios._room_sync import console_session_id, room_sync_stack
from tests.scenarios._scenario_browser import console_listener
from tests.scenarios._stack import wait_for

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


@contextmanager
def saved_view_console(stack):
    """The private listener of the Mac app, with its own view revisions."""
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        grant = sign_in(console, stack)["offline_grant"]
        console.headers["X-TeamUp-Offline-Grant"] = grant
        live(console, grant)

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
                assert paused.reached.wait(5)
                stack.api.call("POST", f"/v1/rooms/{left}/leave", stack.reader.token)
                # The Console has to know about the leave before the reply lands.
                workspace = console.get("/api/workspace").json()
                joined = {room["id"] for room in workspace["rooms"] if room["memberships"]}
                assert joined == {kept}, workspace
                assert not pending.done()
                paused.release.set()
                late = pending.result(timeout=8)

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
