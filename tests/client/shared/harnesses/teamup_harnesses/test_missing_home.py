"""The Client and its adapters when the process has no home directory (#813).

A service account, or a container without ``HOME`` and without a passwd entry,
has no home directory, so ``Path.home()`` raises. A default under ``~`` is then
not found: the Driver of that kind is unavailable and the Client still starts.
"""

import json
import os
import posixpath
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from teamup_harnesses import antigravity, dsh, kimi, zcode

from tests._env import client_driver_kinds, minimal_env
from tests._source import CLIENT_PYTHONPATH, ROOT

# Codex and Antigravity have defaults of their own. Disabled, they leave dsh,
# kimi and zcode, whose default state lies under the home directory.
HOME_DEFAULTS_ONLY = {"codex_command": [], "antigravity_command": []}

# Each child imports tests/_no_home.py before anything else, so that neither
# a home variable nor a passwd entry names a home before an adapter is imported.
# The harness kinds a Client constructs from a profile, as tests/_env.py names
# them, and whether the child can find a home directory at all.
LIST_HARNESSES = """
import tests._no_home
import json, pathlib, sys
from tests._env import client_driver_kinds
try:
    pathlib.Path.home()
except RuntimeError:
    home = False
else:
    home = True
print(json.dumps({"home": home, "kinds": sorted(client_driver_kinds(json.loads(sys.argv[1])))}))
"""

# The Client's entry point, run as ``python -m teamup_client.main`` runs it.
START_CLIENT = """
import tests._no_home
import runpy
runpy.run_module("teamup_client.main", run_name="__main__")
"""


def client_process(*arguments):
    """Run one Client process that has no home directory."""
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=ROOT,
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, no_home=True),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def lose_the_home_directory(monkeypatch):
    """Make ``Path.home()`` fail as it does when no home directory can be found.

    This process imported the adapters with a home, so their constants also take
    the value an import without one leaves.
    """

    def home(cls):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(home))
    monkeypatch.setattr(dsh, "DSH_STATE", None)
    monkeypatch.setattr(kimi, "KIMI_DESKTOP_STATE", None)
    monkeypatch.setattr(kimi, "KIMI_CLI_STATE", None)


def test_no_home_directory_leaves_every_home_default_not_found(monkeypatch):
    lose_the_home_directory(monkeypatch)
    monkeypatch.setattr(antigravity.shutil, "which", lambda _: None)

    assert dsh.default_dsh_state({}) == ""
    assert kimi.default_kimi_state("darwin") == ""
    assert kimi.default_kimi_state("linux") == ""
    assert zcode.default_zcode_state() == ""
    assert antigravity.default_antigravity_command("linux", {}) == ()
    assert antigravity.default_antigravity_command("darwin", {}) == ()
    assert client_driver_kinds(HOME_DEFAULTS_ONLY) == {"claude-code"}


def test_dsh_home_still_names_the_state_without_a_home_directory(tmp_path, monkeypatch):
    lose_the_home_directory(monkeypatch)
    state = tmp_path / "teamup-wake.state.json"
    state.write_text("{}", encoding="utf-8")

    assert dsh.default_dsh_state({}) == ""
    assert dsh.default_dsh_state({"DSH_HOME": str(tmp_path)}) == str(state)


def test_no_home_leaves_posix_without_a_passwd_entry(monkeypatch):
    """What tests/_no_home.py does on POSIX, run here against the real posixpath."""
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "getuid", lambda: 0, raising=False)  # Windows has no os.getuid.
    monkeypatch.delenv("HOME", raising=False)
    # The stand-in replaces pwd; this puts the real module back afterwards.
    monkeypatch.setitem(sys.modules, "pwd", None)

    runpy.run_module("tests._no_home")

    # Any uid is refused, so os.path.expanduser leaves the ``~`` in place,
    # which is when Path.home() raises.
    with pytest.raises(KeyError):
        sys.modules["pwd"].getpwuid(os.getuid())
    assert posixpath.expanduser("~") == "~"


def test_client_starts_without_a_home_directory():
    """A missing home directory is reported per harness, not raised at import."""
    listed = client_process("-c", LIST_HARNESSES, json.dumps(HOME_DEFAULTS_ONLY))
    assert listed.returncode == 0, listed.stderr
    harnesses = json.loads(listed.stdout)
    # Not expected on a normal runner: the child has no home variable and no
    # passwd entry. It keeps the test from claiming something it did not see.
    if harnesses["home"]:
        pytest.skip("The child found a home directory although it should have none")
    assert harnesses["kinds"] == ["claude-code"]

    started = client_process("-c", START_CLIENT, "init-binding")
    assert started.returncode == 0, started.stderr
    assert set(json.loads(started.stdout)) == {
        "binding_key", "member_token", "harness_instance_id", "session_key",
    }
