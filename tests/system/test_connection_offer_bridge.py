"""The desktop's settings bridge against the real settings helper (#572).

The bridge's own tests replace the helper. Here Node loads the bridge that every
desktop host loads, and the helper is a real `python -m teamup_client.settings`.
"""

import hashlib
import json
import shutil
import socket
import subprocess
import sys

from teamup_client._config import create_connection_profile

from tests._env import PROCESS_START_TIMEOUT, minimal_env, short_socket_dir
from tests._private import private_data_dir
from tests._source import CLIENT_PYTHONPATH, ROOT

BRIDGE = """
const {createSettings, runHelper} = require(process.argv[1]);
const {base, directory, helper, closed} = JSON.parse(process.argv[2]);
const requests = [];
let restarts = 0;
const origin = "teamup://console";
(async () => {
  const settings = await createSettings({
    base, directory, storage: {}, actions: {}, restart: () => { restarts++; },
    invoke: request => { requests.push(request); return runHelper(helper, request, process.env); },
  });
  const send = async body => (await settings.handle({
    url: origin + "/api/settings", initiatorOrigin: origin, method: "POST",
    headers: new Headers({"Content-Type": "application/json"}),
    arrayBuffer: async () => Buffer.from(JSON.stringify(body)),
  })).json();
  await send({op: "list"});
  const probe = await send({op: "test", provider: "http", fields: {url: closed}});
  const offer = await send({op: "alternatives"});
  requests.length = 0;
  const selected = await send({op: "select", id: offer.alternatives[0].id});
  await new Promise(resolve => setImmediate(resolve));
  console.log(JSON.stringify({probe, offer, selected, afterSelect: requests, restarts}));
})();
"""


def test_the_offer_and_the_failure_class_come_from_the_real_helper(tmp_path):
    node = shutil.which("node")
    assert node is not None, "Node.js is required for the settings bridge test"
    with socket.socket() as reserved:
        # Nothing listens there once it is closed. macOS lets a connection to a
        # port that is only bound time out instead of refusing it.
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    with short_socket_dir() as directory:
        root = private_data_dir(tmp_path) if sys.platform == "win32" else directory.resolve()
        base = root / "a" / "client.json"
        create_connection_profile(base, "https://team.example.com:8443", None, None)
        office = root / "office" / "client.json"
        if sys.platform == "win32":
            # A managed SSH profile forwards to a Unix socket, which native Windows does not offer.
            transport = "https"
            create_connection_profile(office, "https://office.example.com", None, None)
        else:
            transport = "ssh"
            create_connection_profile(
                office, "http://127.0.0.1:8765", {"host": "deploy@team-server", "remote_port": 8765}, None,
            )
        row = {"id": "office", "name": "Office", "mode": "native", "provider": "ssh", "fields": {}, "config": str(office)}
        # A saved connection whose profile file is gone is not offered.
        gone = {**row, "id": "gone", "config": str(root / "gone" / "client.json")}
        state = root / "state"
        state.mkdir()
        key = hashlib.sha256(json.dumps([str(base), ""], separators=(",", ":")).encode()).hexdigest()[:16]
        (state / f"connections-{key}.json").write_text(json.dumps({"profiles": [row, gone], "active": "default"}))
        before = base.read_bytes()
        done = subprocess.run(
            [node, "-e", BRIDGE, str(ROOT / "client/shared/desktop/settings.cjs"), json.dumps({
                "base": str(base), "directory": str(state),
                "closed": f"http://127.0.0.1:{port}",
                "helper": [sys.executable, "-m", "teamup_client.settings", str(root / "ssh.py")],
            })],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}), capture_output=True, text=True,
            check=False, timeout=PROCESS_START_TIMEOUT,
        )
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == {
            "probe": {"error": "connection_failed"},
            "offer": {"alternatives": [
                {"id": "office", "name": "Office", "transport": transport},
            ]},
            "selected": {"state": "switching"}, "afterSelect": [], "restarts": 1,
        }
        assert base.read_bytes() == before
