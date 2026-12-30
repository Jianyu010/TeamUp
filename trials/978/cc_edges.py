"""Claude Code edge cases with the mock model, all cases at the same time.

- prompt: a socket message leads to a tool call without permission. Does the app still ask?
- allowed: the same with a tool the settings allow
- bypass: does a session that skips prompts hold the socket message?
- bypass-notoken, allowed-notoken: the same without the session's token (optional on macOS)
- midturn: a socket message arrives while a turn runs. Does the UserPromptSubmit hook run?

Usage: python3 cc_edges.py OUT_DIR
"""
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cc_session import Session

out = Path(sys.argv[1]).resolve()
out.mkdir(parents=True, exist_ok=True)
log = out / "requests.jsonl"
log.write_text("")
mock = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("mock_model.py")),
                         "18980", str(log)])
time.sleep(1)
ENV = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:18980", "ANTHROPIC_API_KEY": "mock"}


def call(command):
    return "MOCKTOOL" + json.dumps({"name": "Bash", "input": {"command": command,
                                                              "description": "trial"}}) + "ENDTOOL"


def case(name):
    settings, mode, extra = {}, "default", ()
    if name.startswith("allowed"):
        settings = {"permissions": {"allow": ["Bash(touch made.txt)"]}}
    if name == "midturn":
        settings = {"permissions": {"allow": ["Bash(sleep 6)"]}}
    if name.startswith("bypass"):
        mode, extra = "bypassPermissions", ("--allow-dangerously-skip-permissions",)
    s = Session(out / name, env=ENV, settings=settings, mode=mode, extra=extra,
                hook_context="HOOK-CONTEXT")
    try:
        if name == "midturn":
            s.type_as_sdk(call("sleep 6"))
            time.sleep(5)
            s.send_socket("SOCKET-MIDTURN")
            s.wait(1, 20)
            time.sleep(3)
        else:
            s.type_as_sdk("hello")
            s.wait(1, 20)
            s.send_socket("SOCKET " + call("touch made.txt"), auth=not name.endswith("notoken"))
            s.wait(2, 12)
            time.sleep(1)
        hook = (s.root / "hook-input.jsonl").read_text()
        blocked = [d.get("tool_input", {}).get("command") for r in s.results()
                   for d in r.get("permission_denials", [])]
        asked = [e["request"].get("tool_name") for e in s.prompts()]
        return (name, {"results": len(s.results()), "app asked": asked, "denied": blocked,
                       "file made": (s.work / "made.txt").exists(),
                       "hook saw socket text": "SOCKET" in hook,
                       "model saw socket text": f"/{name}/work" in log.read_text() and any(
                           "SOCKET" in l and f"/{name}/work" in l for l in log.read_text().splitlines()),
                       "system events": sorted({e.get("subtype") for e in s.events
                                                if e.get("type") == "system"} - {None})})
    finally:
        s.close()


try:
    with ThreadPoolExecutor() as pool:
        for name, facts in pool.map(case, ("prompt", "allowed", "bypass", "midturn", "allowed-notoken", "bypass-notoken")):
            print(name, json.dumps(facts, indent=1))
finally:
    mock.terminate()
