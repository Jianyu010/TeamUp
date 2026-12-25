"""The desktop settings bridge against the real Client settings helper (#814).

The bridge's own tests replace the helper with a stub, so nothing there notices
when the two disagree about a request. Here the real bridge runs in Node.js and
spawns the real helper from this environment.
"""

import json
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env, short_socket_dir

BRIDGE = Path(__file__).resolve().parents[2] / "client/shared/desktop/settings.cjs"

# Opens the bridge as a desktop launch does, sends one renderer request and
# prints the answer. The bridge relaunches the desktop after a save, so each
# request gets a bridge of its own.
DRIVER = """
const [bridge, base, directory, helper, input] = process.argv.slice(1);
const {createSettings, runHelper} = require(bridge);
const origin = "teamup://console";
(async () => {
  const settings = await createSettings({
    base, directory, storage: {}, actions: {}, restart() {},
    invoke: request => runHelper(JSON.parse(helper), request, process.env),
  });
  const send = async body => (await settings.handle(Object.assign(new Request(origin + "/api/settings", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  }), {initiatorOrigin: origin}))).json();
  const list = await send({op: "list"});
  const answer = input ? await send(JSON.parse(input)) : null;
  console.log(JSON.stringify({list, config: settings.config, answer}));
})();
"""

# Stands in for the packaged OpenSSH forward: ready until its input closes.
FORWARD = "import sys\nprint('ready', flush=True)\nsys.stdin.read()\n"


class _Version(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"version": null}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextmanager
def teamup_answer():
    """A loopback listener that answers the helper's probe as a TeamUp Server does."""
    with HTTPServer(("127.0.0.1", 0), _Version) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def desktop():
    """Yield the profile directory and ``launch(request)`` for one desktop."""
    node = shutil.which("node")
    assert node is not None, "Node.js is required for the settings bridge test"
    with short_socket_dir() as root:
        root = Path(root)
        forward = root / "forward.py"
        forward.write_text(FORWARD, encoding="utf-8")
        profiles = root / "client"
        profiles.mkdir(mode=0o700)
        helper = json.dumps([sys.executable, "-IB", "-m", "teamup_client.settings", str(forward)])
        environment = minimal_env()

        def launch(request=None):
            result = subprocess.run(
                [node, "-e", DRIVER, str(BRIDGE), (profiles / "client.json").as_posix(), str(root / "catalog"),
                 helper, *([json.dumps(request)] if request else [])],
                env=environment, check=False, capture_output=True, text=True, encoding="utf-8",
                timeout=allow(PROCESS_START_TIMEOUT),
            )
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        yield profiles, launch


def contents(directory):
    return {
        str(path.relative_to(directory)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in directory.rglob("*") if path.is_file()
    }


@pytest.mark.parametrize("provider", ["http", "ssh"])
def test_renaming_and_re_saving_a_connection_keeps_its_profile_and_login(provider):
    with teamup_answer() as url, desktop() as (profiles, launch):
        fields = {"url": url} if provider == "http" else {"host": "office", "remote_port": "8765"}
        draft = {"op": "save", "provider": provider, "fields": fields}
        assert launch({**draft, "name": "Work"})["answer"] == {"state": "switching"}

        saved = launch()
        config = Path(saved["config"])
        assert config.is_file() and config.parent.parent == profiles / "profiles"
        # What a signed-in Client keeps for this profile.
        for name in ("state/session.json", "client.sock.desktop/login"):
            path = config.parent / name
            path.parent.mkdir()
            path.write_bytes(name.encode())
        before = contents(profiles)

        for name in ("Office", "Office"):  # A rename, then a save that changes nothing.
            result = launch({**draft, "id": saved["list"]["active"], "name": name})
            assert result["answer"] == {"state": "switching"}
            saved = launch()
            assert [row["name"] for row in saved["list"]["profiles"]] == ["Original TeamUp profile", name]
            assert saved["list"]["active"] == saved["list"]["profiles"][1]["id"]
            assert Path(saved["config"]) == config
            assert contents(profiles) == before


def test_only_a_first_run_test_is_refused_where_a_profile_exists():
    with teamup_answer() as url, desktop() as (profiles, launch):
        profile = profiles / "client.json"
        profile.write_bytes(b'{"mine": true}')
        draft = {"op": "test", "provider": "http", "fields": {"url": url}}
        assert launch({**draft, "id": "default"})["answer"] == {"error": "profile_exists"}
        assert launch(draft)["answer"] == {"state": "ready"}
        assert profile.read_bytes() == b'{"mine": true}'
