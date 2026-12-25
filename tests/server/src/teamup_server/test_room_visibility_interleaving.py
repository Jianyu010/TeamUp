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
)

_STEPS = 40


# Three histories per pull request; the longer ones run every night as NS-40.
@pytest.mark.parametrize("seed", [3, 23, 31])
def test_members_see_the_room_exactly_when_their_account_is_listed(tmp_path: Path, seed: int) -> None:
    run_history(HiddenRoomModel(World(tmp_path)), seed, _STEPS)
