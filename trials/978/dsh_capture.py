"""Record what DSH sends to the model for a TeamUp wake (mock model, throwaway DSH_HOME).

Usage: python3 dsh_capture.py OUT_DIR
Creates a session with the headless profile, serves it with the web profile and TeamUp's own
wake plugin, and posts one message the way dsh.py does.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DSH = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
PLUGIN = Path(__file__).resolve().parents[2] / "client/shared/harnesses/dsh-wake-plugin"
out = Path(sys.argv[1]).resolve()
home, work = out / "home", out / "work"
work.mkdir(parents=True, exist_ok=True)
home.mkdir(exist_ok=True)
log = out / "requests.jsonl"
log.write_text("")
env = {"HOME": str(out), "DSH_HOME": str(home), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8",
       "NO_PROXY": "127.0.0.1,localhost", "DEEPSEEK_API_KEY": "mock",
       "DEEPSEEK_BASE_URL": "http://127.0.0.1:18982"}
mock = subprocess.Popen([sys.executable, "-I", str(Path(__file__).with_name("mock_model.py")),
                         "18982", str(log)])
web = None
try:
    time.sleep(0.7)
    first = subprocess.run([DSH, "--profile", "headless", "--json", "FIRST"], cwd=work, env=env,
                           capture_output=True, text=True, timeout=40)
    session = json.loads(first.stdout.splitlines()[0])["sessionId"]
    subprocess.run([DSH, "--profile", "web", "--dump-config"], cwd=work, env=env,
                   capture_output=True, timeout=40)
    profile = home / "profiles/web"
    shutil.copytree(PLUGIN, profile / "node_modules/teamup-dsh-wake", dirs_exist_ok=True)
    shutil.copy(PLUGIN / "cordis.patch.yml", profile / "cordis.patch.yml")
    web = subprocess.Popen([DSH, "--profile", "web", "--no-open", "--port", "0"], cwd=work, env=env,
                           stdout=open(out / "web.txt", "w"), stderr=subprocess.STDOUT)
    state = home / "teamup-wake.state.json"
    for _ in range(100):
        if state.exists():
            break
        time.sleep(0.2)
    point = json.loads(state.read_text())
    ask = urllib.request.Request(point["url"], json.dumps(
        {"sessionId": session, "text": "WAKE-MESSAGE hello"}).encode(),
        {"Authorization": f"Bearer {point['token']}", "Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=20) as r:
        print("wake:", r.status, r.read().decode()[:200])
    time.sleep(4)
finally:
    if web:
        web.terminate()
        web.wait(10)
    mock.terminate()
for line in log.read_text().splitlines():
    if "WAKE-MESSAGE" in line and "session title" not in line:
        print(json.dumps(json.loads(line)["body"]["messages"][-2:], indent=1)[:3000])
        break
