"""Plain loopback Console recovery across outages and in-flight roster reads."""

import time
from concurrent.futures import ThreadPoolExecutor

from tests.scenarios._room_sync import (
    console_room,
    console_session_id,
    room_sync_stack,
    transcript,
)
from tests.scenarios._stack import allow


def test_console_catches_up_after_transport_loss(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room()
        initial = stack.api.send(stack.writer, room, "Before disconnection")
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)
            cursor = str(initial["message_id"])
            assert transcript(console_room(console, session, room)) == [
                (cursor, initial["text"])
            ]
            stack.relay.online.clear()
            try:
                offline = console_room(console, session, room, after=cursor)
                assert offline["state"] == "unavailable"
                queued = [
                    stack.api.send(stack.writer, room, f"Queued {index:02}")
                    for index in range(16)
                ]
            finally:
                stack.relay.online.set()
            assert console_session_id(console, stack.reader) == session
            recovered = console_room(console, session, room, after=cursor)
            assert transcript(recovered) == [
                (str(row["message_id"]), row["text"]) for row in queued
            ]
            assert recovered["more_recent"] is False


def test_console_drops_member_who_left_during_roster_read(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room()
        peer = stack.api.enroll(stack.relay.upstream.keys["writer"], "Leaving peer")
        stack.api.join(peer, room)
        stack.api.read_and_ack_board(peer, room)
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)

            def roster():
                response = console.get(
                    "/api/room-members", params={"room": room, "session": session}
                )
                response.raise_for_status()
                body = response.json()
                assert body["state"] == "ready"
                return {row["id"] for row in body["members"]}

            remaining = {stack.writer.member_id, stack.reader.member_id}
            assert roster() == remaining | {peer.member_id}
            with ThreadPoolExecutor(max_workers=1) as pool:
                with stack.relay.pause_exchange(f"/v1/rooms/{room}/members") as pause:
                    pending = pool.submit(roster)
                    assert pause.reached.wait(allow(5)), "no in-flight roster response"
                    stack.api.call("POST", f"/v1/rooms/{room}/leave", peer.token)
                # The Server had already answered this read when the member left.
                assert pending.result(timeout=allow(15)) == remaining | {peer.member_id}
            assert roster() == remaining


def test_console_tracks_presence_across_rooms(ws):
    with room_sync_stack(ws) as stack:
        rooms = [stack.create_room() for _ in range(2)]
        peers = []
        for index, room in enumerate(rooms):
            peer = stack.api.enroll(
                stack.relay.upstream.keys["writer"],
                f"Peer {index}",
                session=f"peer-{index}",
            )
            stack.api.join(peer, room)
            stack.api.read_and_ack_board(peer, room)
            peers.append(peer)
        writers = [stack.writer, *peers]
        with stack.console(stack.first_reader) as console:
            session = console_session_id(console, stack.reader)

            def reads():
                return len(stack.relay.calls("/v1/presence"))

            def roster(room, peer):
                before = reads()
                response = console.get(
                    "/api/room-members", params={"session": session, "room": room}
                )
                response.raise_for_status()
                body = response.json()
                assert body["state"] == "ready" and body["presence_as_of"]
                assert reads() == before + 1
                members = {row["id"]: row["presence"] for row in body["members"]}
                assert set(members) == {
                    stack.reader.member_id,
                    stack.writer.member_id,
                    peer.member_id,
                }
                return members

            for room, peer in zip(rooms, peers, strict=True):
                roster(room, peer)
            before = reads()
            for turn in range(8):
                for index, writer in enumerate(writers):
                    state = "disabled" if (turn + index) % 2 else "ready"
                    stack.api.call(
                        "POST",
                        "/v1/presence/heartbeat",
                        writer.token,
                        json={"reachability": {"state": state, "rooms": None}},
                    )
            assert reads() == before
            for room, peer, final in zip(
                rooms, peers, ("ready", "disabled"), strict=True
            ):
                members = roster(room, peer)
                for writer, state in ((stack.writer, "disabled"), (peer, final)):
                    presence = members[writer.member_id]
                    assert presence["state"] == "online"
                    assert presence["reachability"] == {"state": state, "rooms": None}

            # The real Server fixes heartbeat expiry at 45 seconds. Wait once
            # for all peers together, keeping this same Console and session open.
            time.sleep(45)
            observed = stack.api.call("GET", "/v1/presence", stack.reader.token)
            states = {row["member_id"]: row["state"] for row in observed["members"]}
            for writer in writers:
                assert states[writer.member_id] == "offline"
            for room, peer in zip(rooms, peers, strict=True):
                members = roster(room, peer)
                for writer in (stack.writer, peer):
                    presence = members[writer.member_id]
                    assert presence["state"] == "offline"
                    assert "reachability" not in presence
