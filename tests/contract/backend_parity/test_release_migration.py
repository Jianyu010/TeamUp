"""Quiesced native and designated profile restore with rollback and stale pin rejection."""

import asyncio
import json
import shutil
import subprocess
import sys
from hashlib import file_digest

import pytest

from scripts.ops.snapshot_sqlite import snapshot_database
from tests._source import ROOT
from tests.scenarios._room_sync import COMMANDS, command_for, membership_id, sync_page
from tests.scenarios._stack import tool

from .replay_release_helpers import exercise, exercise_external, post, texts


async def cutover(app, *, negative):
    server, api = app.server, app.api
    async with app.client.agent() as agent:
        await app.prepare(agent)
        room, lead = app.room, app.lead
        invited = api.enroll(server.keys["peer"], "Guest", session="guest")
        invitation = await tool(
            agent,
            "invite_to_room",
            room_id=room,
            member_id=invited.member_id,
            client_request_id="invite",
        )
        await tool(
            agent,
            "send_message",
            room_id=room,
            text="Mention",
            client_message_id="ping",
            mention_member_id=app.peer.member_id,
        )
        membership = membership_id(api, lead, room)
        baseline = sync_page(api, lead, room, membership)
        command = command_for(
            api,
            lead,
            room,
            "create_task",
            membership_id=membership,
            expected_board_version=1,
            client_task_id="task",
            title="Release",
        )
        receipt = api.call("POST", COMMANDS, lead.token, json=command)
        # A legacy peer uses the original resource routes on the same authority.
        peer = app.peer.token
        (event,) = api.call("GET", "/v1/inbox?kinds=mention", peer)["events"]
        wake = f"/v1/inbox/{event['event_id']}/wake-attempt"
        epoch = api.call("GET", "/v1/members/me?include_binding=true", peer)[
            "binding_epoch"
        ]
        reserve = {"binding_epoch": epoch, "action": "reserve", "attempt": 1}
        api.call("POST", wake, peer, json=reserve)
        api.call("POST", wake, peer, json={**reserve, "action": "settle"})

    def inventory():
        return {
            "member": api.call(
                "GET", "/v1/members/me?include_binding=true", lead.token
            ),
            "board": api.call("GET", f"/v1/rooms/{room}/board", lead.token),
            "ack": api.call("GET", "/v1/rooms", lead.token)["rooms"][0][
                "acked_board_version"
            ],
            "membership": membership_id(api, lead, room),
            "grants": api.call("GET", f"/v1/rooms/{room}/trusted-pool", lead.token),
            "invitations": api.call("GET", "/v1/invitations", invited.token),
            "tasks": app.tasks(),
        }

    expected = inventory()
    assert expected["ack"] == expected["board"]["version"] == 1
    assert (
        expected["invitations"]["invitations"][0]["invitation_id"]
        == invitation["invitation_id"]
    )
    assert [t["task_number"] for t in expected["tasks"]] == [1]
    assert expected["tasks"][0]["task_id"] == receipt["receipt"]["task_id"]
    app.client.stop()
    server.stop()
    original = server.db
    snapshot = server.ws.path("snapshot.db")
    restored = server.ws.path("restored.db")
    snapshot_database(original, snapshot)
    with snapshot.open("rb") as stream:
        checksum = file_digest(stream, "sha256").hexdigest()
    await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            str(ROOT / "scripts/ops/restore_backup.py"),
            "--snapshot",
            str(snapshot),
            "--sha256",
            checksum,
            "--destination",
            str(restored),
        ],
        check=True,
        timeout=20,
    )
    server.db = restored
    server.start()
    generation = api.call("GET", "/v1/sync/capabilities", lead.token)[
        "server_generation"
    ]
    assert generation != baseline["server_generation"]
    if negative:
        assert (
            sync_page(
                api,
                lead,
                room,
                membership,
                baseline["next_cursor"],
                error="sync_reset_required",
            )
            == 409
        )
        assert (
            api.call(
                "POST",
                COMMANDS,
                lead.token,
                error="server_generation_changed",
                json=command,
            )
            == 409
        )
        assert (
            api.call("GET", f"/v1/rooms/{room}/tasks", invited.token, error="not_found")
            == 404
        )
        assert inventory() == expected
        return

    for database in (restored, original):
        if database == original:
            # No writes admitted on the new authority before rollback.
            server.stop()
            server.db = original
            server.start()
            assert api.call("POST", COMMANDS, lead.token, json=command) == receipt
        assert inventory() == expected
        assert (
            api.call("POST", wake, peer, json=reserve, error="binding_changed") == 409
        )
        app.restart_client()
        async with app.client.agent() as resumed:
            assert (await tool(resumed, "binding_status"))["bound_member"][
                "member_id"
            ] == lead.member_id
            assert (await tool(resumed, "get_board", room_id=room))["version"] == 1
            tasks = await tool(resumed, "list_tasks", room_id=room)
            assert [r["task_id"] for r in tasks["tasks"]] == [
                receipt["receipt"]["task_id"]
            ]
        app.client.stop()


