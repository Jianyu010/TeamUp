"""Installed Client guards for the desktop cache and account renewal."""

import sqlite3
from contextlib import closing

from tests.scenarios._room_sync import console_session_id, transcript
from tests.scenarios._scenario_browser import account_cli, console_listener
from tests.scenarios._stack import wait_for

WORKSPACE = "/api/workspace"
OFFLINE_SECONDS = 72 * 60 * 60


def grant_header(grant):
    return {"X-TeamUp-Offline-Grant": grant}


def sign_in(console, stack, grant=None, *, expected=200, automatic=True):
    status = console.get("/api/login").json()
    headers = {"Origin": str(console.base_url).rstrip("/")}
    if grant is not None:
        headers.update(grant_header(grant))
    result = console.post(
        "/api/login",
        headers=headers,
        json={
            "username": stack.account,
            "password": stack.password,
            **({"remember_scope": status["remember_scope"]} if automatic else {}),
            "remember_offline": True,
        },
    )
    assert result.status_code == expected, result.status_code
    return result.json()


def read(console, path, grant, **params):
    response = console.get(path, params=params, headers=grant_header(grant))
    assert response.status_code == 200, response.status_code
    return response.json()


def live(console, grant):
    assert read(console, WORKSPACE, grant)["connection"] == "updating"
    snapshot = read(console, WORKSPACE, grant)
    assert snapshot["connection"] == "live"
    return snapshot


def populate(stack):
    room = stack.create_room(name="Offline handoff", history_policy="retained")
    first = stack.api.send(stack.writer, room, "Saved before going offline")
    stack.api.call(
        "POST", f"/v1/rooms/{room}/tasks", stack.reader.token,
        json={"client_task_id": "offline-handoff", "title": "Previously viewed task"},
    )
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        grant = sign_in(console, stack)["offline_grant"]
        live(console, grant)
        actor = console_session_id(console, stack.reader)
        history = read(console, "/api/room", grant, session=actor, room=room)
        assert transcript(history) == [(str(first["message_id"]), first["text"])]
        tasks = read(console, "/api/tasks", grant, room=room, status="open")
        assert [task["title"] for task in tasks["tasks"]] == ["Previously viewed task"]
    return grant, actor, room, first


def delayed_transport(stack):
    grant, actor, room, first = populate(stack)
    task_path = "/api/tasks"
    stack.relay.online.clear()
    try:
        with console_listener(stack.first_reader, desktop=True) as (console, _):
            assert console.get(WORKSPACE).status_code == 409
            workspace = read(console, WORKSPACE, grant)
            assert workspace["connection"] == "connecting"
            assert workspace["rooms"][0]["id"] == room
            assert read(console, task_path, grant, room=room, status="open")["tasks"]
            saved = read(console, "/api/room", grant, session=actor, room=room)
            assert transcript(saved) == [(str(first["message_id"]), first["text"])]
            assert read(console, "/api/room", grant, session="other", room=room) == {
                "state": "unavailable"
            }
            denied = console.post(
                "/api/wake-settings",
                headers={**grant_header(grant), "Origin": str(console.base_url).rstrip("/")},
                json={"enabled": False},
            )
            assert denied.status_code == 409
            assert sign_in(console, stack, grant, expected=503)["state"] == "unavailable"

            newest = stack.api.send(stack.writer, room, "Committed while disconnected")
            stack.relay.online.set()
            assert sign_in(console, stack, grant)["offline_grant"] == grant
            live(console, grant)
            query = {"session": actor, "room": room, "limit": 20}
            current = read(console, "/api/room", grant, **query)
            assert transcript(current) == [
                (str(message["message_id"]), message["text"]) for message in (first, newest)
            ]

            # A room read observes the outage before the next workspace poll.
            stack.relay.online.clear()
            interrupted = read(console, "/api/room", grant, **query)
            assert interrupted == {**current, "cached": True}
            stack.relay.online.set()
            wait_for(
                lambda: read(console, WORKSPACE, grant)["connection"] == "live",
                what="original binding and workspace revalidated",
            )

            # Lose transport again before the fresh pane has replaced its saved page.
            stack.relay.online.clear()
            assert read(console, WORKSPACE, grant)["connection"] == "connecting"
            assert read(console, "/api/room", grant, **query) == interrupted
    finally:
        stack.relay.online.set()


def expiry_and_revocation(stack):
    grant, actor, room, first = populate(stack)
    cache = stack.first_reader.socket_path.with_suffix(".sock.console.sqlite3")
    with closing(sqlite3.connect(cache)) as db, db:
        db.execute("UPDATE admission SET issued = issued - ?", (OFFLINE_SECONDS + 1,))
    stack.relay.online.clear()
    try:
        with console_listener(stack.first_reader, desktop=True) as (console, _):
            expired = console.get(WORKSPACE, headers=grant_header(grant))
            assert expired.status_code == 409
            assert expired.json() == {"state": "sign_in_required", "reason": "offline_expired"}
            assert console.get("/api/room", params={"session": actor, "room": room},
                               headers=grant_header(grant)).status_code == 409
            newest = stack.api.send(stack.writer, room, "Committed after offline expiry")
            stack.relay.online.set()
            assert sign_in(console, stack, grant, expected=409)["reason"] == "offline_expired"
            refreshed = sign_in(console, stack, grant, automatic=False)["offline_grant"]
            assert refreshed != grant
            live(console, refreshed)
            current = read(console, "/api/room", refreshed, session=actor, room=room)
            assert transcript(current) == [
                (str(message["message_id"]), message["text"]) for message in (first, newest)
            ]

            # Expire the disposable Server's issued account sessions while its process runs.
            with closing(sqlite3.connect(stack.relay.upstream.db)) as db, db:
                db.execute("UPDATE account_sessions SET expires_at = 1")
            reconnecting = read(console, WORKSPACE, refreshed)
            assert reconnecting["connection"] == "connecting" and reconnecting["reauthenticate"]
            assert reconnecting["rooms"][0]["id"] == room
            renewed = sign_in(console, stack, refreshed)["offline_grant"]
            assert renewed == refreshed
            live(console, renewed)
            read(console, "/api/tasks", renewed, room=room, status="open")

        stack.relay.online.clear()
        with console_listener(stack.first_reader, desktop=True) as (console, _):
            assert read(console, WORKSPACE, renewed)["connection"] == "connecting"
            account_cli(stack.relay.upstream, "disable", stack.account)
            stack.relay.online.set()
            wait_for(
                lambda: console.get(WORKSPACE, headers=grant_header(renewed)).json().get("reason")
                == "session_revoked",
                what="cold Workspace receives explicit session revocation",
            )
            assert sign_in(console, stack, renewed, expected=409)["reason"] == "session_revoked"
            assert console.get("/api/tasks", params={"room": room},
                               headers=grant_header(renewed)).status_code == 409
    finally:
        stack.relay.online.set()
