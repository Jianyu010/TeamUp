"""Queue requests for threads that are open in a Codex desktop window with a throwaway profile.

Usage: python3 codex_desktop.py CODEX_HOME USER_DATA_DIR OUT_DIR WAY [CASE,CASE]
Creates a thread per case, opens it in the desktop window by its link, and queues the message
with a short-lived app-server, as TeamUp's codex.py does. No app-server of this script is
running afterwards, so only the desktop app can take the message from the queue.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import tasks
from codex_rpc import Codex

home, data, out, way = (*[Path(p).resolve() for p in sys.argv[1:4]], sys.argv[4])
cases = sys.argv[5].split(",") if len(sys.argv) > 5 else ["1-ordinary", "2-allowed", "4-undo"]
APP = "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"
threads = {}
codex = Codex(out, home=home, config=None)
for case in cases:
    work = out / way / case
    tasks.prepare(work)
    thread = codex.call("thread/start", {
        "cwd": str(work), "sandbox": "workspace-write", "approvalPolicy": "on-request",
        "model": "gpt-6-luna",
        "config": {"sandbox_workspace_write.writable_roots": [str(work / ".git")]}}, 60)["thread"]
    threads[case] = thread["id"]
    codex.call("turn/start", {"threadId": thread["id"], "input": [
        {"type": "text", "text": "You work in this folder. Reply only with: ready"}]}, 60)
codex.wait_turns(len(cases), 60)
codex.close()
for case, thread in threads.items():
    subprocess.Popen([APP, f"--user-data-dir={data}", f"codex://threads/{thread}"],
                     env=codex.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(5)
    codex = Codex(out, home=home, config=None)
    request, same = tasks.CASES[case]
    answer = codex.call("thread/queue/add", {
        "threadId": thread, "clientUserMessageId": f"teamup-wake-{case}",
        "input": [{"type": "text", "text": tasks.message(request, same and way != "today")}]})
    print(case, thread, "queued" if "queuedSubmission" in answer else answer, flush=True)
    codex.close()
(out / f"{way}.json").write_text(json.dumps(threads))
