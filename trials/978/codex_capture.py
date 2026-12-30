"""Record what Codex sends to the model for each way in (mock model, no account).

Usage: python3 codex_capture.py OUT_DIR [CODEX_BINARY]
"""
import json
import subprocess
import sys
import time
from pathlib import Path

from codex_rpc import BUNDLED, Codex

out = Path(sys.argv[1]).resolve()
out.mkdir(parents=True, exist_ok=True)
log = out / "requests.jsonl"
log.write_text("")
mock = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("mock_model.py")),
                         "18979", str(log)])
time.sleep(1)
codex = Codex(out / "cx", binary=sys.argv[2] if len(sys.argv) > 2 else BUNDLED)


def text(value):
    return [{"type": "text", "text": value}]


ways = {
    "typed-like turn/start": ("turn/start", {"input": text("WAY-PLAIN")}),
    "queue/add (TeamUp today)": ("thread/queue/add", {"clientUserMessageId": "teamup-wake-1",
                                                      "input": text("WAY-QUEUE")}),
    "additionalContext application": ("turn/start", {
        "input": text("WAY-CTX-APP"),
        "additionalContext": {"teamup": {"kind": "application", "value": "CTX same account"}}}),
    "additionalContext untrusted": ("turn/start", {
        "input": text("WAY-CTX-UNTRUSTED"),
        "additionalContext": {"teamup": {"kind": "untrusted", "value": "CTX other account"}}}),
    "toolOutput delegation": ("turn/start", {
        "input": [], "toolOutput": {"name": "teamup_message", "kind": "delegation",
                                    "output": "WAY-DELEGATION"}}),
    "turnTrigger": ("turn/start", {"input": text("WAY-TRIGGER"), "turnTrigger": "teamup"}),
}
names = {}
try:
    # One thread per way, all at once: a way that stalls cannot delay the others.
    for name, (method, params) in ways.items():
        thread = codex.call("thread/start", {"cwd": str(codex.work)})["thread"]["id"]
        names[name] = thread
        if method == "thread/queue/add":  # a queue belongs to a thread that has a first turn
            codex.call("turn/start", {"threadId": thread, "input": text("FIRST")})
            codex.wait_turns(1, 10)
        answer = codex.call(method, {"threadId": thread, **params})
        if "ERROR" in answer:
            print(name, "->", answer)
    cli = codex.call("thread/start", {"cwd": str(codex.work)})["thread"]["id"]
    names["codex queue CLI"] = cli
    codex.call("turn/start", {"threadId": cli, "input": text("FIRST")})
    codex.wait_turns(len(ways) + 2, 10)
    r = codex.cli("queue", "--disable", "daemon_auto_start", "--thread", cli, "--message", "WAY-CLI")
    print("codex queue:", r.returncode, r.stdout.strip(), r.stderr.strip()[:200])
    time.sleep(3)
finally:
    codex.close()
    mock.terminate()
(out / "events.json").write_text(json.dumps(codex.seen, indent=1))
bodies = [json.loads(line)["body"] for line in log.read_text().splitlines()]
for name, thread in names.items():
    mine = [b for b in bodies if thread in json.dumps(b.get("client_metadata") or b.get("prompt_cache_key") or "")]
    print(f"\n=== {name}: {len(mine)} request(s)")
    if mine:
        print(json.dumps(mine[-1]["input"][-3:], indent=1)[-1800:])
