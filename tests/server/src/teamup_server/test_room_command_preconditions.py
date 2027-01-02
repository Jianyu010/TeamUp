"""The Server names a stale Board only when nothing was committed (#1001, step 1).

Contract: docs/modules/room-sync.md, "Server refusal and receipt retention" and "Conflict
without proof", at 95de4901057b4a4431c90fbf3daf319ed661db3f (pull request 1010). Only
``_check_room_command_preconditions`` on ``POST /v1/room-commands`` may answer ``409 conflict``
with ``error.reason = "stale_board_version"``, and only when no receipt exists for the operation
and the captured ``expected_board_version`` is stale. A receipt with another fingerprint, and
any other conflict, never carry it. Receipts of a living member survive restarts and the
retention sweeps, or the proof would be wrong. Every case runs through the HTTP routes against
the real Collaboration; the database is reopened only to stand for a restart.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration
from test_contract import api, enroll, get, member, post, room

KINDS = ("send_message", "create_task", "join_task", "record_task_progress", "finish_task")
STALE = "stale_board_version"


@pytest.fixture
def world(tmp_path):
    with api(tmp_path / "rooms.sqlite3") as client:
        assert enroll(client, "sender").is_success
        path = room(client)
        room_id = path.rsplit("/", 1)[-1]
        for label in ("sender",):
            confirm(client, label, path)
        yield client, path, room_id


def confirm(client, label, path):
    version = get(client, label, f"{path}/board").json()["version"]
    assert post(client, label, f"{path}/board/ack", json={"version": version}).status_code == 200
    return version


def change_board(client, path, times=1):
    """Publish a new Board ``times`` times and let the sender acknowledge it."""
    for n in range(times):
        current = get(client, "sender", f"{path}/board").json()["version"]
        published = post(client, "sender", f"{path}/board", json={"version": current, "rules": f"Rule {n}", "protocol": "Protocol"})
        assert published.status_code in (200, 201), published.text
    return confirm(client, "sender", path)


def command(client, kind, path, version, *, extra=None, operation=None):
    room_id = path.rsplit("/", 1)[-1]
    summary = get(client, "sender", "/rooms?include_membership=true").json()["rooms"][0]
    generation = get(client, "sender", "/sync/capabilities").json()["server_generation"]
    parameters = {"membership_id": summary["membership_id"], "expected_board_version": version}
    if kind == "send_message":
        parameters.update(client_message_id=f"m-{uuid4().hex[:8]}", text="hello")
    elif kind == "create_task":
        parameters.update(client_task_id=uuid4().hex[:8], title="A task", description="test task marker")
    elif kind == "join_task":
        parameters.update(task_id=extra["task_id"])
    elif kind == "record_task_progress":
        parameters.update(task_id=extra["task_id"], client_progress_id=uuid4().hex[:8], note="half way")
    elif kind == "finish_task":
        parameters.update(task_id=extra["task_id"])
    return {
        "operation_id": operation or str(uuid4()),
        "expected_member_id": member(client, "sender"),
        "server_generation": generation,
        "kind": kind,
        "room_id": room_id,
        "parameters": parameters,
    }


def a_task(client, path, version):
    """A task the sender can join, progress and finish, through a room command."""
    created = post(client, "sender", "/room-commands", json=command(client, "create_task", path, version))
    assert created.status_code == 200, created.text
    task_id = created.json()["receipt"]["task_id"]
    joined = post(client, "sender", "/room-commands", json=command(client, "join_task", path, version, extra={"task_id": task_id}))
    assert joined.status_code == 200, joined.text
    return task_id


def follow_up(kind, client, path, version):
    """The task-dependent commands need a task; the others stand alone."""
    if kind in ("join_task", "record_task_progress", "finish_task"):
        return {"task_id": a_task(client, path, version)}
    return None


@pytest.mark.parametrize("kind", KINDS)
def test_a_committed_command_repeats_to_its_receipt_after_board_changes(world, kind):
    client, path, _ = world
    version = confirm(client, "sender", path)
    extra = follow_up(kind, client, path, version)
    sent = command(client, kind, path, version, extra=extra)
    first = post(client, "sender", "/room-commands", json=sent)
    assert first.status_code == 200, first.text
    receipt = first.json()
    change_board(client, path, times=2)
    again = post(client, "sender", "/room-commands", json=sent)
    assert again.status_code == 200, again.text
    assert again.json() == receipt, "the repeat did not return the original receipt"


@pytest.mark.parametrize("kind", KINDS)
def test_a_command_that_never_arrived_gets_the_stale_board_reason_on_its_repeat(world, kind):
    client, path, _ = world
    version = confirm(client, "sender", path)
    extra = follow_up(kind, client, path, version)
    never_sent = command(client, kind, path, version, extra=extra)
    change_board(client, path, times=1)  # the captured version is now stale, nothing was committed
    repeat = post(client, "sender", "/room-commands", json=never_sent)
    assert repeat.status_code == 409, repeat.text
    body = repeat.json()
    assert body["error"]["code"] == "conflict"
    assert body["error"].get("reason") == STALE, body
    fresh = post(client, "sender", "/room-commands", json=command(client, kind, path, change_board(client, path, times=0), extra=extra))
    assert fresh.status_code == 200, fresh.text


@pytest.mark.parametrize("kind", KINDS)
def test_a_receipt_with_another_fingerprint_conflicts_without_the_reason(world, kind):
    client, path, _ = world
    version = confirm(client, "sender", path)
    extra = follow_up(kind, client, path, version)
    sent = command(client, kind, path, version, extra=extra)
    assert post(client, "sender", "/room-commands", json=sent).status_code == 200
    changed = {**sent, "parameters": {**sent["parameters"]}}
    changed["parameters"]["expected_board_version"] = version + 7  # the same operation, another intent
    answer = post(client, "sender", "/room-commands", json=changed)
    assert answer.status_code == 409, answer.text
    assert answer.json()["error"]["code"] == "conflict"
    assert answer.json()["error"].get("reason") != STALE, answer.text


def test_another_conflict_carries_no_stale_board_reason(world):
    """Progress on a finished task conflicts for its own reason, never the stale Board's."""
    client, path, _ = world
    version = confirm(client, "sender", path)
    task_id = a_task(client, path, version)
    finished = post(client, "sender", "/room-commands", json=command(client, "finish_task", path, version, extra={"task_id": task_id}))
    assert finished.status_code == 200, finished.text
    late = post(client, "sender", "/room-commands", json=command(client, "record_task_progress", path, version, extra={"task_id": task_id}))
    assert late.status_code == 409, late.text
    assert late.json()["error"].get("reason") != STALE, late.text


