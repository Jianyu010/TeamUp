"""Weekly end-to-end recovery of the desktop cache and account session."""

import asyncio

from tests.scenarios._desktop_offline import expiry_and_revocation
from tests.scenarios._room_sync import room_sync_stack


def recover(ws):
    with room_sync_stack(ws, desktop=True) as stack:
        expiry_and_revocation(stack)
    return []


async def desktop_offline_recovery(ws, _quick, _profile):
    return await asyncio.to_thread(recover, ws)


DESKTOP_OFFLINE_BENCHMARKS = {
    "NP-18": ("Desktop recovery after offline expiry and Server revocation", desktop_offline_recovery)
}
