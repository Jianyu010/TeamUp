"""Unit controls outside the release evidence node set."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.contract.backend_parity.test_release_board_cas import assert_fresh


@pytest.mark.parametrize("seconds", [-60, 60], ids=["stale", "future"])
def test_reject_snapshot(seconds):
    timestamp = datetime.now(UTC) + timedelta(seconds=seconds)
    with pytest.raises(AssertionError):
        assert_fresh(timestamp.isoformat())


def test_accept_fresh_snapshot():
    assert_fresh(datetime.now(UTC).isoformat())
