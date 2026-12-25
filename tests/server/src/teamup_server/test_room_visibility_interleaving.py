"""Seeded random histories of a hidden room, checked against a small model after every step.

The property (docs/modules/room-visibility.md#invariants): a member can see the room if
and only if its account is on the room's list, whatever order grants, revokes, joins,
departures, removals, retirements, enrollments, trust changes and restarts arrive in.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from tests.server.src.teamup_server.visibility_world import (
    WEIGHTED_STEPS,
    HiddenRoomModel,
    World,
)

_STEPS = 40

@pytest.mark.parametrize("seed", range(6))
def test_members_see_the_room_exactly_when_their_account_is_listed(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    model = HiddenRoomModel(World(tmp_path))
    names = [name for name, weight in WEIGHTED_STEPS for _ in range(weight)]
    model.check()
    for _ in range(_STEPS):
        step = getattr(model, rng.choice(names))(rng)
        model.history.append(step)
        model.check()
    # The histories must actually exercise the interesting outcomes.
    assert any(h.startswith("join") and h.endswith("200") for h in model.history), model.history
