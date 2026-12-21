"""Native room command rules: handoff refusals, successor eligibility and validation."""

import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from teamup_core import Collaboration, CollaborationError
from teamup_server.gateway import _ROOM_COMMAND_PARAMETERS

MEMBERSHIP = "0" * 32


@pytest.fixture
def room(tmp_path):
    """A room with a leader and a peer of the same owner. The peer has sent no heartbeat."""
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    db = Collaboration(tmp_path / "native.db", {}, clock=lambda: now[0])
    password = secrets.token_urlsafe(32)
    db.create_account("owner", password)
    account = db.login("owner", password)["access_token"]
    tokens, members = {}, {}
    for name in ("leader", "peer"):
        tokens[name] = secrets.token_urlsafe(32)
        members[name] = db.enroll(
            account,
            harness_instance_id="demo",
            session_key=name,
            member_token=tokens[name],
            name=name,
            description="Contract member",
        )["member_id"]
    room_id = db.create_room(tokens["leader"], "Demo", None, None, visibility="public")[
        "room_id"
    ]
    db.join_room(tokens["peer"], room_id)
    (joined,) = db.list_rooms(tokens["peer"], include_membership=True)

    def advance(seconds):
        now[0] += timedelta(seconds=seconds)

    return SimpleNamespace(
        db=db,
        room_id=room_id,
        leader=tokens["leader"],
        peer=tokens["peer"],
        choose_peer={
            "mode": "choose",
            "member_id": members["peer"],
            "membership_id": joined["membership_id"],
        },
        advance=advance,
        handoff=lambda **call: db.handoff_room_leadership(
            tokens["leader"], room_id, **call
        ),
        epoch=lambda: db.room_leadership_candidates(tokens["leader"], room_id)[
            "leadership_epoch"
        ],
    )


def refusal(call, **arguments):
    with pytest.raises(CollaborationError) as failure:
        call(**arguments)
    return failure.value.code, failure.value.reason


def test_handoff_refuses_a_stale_epoch(room):
    assert refusal(room.handoff, leadership_epoch=2, mode="auto") == (
        "conflict",
        "stale_epoch",
    )
    assert room.epoch() == 1


def test_handoff_refuses_a_successor_outside_the_room(room):
    assert refusal(
        room.handoff,
        leadership_epoch=1,
        mode="choose",
        member_id=str(uuid4()),
        membership_id=MEMBERSHIP,
    ) == ("conflict", "not_a_member")
    assert room.epoch() == 1


def test_handoff_refuses_a_successor_without_a_heartbeat(room):
    assert refusal(room.handoff, leadership_epoch=1, **room.choose_peer) == (
        "conflict",
        "successor_unavailable",
    )
    assert room.epoch() == 1


def test_a_deferred_handoff_refuses_a_second_deferral(room):
    pending = room.handoff(leadership_epoch=1, mode="defer", leave=True)
    assert refusal(
        room.handoff,
        leadership_epoch=pending["leadership_epoch"],
        mode="defer",
        leave=False,
    ) == ("conflict", "defer_pending")


def test_a_deferred_handoff_refuses_another_handoff_after_its_deadline(room):
    pending = room.handoff(leadership_epoch=1, mode="defer", leave=True)
    room.advance(121)
    assert refusal(
        room.handoff, leadership_epoch=pending["leadership_epoch"], mode="auto"
    ) == ("conflict", "deadline_expired")


@pytest.mark.parametrize("age", [44, 45, 46])
def test_a_successor_is_eligible_for_less_than_45_seconds(room, age):
    assert room.db.room_leadership_candidates(room.leader, room.room_id)[
        "candidates"
    ] == []
    room.db.record_leadership_heartbeat(room.peer)
    room.advance(age)
    listed = room.db.room_leadership_candidates(room.leader, room.room_id)["candidates"]
    if age < 45:
        assert [row["member_id"] for row in listed] == [room.choose_peer["member_id"]]
        receipt = room.handoff(leadership_epoch=1, **room.choose_peer)
        assert receipt["leader_member_id"] == room.choose_peer["member_id"]
    else:
        assert listed == []
        assert refusal(room.handoff, leadership_epoch=1, **room.choose_peer) == (
            "conflict",
            "successor_unavailable",
        )


BOARD = {"rules": "r", "protocol": "p", "expected_leadership_epoch": 1}
TASK = {"title": "t", "expected_board_version": 1, "client_task_id": "id"}
MESSAGE = {"expected_board_version": 1, "client_message_id": "c"}


@pytest.mark.parametrize(
    "kind,bad,problem,good",
    [
        pytest.param(
            "handoff_leadership",
            {"leadership_epoch": 1, "mode": "auto", "target_member_id": None},
            ((), "value_error"),
            {"leadership_epoch": 1, "mode": "auto"},
            id="automatic handoff names a successor",
        ),
        pytest.param(
            "handoff_leadership",
            {"leadership_epoch": 1, "mode": "choose"},
            ((), "value_error"),
            {
                "leadership_epoch": 1,
                "mode": "choose",
                "target_member_id": str(uuid4()),
                "target_membership_id": MEMBERSHIP,
            },
            id="chosen handoff names no successor",
        ),
        pytest.param(
            "publish_board",
            {**BOARD, "version": True},
            (("version",), "int_type"),
            {**BOARD, "version": 1},
            id="board version is a boolean",
        ),
        pytest.param(
            "create_task",
            {**TASK, "assignment": {"eta": "t"}},
            (("assignment", "closing_criteria"), "missing"),
            TASK,
            id="assignment has no closing criteria",
        ),
        pytest.param(
            "send_message",
            {**MESSAGE, "text": " "},
            (("text",), "value_error"),
            {**MESSAGE, "text": "hello"},
            id="message is blank",
        ),
        pytest.param(
            "acknowledge_board",
            {"version": 1, "extra": "x"},
            (("extra",), "extra_forbidden"),
            {"version": 1},
            id="unknown field",
        ),
    ],
)
def test_gateway_refuses_invalid_room_commands(kind, bad, problem, good):
    model = _ROOM_COMMAND_PARAMETERS[kind]
    model.model_validate({"membership_id": MEMBERSHIP, **good})
    with pytest.raises(ValidationError) as failure:
        model.model_validate({"membership_id": MEMBERSHIP, **bad})
    assert [(item["loc"], item["type"]) for item in failure.value.errors()] == [problem]
