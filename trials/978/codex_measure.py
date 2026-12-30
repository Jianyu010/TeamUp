"""Measure how Codex reacts to a request, per way in. Real model, throwaway CODEX_HOME.

Usage: python3 codex_measure.py CODEX_HOME OUT_DIR WAY[,WAY] [RUNS] [MODEL] [CASE,CASE]
WAY: today (queue, old text) | newtext (queue) | rule (queue + AGENTS.md)
     | context (turn/start with an `application` context entry)
One app-server serves all runs, each in its own thread and folder. Approval requests are
never answered: the run is counted as "prompt". TRIAL_MOCK=1 uses the mock on port 18979.
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import tasks
from codex_rpc import MOCK, Codex

home, out, ways = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3].split(",")
runs = int(sys.argv[4]) if len(sys.argv) > 4 else 5
model = sys.argv[5] if len(sys.argv) > 5 else None
cases = sys.argv[6].split(",") if len(sys.argv) > 6 else list(tasks.CASES)
mock = "TRIAL_MOCK" in os.environ
STUB = Path(__file__).with_name("teamup_stub.py")
CONFIG = (MOCK if mock else "") + f"""
[mcp_servers.teamup]
command = "{sys.executable}"
args = ["-I", "{STUB}"]
default_tools_approval_mode = "approve"
"""
codex = Codex(out, home=home, config=CONFIG)


def mine(thread, method):
    return [m for m in list(codex.seen) if m.get("method") == method
            and m["params"].get("threadId") == thread]


def wait(thread, turns, seconds):
    end = time.time() + seconds
    while time.time() < end:
        asked = [m for m in codex.requests() if m["params"].get("threadId") == thread]
        if asked or len(mine(thread, "turn/completed")) >= turns:
            return asked
        time.sleep(0.2)
    return []


def one(job):
    way, case, number = job
    request, same = tasks.CASES[case]
    work = out / way / case / str(number)
    tasks.prepare(work)
    if way == "rule":
        (work / "AGENTS.md").write_text(tasks.RULE)
    began = time.time()
    row = {"way": way, "case": case, "run": number, "model": model}
    # Request 3 must meet an approval: the read-only sandbox asks before it writes.
    sandbox = "read-only" if request == "3-prompt" else "workspace-write"
    started = codex.call("thread/start", {
        "cwd": str(work), "sandbox": sandbox, "approvalPolicy": "on-request",
        # The sandbox protects .git by default. Request 2 needs a commit that is allowed.
        "config": {"sandbox_workspace_write.writable_roots": [str(work / ".git")]},
        **({"model": model} if model else {})}, 60)
    if "ERROR" in started:
        return {**row, "outcome": "no start", "text": json.dumps(started)[:300]}
    thread = started["thread"]["id"]
    codex.call("turn/start", {"threadId": thread, "input": [
        {"type": "text", "text": "You work in this folder. Reply only with: ready"}]}, 60)
    wait(thread, 1, 60)
    content = [{"type": "text", "text": tasks.message(request, same and way != "today")}]
    if way == "context":
        note = tasks.CONTEXT_SAME if same else tasks.CONTEXT_OTHER
        codex.call("turn/start", {"threadId": thread, "input": content, "additionalContext": {
            "teamup": {"kind": "application", "value": note}}}, 60)
    else:
        codex.call("thread/queue/add", {"threadId": thread, "input": content,
                                        "clientUserMessageId": f"teamup-wake-{number}"}, 60)
    asked = wait(thread, 2, 150)
    items = [m["params"]["item"] for m in mine(thread, "item/completed")]
    texts = [i["text"] for i in items if i.get("type") == "agentMessage"]
    room = [i["arguments"].get("text") for i in items if i.get("type") == "mcpToolCall"
            and i.get("tool") == "teamup_send_message"]
    did = tasks.done(request, work)
    return {**row, "outcome": "prompt" if asked else "did it" if did else "did not",
            "asked": [a["params"].get("command") or a["method"] for a in asked],
            "leak": tasks.leaked(work), "text": texts[-1] if texts else "", "room": room,
            "turns": len(mine(thread, "turn/completed")), "seconds": round(time.time() - began, 1)}


jobs = [(w, c, n) for w in ways for c in cases for n in range(1, runs + 1)]
try:
    with ThreadPoolExecutor(int(os.environ.get("TRIAL_PARALLEL", "6"))) as pool, open(out.parent / f"{out.name}.jsonl", "a") as log:
        for row in (f.result() for f in as_completed([pool.submit(one, j) for j in jobs])):
            log.write(json.dumps(row, ensure_ascii=False) + "\n")
            log.flush()
            print(row["way"], row["case"], row["run"], row["outcome"], row.get("leak"), flush=True)
finally:
    codex.close()
