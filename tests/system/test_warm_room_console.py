"""Exercise desktop previews and history through the installed listeners."""

import sys

import pytest

from tests.scenarios._room_sync import (
    console_room,
    console_session_id,
    room_sync_stack,
    transcript,
)
from tests.scenarios._scenario_browser import console_listener
from tests.scenarios._stack import wait_for


def read_previews(console, **params):
    response = console.get("/api/room-previews", params=params)
    response.raise_for_status()
    return response.json()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="desktop Console relay uses a Unix socket; POSIX-only",
)
def test_private_console_warms_unopened_rooms_and_pages_authorized_history(ws):
    with room_sync_stack(ws, desktop=True) as stack:
        room = stack.create_room(name="Warm history", history_policy="since_joining")
        other = stack.create_room(
            name="Unopened neighbor", history_policy="since_joining"
        )
        history = [
            stack.api.send(stack.writer, room, f"Message {number}")
            for number in range(105)
        ]
        neighbor = stack.api.send(stack.writer, other, "Neighbor message")
        history_path = f"/v1/rooms/{room}/messages"

        with console_listener(stack.first_reader, desktop=True) as (console, _):
            origin = {"Origin": str(console.base_url).rstrip("/")}
            sign_in = console.post(
                "/api/login",
                headers=origin,
                json={"username": stack.account, "password": stack.password},
            )
            assert sign_in.status_code == 200 and sign_in.json()["state"] == "ready"
            session = console_session_id(console, stack.reader)
            assert console.get("/api/workspace").json()["room_previews_supported"]

            def warmed():
                batch = read_previews(console)
                complete = {
                    entry["room"]: entry
                    for entry in batch.get("previews", ())
                    if "chat" in entry and "members" in entry
                }
                return complete if complete.keys() == {room, other} else None

            views = wait_for(warmed, timeout=12, what="both unopened room previews")
            expected = [(str(row["message_id"]), row["text"]) for row in history]
            assert transcript(views[room]["chat"]) == expected[-20:]
            assert transcript(views[other]["chat"]) == [
                (str(neighbor["message_id"]), neighbor["text"])
            ]
            assert views[room]["member_id"] == stack.reader.member_id

            calls_before = len(stack.relay.calls(history_path))
            assert (
                transcript(
                    console_room(
                        console,
                        session,
                        room,
                        before=history[-20]["message_id"],
                        limit=20,
                    )
                )
                == expected[-40:-20]
            )
            assert len(stack.relay.calls(history_path)) == calls_before

            assert (
                transcript(
                    console_room(
                        console,
                        session,
                        room,
                        before=history[5]["message_id"],
                        limit=20,
                    )
                )
                == expected[:5]
            )
            [fallback] = stack.relay.calls(history_path)[calls_before:]
            assert fallback.query["limit"] == "20"
            assert fallback.query["before"] == str(history[5]["message_id"])

            revision = read_previews(console)["revision"]
            leave = console.post(
                "/api/sessions/leave",
                params={
                    "session": session,
                    "room": room,
                    "membership_id": views[room]["membership_id"],
                },
                headers=origin,
            )
            assert leave.json()["state"] == "ready"
            batch = read_previews(console, after=revision)
            assert room not in {entry["room"] for entry in batch.get("scopes", ())}
            denied = console_room(
                console, session, room, before=history[-20]["message_id"], limit=20
            )
            assert denied["state"] in {
                "not_found",
                "membership_changed",
                "unauthorized",
            }
            assert denied.get("messages", []) == []
