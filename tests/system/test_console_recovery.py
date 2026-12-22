"""Plain loopback Console recovery across outages and in-flight roster reads."""

from concurrent.futures import ThreadPoolExecutor

from tests.scenarios._room_sync import (
    console_room,
    console_session_id,
    room_sync_stack,
    transcript,
)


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
                    assert pause.reached.wait(5), "no in-flight roster response"
                    stack.api.call("POST", f"/v1/rooms/{room}/leave", peer.token)
                pending.result(timeout=15)
            assert roster() == remaining
