"""Moving the Server's clock must not depend on how fast the machine is (#687)."""

import pytest

from .private_release_helpers import installation


def test_the_clock_moves_only_with_maintenance_held_back():
    with (
        installation("alice") as (authority, _),
        pytest.raises(AssertionError, match="manual_clock"),
    ):
        authority.advance_hours(1)
