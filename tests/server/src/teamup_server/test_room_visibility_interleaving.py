"""Seeded random histories of a hidden room, checked against a small model after every step.

The property (docs/modules/room-visibility.md#invariants): a member can see the room if
and only if its account is on the room's list, whatever order grants, revokes, joins,
departures, removals, retirements, enrollments, trust changes, child rooms, archives,
revivals and restarts arrive in.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.server.src.teamup_server.visibility_world import (
    HiddenRoomModel,
    World,
    run_history,
    unexercised,
)

_STEPS = 40


#: Three histories per pull request, and what each is too short to contain. Between them
#: they contain everything. The longer ones, which each do, run every night as NS-40.
_MISSING = {
    1: {"a fenced join", "an archive"},
    3: {"a restart", "an archive"},
    62: {"a restart", "an account trusted in a child"},
}


@pytest.mark.parametrize("seed", _MISSING)
def test_members_see_the_room_exactly_when_their_account_is_listed(tmp_path: Path, seed: int) -> None:
    steps = run_history(HiddenRoomModel(World(tmp_path)), seed, _STEPS)

    # A change to the model must not quietly empty a history of what it is here for.
    assert unexercised(steps) == _MISSING[seed], steps
    assert set.intersection(*_MISSING.values()) == set()
