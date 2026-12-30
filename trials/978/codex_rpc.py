"""Start one temporary Codex app-server in a throwaway CODEX_HOME and talk to it."""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

BUNDLED = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
MOCK = """model = "mock-model"
model_provider = "mock"
[model_providers.mock]
name = "mock"
base_url = "http://127.0.0.1:18979/v1"
wire_api = "responses"
"""


class Codex:
    def __init__(self, root, *, binary=BUNDLED, config=MOCK, home=None):
        self.root = Path(root)
        self.home = Path(home) if home else self.root / "codex-home"
        self.work = self.root / "work"
        self.home.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        if config is not None:
            (self.home / "config.toml").write_text(config)
        self.binary = binary
        self.env = {"HOME": str(self.root), "CODEX_HOME": str(self.home), "LANG": "en_US.UTF-8",
                    "PATH": os.environ["PATH"], "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                    # Codex follows the macOS system proxy, even for the local mock.
                    "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        if "TRIAL_PROXY" in os.environ:  # for a machine that reaches the service by a proxy
            self.env.update({k: os.environ["TRIAL_PROXY"] for k in (
                "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")})
        self.proc = subprocess.Popen(
            [binary, "app-server", "--disable", "daemon_auto_start", "--listen", "stdio://"],
            cwd=self.work, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=open(self.root / "stderr.txt", "w"), text=True)
        self.seen, self.number = [], 0
        threading.Thread(target=self._read, daemon=True).start()
        self.call("initialize", {"clientInfo": {"name": "trial-978", "version": "1"},
                                 "capabilities": {"experimentalApi": True}})
        self._send({"method": "initialized", "params": {}})

    def _read(self):
        for line in self.proc.stdout:
            self.seen.append(json.loads(line))

    def _send(self, message):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def call(self, method, params, seconds=30):
        self.number += 1
        mine = self.number
        self._send({"id": mine, "method": method, "params": params})
        end = time.time() + seconds
        while time.time() < end:
            for m in list(self.seen):
                if m.get("id") == mine and "method" not in m:
                    return m.get("result", {"ERROR": m.get("error")})
            time.sleep(0.05)
        raise TimeoutError(method)

    def notes(self, method):
        return [m for m in list(self.seen) if m.get("method") == method]

    def requests(self):
        """Questions by the app, such as approvals. The trial never answers them."""
        return [m for m in list(self.seen) if "method" in m and "id" in m]

    def wait_turns(self, count, seconds=60):
        end = time.time() + seconds
        while time.time() < end:
            if len(self.notes("turn/completed")) >= count:
                return True
            if self.requests():
                return True
            time.sleep(0.1)
        return False

    def cli(self, *args):
        return subprocess.run([self.binary, *args], cwd=self.work, env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def close(self):
        self.proc.terminate()
        self.proc.wait(10)
