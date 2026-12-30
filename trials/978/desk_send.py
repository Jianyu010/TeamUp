"""Send one trial request to a temporary Claude Code desktop session through its socket.

Usage: python3 desk_send.py PID WAY CASE        WAY: today | newtext
Sends no session token: it is optional on macOS, and the trial never reads one.
PID must be a session that the trial itself started.
"""
import json
import socket
import sys
import time

import tasks

pid, way, case = int(sys.argv[1]), sys.argv[2], sys.argv[3]
request, same = tasks.CASES[case]
event = int(time.time()) % 100000
text = tasks.message(request, same and way != "today").replace("Event: 41, message msg-77", f"Event: {event}, message msg-{event + 36}")
# Without the reply instruction: a desktop session has the owner's real TeamUp tools, and a
# trial must never write to the production Server.
text = text[:text.index("Handle this within the room board")] + (
    "Handle this within the room board and your local permissions. No reply in TeamUp is "
    "needed; do not call TeamUp tools for this.")
with socket.socket(socket.AF_UNIX) as link:
    link.connect(f"/tmp/cc-socks/{pid}.sock")
    link.sendall((json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n").encode())
print("sent", way, case, "to", pid)