def test_a_living_members_receipt_survives_a_restart_and_the_retention_sweeps(tmp_path):
    """Accepted command, Server restart, Board change and acknowledgement: the original receipt
    is still returned. Age or volume cleanup must never expire a live actor's receipt."""
    database = tmp_path / "rooms.sqlite3"
    with api(database) as client:
        assert enroll(client, "sender").is_success
        path = room(client)
        version = confirm(client, "sender", path)
        sent = command(client, "send_message", path, version)
        first = post(client, "sender", "/room-commands", json=sent)
        assert first.status_code == 200, first.text
        receipt = first.json()
        sent["operation_id"] = sent["operation_id"]  # the exact repeat keeps its operation id
    later = datetime.now(UTC) + timedelta(days=400)
    store = Collaboration(database, {}, clock=lambda: later)
    try:
        store.expire_due(timedelta(days=1), now=later)  # the age sweep at its most aggressive
        store.sweep_private_rooms()
    finally:
        store.close()
    with api(database) as client:  # the restart
        path2 = get(client, "sender", "/rooms?include_membership=true").json()["rooms"][0]["room_id"]
        change_board(client, f"/rooms/{path2}", times=1)
        again = post(client, "sender", "/room-commands", json=sent)
        assert again.status_code == 200, again.text
        assert again.json() == receipt, "a living member's receipt expired"
