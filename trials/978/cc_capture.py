"""Record what Claude Code sends to the model for each way in (mock model, no account).

Usage: python3 cc_capture.py OUT_DIR
"""
import json
import subprocess
import sys
import time
from pathlib import Path

from cc_session import Session

out = Path(sys.argv[1]).resolve()
out.mkdir(parents=True, exist_ok=True)
log = out / "requests.jsonl"
log.write_text("")
mock = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("mock_model.py")),
                         "18978", str(log)])
time.sleep(1)
session = Session(out / "cc", hook_context="HOOK-CONTEXT: the TeamUp Client reports that the Server "
                  "confirmed the same account.", claude_md="CLAUDE-MD-MARKER standing rule.",
                  env={"ANTHROPIC_BASE_URL": "http://127.0.0.1:18978", "ANTHROPIC_API_KEY": "mock"})
try:
    session.type_as_sdk("SDK-MESSAGE hello")
    print("sdk", session.wait(1, 40))
    session.send_socket("SOCKET-MESSAGE hello")
    print("socket", session.wait(2, 40))
    time.sleep(1)
finally:
    session.close()
    mock.terminate()
(out / "events.json").write_text(json.dumps(session.events, indent=1))
last = json.loads(log.read_text().splitlines()[-1])["body"]
print(json.dumps(last["messages"], indent=1)[:9000])
