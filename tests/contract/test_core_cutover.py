"""Exercise authority cutover and rollback through the published host APIs."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from teamup_core import Collaboration
from teamup_server.collaboration import Collaboration as Native
from teamup_server.collaboration import CollaborationError


def test_cutover_preserves_durable_identity_and_serializes_competing_updates(tmp_path):
    database = tmp_path / "state.db"
    enrollment = secrets.token_urlsafe(32)
    keys = {"alice": enrollment}
    native = Native(database, keys)
    leader, peer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)

    def enroll(token, name):
        password = secrets.token_urlsafe(32)
        native.create_account(name.lower(), password)
        account = native.login(name.lower(), password)["access_token"]
        return native.enroll(
            account,
            harness_instance_id="fixture",
            session_key=name,
            member_token=token,
            name=name,
            description="Migration fixture",
        )["member_id"]

    enroll(leader, "Leader")
    member = enroll(peer, "Peer")
    room = native.create_room(leader, "Cutover", "Rules", "Protocol")["room_id"]
    native.read_board(leader, room)
    native.confirm_board(leader, room, 1)
    invite = native.invite_to_room(leader, room, member, "invite-1")
    task = native.create_task(leader, room, "request-1", "One", None, None)
    original = native.read_board(leader, room)
    dm = native.open_dm(leader, member)["dm_id"]
    receipt = native.send_dm(leader, dm, "hello-1", "hello")

    core = Collaboration(database, keys)
    assert core.read_board(leader, room) == original
    assert core.list_rooms(leader)[0]["acked_board_version"] == 1
    assert core.create_task(leader, room, "request-1", "One", None, None) == task
    assert core.send_dm(leader, dm, "hello-1", "hello") == receipt
    assert (
        core.list_my_invitations(peer)["invitations"][0]["invitation_id"]
        == invite["invitation_id"]
    )

    barrier = Barrier(2)

    def create(number):
        barrier.wait(timeout=5)
        return core.create_task(
            leader, room, f"request-{number}", str(number), None, None
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = list(pool.map(create, [2, 3]))
    assert sorted(item["task_number"] for item in tasks) == [2, 3]
    core.publish_board(leader, room, 1, "Revised", "Protocol")
    board = core.read_board(leader, room)
    restored = Native(database, keys)
    assert restored.read_board(leader, room) == board
    with pytest.raises(CollaborationError) as error:
        restored.publish_board(leader, room, 1, "Stale", "Protocol")
    assert error.value.code == "conflict"
    assert restored.send_dm(leader, dm, "hello-1", "hello") == receipt