async def profile_restore(peers, lead, peer):
    await peers.assert_locked()
    room = (await tool(peers.a, "create_room", name="Transfer", rules="Read this"))[
        "room_id"
    ]
    board = await tool(peers.a, "get_board", room_id=room)
    await tool(peers.a, "ack_board", room_id=room, version=board["version"])
    invite = await tool(
        peers.a,
        "invite_to_room",
        room_id=room,
        member_id=peer,
        client_request_id="initial",
    )
    args = {"room_id": room, "title": "Keep task", "client_task_id": "once"}
    task = await tool(peers.a, "create_task", **args)
    receipt = await post(peers, "visible")
    assert len(peers.wire.posts) == 1

    async def view():
        rooms = (await tool(peers.a, "list_rooms"))["rooms"]
        return {
            "member": (await tool(peers.a, "binding_status"))["bound_member"][
                "member_id"
            ],
            "ack": next(
                item["acked_board_version"] for item in rooms if item["room_id"] == room
            ),
            "board": await tool(peers.a, "get_board", room_id=room),
            "tasks": (await tool(peers.a, "list_tasks", room_id=room))["tasks"],
            "invite": (await tool(peers.b, "list_my_invitations"))["invitations"],
            "projection": await peers.status(),
            "grants": await tool(peers.a, "room_trusted_pool", room_id=room),
        }

    before = await view()
    assert before["member"] == lead
    assert before["ack"] == board["version"]
    assert before["tasks"][0]["task_number"] == 1
    assert before["invite"][0]["invitation_id"] == invite["invitation_id"]
    assert before["projection"]["cursor"] == receipt["message_id"]
    await peers.stop()
    # Quiesce before copying the entire local profile, including private state.
    # Never run both copies at once or resume an old writer after newer commits.
    root = peers.root
    original = root.with_name("original")
    root.rename(original)
    shutil.copytree(original, root)
    await peers.restart()
    assert await view() == before
    await peers.stop()
    root.rename(root.with_name("restored"))
    original.rename(root)
    await peers.restart()
    assert await view() == before
    assert await tool(peers.a, "create_task", **args) == task
    assert await post(peers, "visible") == receipt
    assert len(peers.wire.posts) == 1


async def reject_drift(peers, lead, peer):
    await post(peers, "once")
    assert len(peers.wire.posts) == 1
    await peers.stop()
    path = peers.root / "profile.json"
    original = path.read_bytes()
    profile = json.loads(original)
    profile["epoch"] += 1
    path.write_text(json.dumps(profile))
    with pytest.raises(RuntimeError, match="(?i)pin.mismatch"):
        await peers.restart()
    path.write_bytes(original)
    await peers.restart()
    assert await texts(peers) == ["once"]
    assert len(peers.wire.posts) == 1


@pytest.mark.parametrize("case", ["migration"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    if provider != "native":
        return exercise_external(provider, profile_restore)
    exercise(provider, lambda app: cutover(app, negative=False))


@pytest.mark.parametrize("case", ["migration"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    if provider != "native":
        return exercise_external(provider, reject_drift)
    exercise(provider, lambda app: cutover(app, negative=True))
