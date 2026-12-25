"""The Console's Accept invitation joins a private room on a real Server (#751)."""

import pytest

from tests.scenarios._room_sync import console_session_id, room_sync_stack
from tests.system.test_console_reads_after_leaving import (
    loopback_console,
    posix_only,
    private_console,
)

ACCEPT = "/api/room-invitations/accept"


@pytest.mark.parametrize("listener", [
    pytest.param(loopback_console, id="loopback"),
    pytest.param(private_console, id="private", marks=posix_only),
])
def test_an_invitee_accepts_an_invitation_from_the_console(ws, listener):
    """The page names the invitation it listed; a request may also name none."""
    with room_sync_stack(ws, server_args=("--allow-private-rooms",)) as stack:
        rooms = {}
        for name in ("Named", "Unnamed", "Empty", "Other"):
            rooms[name] = stack.api.create_room(stack.writer, name=name, visibility="private")
            stack.api.call(
                "POST", f"/v1/rooms/{rooms[name]}/invitations", stack.writer.token,
                json={"member_id": stack.reader.member_id, "client_request_id": name},
            )

        def members(name):
            listed = stack.api.call(
                "GET", f"/v1/rooms/{rooms[name]}/members", stack.writer.token
            )
            return {member["member_id"] for member in listed["members"]}

        with listener(stack) as console:
            session = console_session_id(console, stack.reader)
            origin = {"Origin": str(console.base_url).rstrip("/")}

            def accept(name, **body):
                response = console.post(
                    ACCEPT, headers=origin,
                    params={"session": session, "room": rooms[name]}, **body,
                )
                return response.status_code, response.json()["state"]

            def joined():
                workspace = console.get("/api/workspace").json()
                return {room["id"] for room in workspace["rooms"] if room["memberships"]}

            listed = console.get("/api/my-invitations", params={"session": session}).json()
            invitation = {item["room_id"]: item["invitation_id"] for item in listed["invitations"]}
            assert set(invitation) == set(rooms.values()), listed
            assert joined() == set()

            # The Server, not the Console, decides whether an invitation fits the room.
            named = {"invitation_id": invitation[rooms["Named"]]}
            assert accept("Other", json=named) == (403, "forbidden")
            assert stack.reader.member_id not in members("Other")

            assert accept("Named", json=named) == (200, "ready")
            assert joined() == {rooms["Named"]}
            assert stack.reader.member_id in members("Named")
            # A member's repeated accept is the Server's idempotent reconnect.
            assert accept("Named", json=named) == (200, "ready")

            assert accept("Unnamed") == (200, "ready")
            assert accept("Empty", json={}) == (200, "ready")
            assert joined() == {rooms["Named"], rooms["Unnamed"], rooms["Empty"]}
            for name in ("Unnamed", "Empty"):
                assert stack.reader.member_id in members(name)
            assert stack.reader.member_id not in members("Other")
