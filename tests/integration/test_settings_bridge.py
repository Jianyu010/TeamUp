"""The desktop settings bridge against the real Client settings helper (#814, #572).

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
from tests._tls import Authority, closed_port, listener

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


def test_a_failed_direct_check_names_what_failed(tmp_path):
    # #572: the class comes from the helper's own probe and passes the bridge unchanged.
    authority = Authority(tmp_path)
    with (
        desktop() as (profiles, launch),
        listener(tls=authority.server_context()) as (untrusted, _),
        listener(lambda _h: (502, b"<html>Bad gateway</html>")) as (other, _),
    ):
        for provider, url, failure in (
            ("http", f"http://127.0.0.1:{closed_port()}", "connection_failed"),
            ("https", f"https://127.0.0.1:{untrusted}", "certificate_untrusted"),
            ("http", f"http://127.0.0.1:{other}", "server_unavailable"),
        ):
            draft = {"op": "test", "provider": provider, "fields": {"url": url}}
            assert launch(draft)["answer"] == {"error": failure}
        if sys.platform != "win32":  # Native Windows has no first-run setup.
            assert launch({**draft, "id": "default"})["answer"] == {"error": failure}
        assert contents(profiles) == {}


@pytest.mark.parametrize("name", ["~teamup-no-such-user", "~\ud800"], ids=["unknown user", "cannot be encoded"])
def test_a_file_below_a_home_that_cannot_be_found_is_unavailable(name):
    # #808: the helper used to end with a traceback, which the bridge reports as `unavailable`.
    with desktop() as (profiles, launch):
        for provider, fields in (
            ("https", {"url": "https://team.example.com", "ca_file": f"{name}/ca.pem"}),
            ("ssh", {"host": "office", "remote_port": "8765", "identity_file": f"{name}/id_test"}),
        ):
            draft = {"op": "test", "provider": provider, "fields": fields}
            assert launch(draft)["answer"] == {"error": "file_unavailable"}, provider
        assert contents(profiles) == {}


def test_the_ssh_offer_lists_what_the_helper_can_read_and_leaves_the_first_profile_alone():
    # #572: `alternatives` and the `select` behind the offer's button.
    with teamup_answer() as url, desktop() as (profiles, launch):
        team = {"op": "save", "provider": "http", "name": "Team", "fields": {"url": url}}
        ssh = {"op": "save", "provider": "ssh", "name": "Office",
               "fields": {"host": "deploy@office", "remote_port": "8765"}}
        saved = []
        for draft in (team, ssh):
            assert launch(draft)["answer"] == {"state": "switching"}
            saved.append(launch())
        first, office = saved
        back = {"op": "select", "id": first["list"]["active"]}
        assert launch(back)["answer"] == {"state": "switching"}
        before = contents(profiles)

        # The original profile was never created here, so it is not offered either.
        offer = launch({"op": "alternatives"})["answer"]
        assert offer == {"alternatives": [{"id": office["list"]["active"], "name": "Office", "transport": "ssh"}]}
        assert launch({"op": "select", "id": offer["alternatives"][0]["id"]})["answer"] == {"state": "switching"}
        assert launch()["config"] == office["config"]
        assert contents(profiles) == before

        # A saved connection whose profile file is gone is not offered.
        launch(back)
        Path(office["config"]).unlink()
        assert launch({"op": "alternatives"})["answer"] == {"alternatives": []}


@pytest.mark.parametrize("provider", ["http", "ssh"])
def test_a_connection_whose_profile_is_gone_can_be_saved_again_and_removed(provider):
    # #763: Settings could not remove it, and a save wrote no file.
    with teamup_answer() as url, desktop() as (profiles, launch):
        fields = {"url": url} if provider == "http" else {"host": "office", "remote_port": "8765"}
        draft = {"op": "save", "provider": provider, "name": "Work", "fields": fields}
        assert launch({"op": "save", "provider": "http", "name": "Other", "fields": {"url": url}})["answer"] == {
            "state": "switching"
        }
        assert launch(draft)["answer"] == {"state": "switching"}
        saved = launch()
        first, current = Path(saved["config"]), saved["list"]["active"]
        assert launch({"op": "remove", "id": current})["answer"] == {"error": "profile_present"}
        assert launch()["list"] == saved["list"]

        left = first.parent / "client.sock.rooms.sqlite3"
        left.write_bytes(b"old messages")
        first.unlink()
        before = contents(profiles)
        assert launch({**draft, "id": current})["answer"] == {"state": "switching"}
        saved = launch()
        second, current = Path(saved["config"]), saved["list"]["active"]
        assert second.is_file() and second.parent != first.parent
        assert [row["name"] for row in saved["list"]["profiles"]] == ["Original TeamUp profile", "Other", "Work"]
        assert before.items() <= contents(profiles).items()

        # The folder is away, as with a disk that is not connected, with or
        # without an empty folder in its place. Nothing is removed unasked.
        folder, away = profiles / "profiles", profiles / "away"
        folder.rename(away)
        for place in (False, True):
            if place:
                folder.mkdir()
                assert list(folder.iterdir()) == []
            assert launch({"op": "remove", "id": current})["answer"] == {"error": "profile_undecided"}
            assert launch({**draft, "id": current})["answer"] == {"error": "profile_undecided"}
        assert launch()["list"] == saved["list"]
        folder.rmdir()
        away.rename(folder)
        # It is back, so an earlier question no longer allows anything.
        sure = {"op": "remove", "id": current, "confirm_undecided": True}
        assert launch(sure)["answer"] == {"error": "profile_present"}

        second.unlink()
        second.mkdir()
        assert launch(sure)["answer"] == {"error": "profile_blocked"}
        assert launch({**draft, "id": current})["answer"] == {"error": "profile_blocked"}
        second.rmdir()
        before = contents(profiles)
        assert launch({"op": "remove", "id": current})["answer"] == {"state": "switching"}
        after = launch()
        assert after["list"]["active"] == "default"
        assert [row["name"] for row in after["list"]["profiles"]] == ["Original TeamUp profile", "Other"]
        assert contents(profiles) == before and left.read_bytes() == b"old messages"
        assert launch(draft)["answer"] == {"state": "switching"}


def test_a_connection_whose_whole_folder_was_deleted_can_be_removed_after_a_yes():
    # #763: nobody can tell this from a disk that is not connected.
    with teamup_answer() as url, desktop() as (profiles, launch):
        draft = {"op": "save", "provider": "http", "name": "Work", "fields": {"url": url}}
        assert launch(draft)["answer"] == {"state": "switching"}
        current = launch()["list"]["active"]
        shutil.rmtree(profiles / "profiles")
        assert launch({"op": "remove", "id": current})["answer"] == {"error": "profile_undecided"}
        yes = {"op": "remove", "id": current, "confirm_undecided": True}
        assert launch(yes)["answer"] == {"state": "switching"}
        assert launch()["list"]["active"] == "default"
        assert launch(draft)["answer"] == {"state": "switching"}
        assert Path(launch()["config"]).is_file()
