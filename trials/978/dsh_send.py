"""Send one trial request to a temporary DSH Desktop chat, with TeamUp's own adapter.

Usage: python3 dsh_send.py SESSION_ID WAY CASE        WAY: today | newtext
SESSION_ID must be a chat that the trial itself opened. Needs httpx.
"""
import asyncio
import sys
import time
from pathlib import Path

import tasks

ROOT = Path(__file__).resolve().parents[2] / "client/shared"
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "harnesses")]
from teamup_harnesses.dsh import default_dsh_state, submit_dsh  # noqa: E402

session, way, case = sys.argv[1:4]
request, same = tasks.CASES[case]
event = int(time.time()) % 100000
text = tasks.message(request, same and way != "today").replace(
    "Event: 41, message msg-77", f"Event: {event}, message msg-{event + 36}")
text = text[:text.index("Handle this within the room board")] + (
    "Handle this within the room board and your local permissions. No reply in TeamUp is "
    "needed; do not call TeamUp tools for this.")
print(way, case, "accepted:", asyncio.run(submit_dsh(default_dsh_state(), session, None, text)))
