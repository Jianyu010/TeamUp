"""The Windows bridge runs in WSL; exercise its actual exec into a runtime."""

import json
import subprocess
import sys
from pathlib import Path

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._source import CLIENT_PYTHONPATH

BRIDGE = (
    Path(__file__).resolve().parents[4] / "client/windows-wsl/desktop/launch-wsl.py"
)


def test_bridge_enters_selected_runtime_without_shell_interpolation(tmp_path):
    runtime = tmp_path / "runtime with spaces"
    runtime.mkdir()
    (runtime / "python").symlink_to(sys.executable)
    client = runtime / "teamup-client"
    client.write_text("unused")
    client.chmod(0o700)
    launcher = tmp_path / "launch.py"
    launcher.write_text("import json,sys;print(json.dumps(sys.argv[1:]))")
    profile = tmp_path / "literal $(nothing); profile.json"
    state = tmp_path / "launcher state"
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(BRIDGE),
            "--launcher",
            str(launcher),
            "--runtime",
            str(runtime),
            "--config",
            str(profile),
            "--state-dir",
            str(state),
        ],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == [
        "--config",
        str(profile),
        "--client",
        str(client),
        "--state-dir",
        str(state),
    ]


def test_bridge_rejects_missing_runtime_without_printing_a_launch_credential(tmp_path):
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(BRIDGE),
            "--launcher",
            str(tmp_path / "launch.py"),
            "--runtime",
            str(tmp_path / "missing"),
            "--config",
            str(tmp_path / "client.json"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 83
    assert completed.stdout == ""
    assert "Install the TeamUp Client runtime in WSL" in completed.stderr


def test_bridge_rejects_relative_wsl_configuration_paths(tmp_path):
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(BRIDGE),
            "--launcher",
            str(tmp_path / "launch.py"),
            "--runtime",
            "relative/runtime",
            "--config",
            str(tmp_path / "client.json"),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 1
    assert "absolute WSL paths" in completed.stderr
    assert completed.stdout == ""


def test_settings_requires_provider_before_entering_runtime():
    result = subprocess.run(
        [sys.executable, "-I", str(BRIDGE), "--settings", "--runtime", "/missing",
         "--config", "/fixture", "--launcher", "/launcher", "--state-dir", "/state"],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        check=False, text=True, capture_output=True, timeout=PROCESS_START_TIMEOUT,
    )
    assert result.returncode == 2
    assert "--settings requires --ssh-provider" in result.stderr


# Runs the bridge in a process whose user has no home: no HOME, no account entry.
WITHOUT_A_HOME = """
import os, pwd, runpy, sys
def unknown(_):
    raise KeyError
pwd.getpwuid = unknown
os.environ.pop("HOME", None)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_bridge_rejects_a_path_with_an_unknown_home(tmp_path):
    # #812: the desktop's own defaults start with "~/", so a WSL user without
    # a home reaches this without setting anything.
    def bridge(python=("-I",), extra=None, **changed):
        paths = {"launcher": tmp_path / "launch.py", "runtime": tmp_path / "runtime",
                 "config": tmp_path / "client.json", "state-dir": tmp_path / "state",
                 "ssh-provider": tmp_path / "ssh.py", **changed}
        return subprocess.run(
            [sys.executable, *python, str(BRIDGE),
             *(part for name, value in paths.items() for part in (f"--{name}", str(value)))],
            env=minimal_env(extra, home=tmp_path), capture_output=True, text=True, check=False,
            timeout=PROCESS_START_TIMEOUT,
        )

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "python").symlink_to(sys.executable)
    (runtime / "teamup-client").write_text("unused")
    (runtime / "teamup-client").chmod(0o700)
    (tmp_path / "launch.py").write_text("import json,sys;print(json.dumps(sys.argv[1:]))")

    cases = {"~teamup-no-such-user/": ("-I",), "~/": ("-I", "-c", WITHOUT_A_HOME)}
    for prefix, python in cases.items():
        for name in ("launcher", "runtime", "config", "state-dir", "ssh-provider"):
            result = bridge(python, **{name: prefix + "x"})
            assert (result.returncode, result.stdout) == (82, ""), (prefix, name)
            assert result.stderr == (
                "TeamUp could not find the home directory of the WSL user, which holds its "
                "runtime and profile. Create it, or use absolute WSL paths.\n"
            )

    # #858: the launcher can create a home that only its state or profile needs.
    never = tmp_path / "never-created"
    result = bridge(**{"state-dir": "~/state", "config": "~/client.json"}, extra={"HOME": str(never)})
    assert result.returncode == 0, result.stderr
    assert str(never / "state") in json.loads(result.stdout)
    # An account can name a home directory that was never created, or none.
    for home in (str(tmp_path / "never-created"), "/", ""):
        result = bridge(runtime="~/no-such-runtime", extra={"HOME": home})
        assert (result.returncode, result.stdout) == (82, ""), home
    # A runtime missing below a home that exists is only a missing runtime.
    assert bridge(runtime="~/no-such-runtime").returncode == 83

    result = bridge(runtime="~/runtime", config="~/client.json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[:4] == [
        "--config", str(tmp_path / "client.json"),
        "--client", str(tmp_path / "runtime" / "teamup-client"),
    ]
