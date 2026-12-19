"""The live pressure scenario.

The burst rate is computed per group from the Feishu per-group create ceiling
that every bot in the group shares. The boundary pacer still holds one send per
second per room, so the slower of the two rates wins.

The cell sends a bounded burst and reads nothing back: a history read walks the
whole room and the pacing rule holds every provider page for one minute.
"""

import asyncio
import time

import pytest

from tests.live._live_support import (
    FEISHU_GROUP_CREATE_QPS,
    compact_stamp,
    pressure_interval,
    pressure_send_rate,
    scrub,
)

# The credential contract allows exactly one credential variable, so this run
# addresses a group with one bot in it.
BOTS_IN_GROUP = 1
PRESSURE_SENDS = 5


async def _burst(session, interval):
    agent = session.config.agent
    for index in range(PRESSURE_SENDS):
        result = await session.send(
            target=agent,
            text=f"live harness pressure probe {index} {compact_stamp()}",
            request_id=f"live.pressure.{index}.{compact_stamp()}",
        )
        assert "error" not in scrub(result), scrub(result)
        if index + 1 < PRESSURE_SENDS:
            await asyncio.sleep(interval)


@pytest.mark.live
def test_pressure(live_session):
    """A paced burst reaches the provider without a rate limit."""
    rate = pressure_send_rate(BOTS_IN_GROUP)
    interval = pressure_interval(BOTS_IN_GROUP)
    assert rate <= FEISHU_GROUP_CREATE_QPS / BOTS_IN_GROUP
    before = live_session.recorder.count("send")
    started = time.monotonic()
    asyncio.run(_burst(live_session, interval))
    elapsed = time.monotonic() - started
    assert live_session.recorder.count("send") - before == PRESSURE_SENDS
    assert elapsed >= (PRESSURE_SENDS - 1) * interval
    assert live_session.recorder.stop is None
