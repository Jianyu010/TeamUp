import importlib.util
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_codex_registration import create_workspace_escape
from test_codex_wake import CodexDeveloper
from test_loop import (
    _STALL_WATCH,
    ROOT,
    Developer,
    _launch_env,
    client_is_ready,
    endpoint_snapshot,
    process,
    wait_for,
)
from test_wake import harness_states

from tests._env import (
    SOCKET_PATH_LIMIT,
    assert_socket_path_fits,
    minimal_env,
    real_home_values,
    short_socket_dir,
)


def test_database_readers_escape_uri_delimiters(tmp_path):
    directory = tmp_path / "space # %20 & (fixture)"
    directory.mkdir()
    socket = directory / "client.sock"
    database = socket.with_name("client.sock.notices.sqlite3")
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE notices (message_id TEXT, harness_state TEXT)")
        db.execute("INSERT INTO notices VALUES ('message', 'submitted')")
        db.commit()
    developer = SimpleNamespace(socket_path=socket)
    assert harness_states(developer) == {"message": "submitted"}
    assert CodexDeveloper.harness_states(developer) == {"message": {"submitted"}}


def test_workspace_escape_handles_special_characters(tmp_path):
    root = tmp_path / "R&D%20 (fixture)"
    root.mkdir()
    outside = root / "outside"
    outside.mkdir()
    escape = root / "escape"
    create_workspace_escape(outside, escape)
    assert escape.resolve() == outside.resolve()


def test_launch_ignores_stale_endpoint_before_start(tmp_path, monkeypatch):
    monkeypatch.setattr("test_loop.WINDOWS_ENDPOINT", True)
    endpoint = tmp_path / "client.sock"
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    endpoint.write_text(json.dumps({"port": listener.getsockname()[1]}))
    assert client_is_ready(endpoint)
    config = tmp_path / "client.json"
    config.write_text(json.dumps({"socket_path": str(endpoint)}))
    class Child:
        returncode = 0
        def poll(self):
            return 0
    def start(*args, **kwargs):
        assert endpoint.exists()
        return Child()
    monkeypatch.setattr("test_loop.subprocess.Popen", start)
    monkeypatch.setattr("test_loop._windows_tree", lambda *a, **kw: nullcontext(start(*a, **kw)))
    try:
        with process("teamup_client.main", "client/shared/src", ["serve", "--config", config], tmp_path / "log") as child:
            assert not client_is_ready(endpoint, child)
            # A different file with the old bytes and a live port is still stale.
            replacement = tmp_path / "replacement"
            replacement.write_bytes(endpoint.read_bytes())
            replacement.replace(endpoint)
            assert not client_is_ready(endpoint, child)
            # A fresh descriptor alone does not prove the Client is listening.
            with socket.socket() as offline:
                offline.bind(("127.0.0.1", 0))
                endpoint.write_text(json.dumps({"port": offline.getsockname()[1], "token": "new"}))
                assert not client_is_ready(endpoint, child)
            endpoint.write_text(json.dumps({"port": listener.getsockname()[1], "token": "new"}))
            assert client_is_ready(endpoint, child)
    finally:
        listener.close()


def test_restart_probe_leaves_the_stale_endpoint_free_for_removal(tmp_path, monkeypatch):
    """Only model the harness reader. Other applications can still hold the file."""
    monkeypatch.setattr("test_loop.WINDOWS_ENDPOINT", True)
    endpoint = tmp_path / "client.sock"
    with socket.socket() as offline, ExitStack() as readers:
        offline.bind(("127.0.0.1", 0))
        endpoint.write_text(json.dumps({"port": offline.getsockname()[1]}))
        child = SimpleNamespace(previous_endpoint=endpoint_snapshot(endpoint))
        opened = []
        original = type(endpoint).read_bytes

        def hold_read(path):
            if path != endpoint:
                return original(path)
            # Stretch any probe read across the Client's stale-file unlink.
            opened.append(readers.enter_context(path.open("rb")))
            return opened[-1].read()

        monkeypatch.setattr(type(endpoint), "read_bytes", hold_read)
        assert not client_is_ready(endpoint, child)
        endpoint.unlink()
        assert not opened


def test_readiness_failure_reports_child_stderr(tmp_path):
    log = tmp_path / "client.log"
    log.write_text(f"first line\n{ROOT}/client.py\n", encoding="utf-8")
    child = SimpleNamespace(
        args=("python", "-m", "teamup_client.main"),
        returncode=1,
        log_path=log,
        poll=lambda: 1,
    )
    with pytest.raises(AssertionError) as raised:
        wait_for(lambda: False, child)
    message = str(raised.value)
    assert "exited with status 1" in message
    assert "first line" in message
    assert str(ROOT) not in message
    assert "<repo>/client.py" in message


def test_readiness_timeout_reports_child_stderr(tmp_path):
    log = tmp_path / "client.log"
    log.write_text("stalled in startup\n", encoding="utf-8")
    child = SimpleNamespace(log_path=log, poll=lambda: None)
    with pytest.raises(AssertionError) as raised:
        wait_for(lambda: False, child, timeout=0.01)
    message = str(raised.value)
    assert "Timed out waiting for TeamUp readiness or notification" in message
    assert "stalled in startup" in message


def test_client_launch_arms_the_stall_watch_on_windows(monkeypatch):
    monkeypatch.setattr("test_loop.sys.platform", "win32")
    env = _launch_env("teamup_client.main", "client/shared/src", None, None)
    assert env["TEAMUP_TEST_CLIENT_STALL_DUMP"] == "1"
    assert str(_STALL_WATCH) in env["PYTHONPATH"].split(os.pathsep)
    # The launch argv keeps the -m shape the release witness observes.
    assert env["PYTHONPATH"].split(os.pathsep)[0] != str(_STALL_WATCH)
    server = _launch_env("teamup_server.main", "server/src", None, None)
    assert "TEAMUP_TEST_CLIENT_STALL_DUMP" not in server
    assert str(_STALL_WATCH) not in server["PYTHONPATH"]


def test_launch_prepends_to_pythonpath_and_keeps_the_stall_watch(monkeypatch, tmp_path):
    monkeypatch.setattr("test_loop.sys.platform", "win32")
    injected = tmp_path / "_slow_flush"
    env = _launch_env("teamup_client.main", "client/shared/src", None, None, prepend=[injected])
    entries = env["PYTHONPATH"].split(os.pathsep)
    assert entries[0] == str(injected)
    assert env["TEAMUP_TEST_CLIENT_STALL_DUMP"] == "1"
    assert str(_STALL_WATCH) in entries[1:]


def _stall_watch_module():
    spec = importlib.util.spec_from_file_location(
        "stall_watch", _STALL_WATCH / "sitecustomize.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# One line per dump of tests/_stacks.py; faulthandler's "Timeout (" is gone (#902).
DUMPED = "stall-watch: the Client's startup is still running"


def test_stall_watch_config_argument():
    module = _stall_watch_module()
    assert module.config_argument(["serve", "--config", "client.json"]) == "client.json"
    assert (
        module.config_argument(["-c", "serve", "--config", "other.json"])
        == "other.json"
    )
    assert module.config_argument(["--help"]) is None
    assert module.config_argument(["serve", "--config"]) is None


def _stall_watch_env():
    return minimal_env({
        "PYTHONPATH": str(_STALL_WATCH),
        "TEAMUP_TEST_CLIENT_STALL_DUMP": "1",
        "TEAMUP_TEST_CLIENT_STALL_SECONDS": "0.5",
    })


def test_stall_watch_dumps_when_the_client_is_not_ready(tmp_path):
    config = tmp_path / "client.json"
    endpoint = tmp_path / "client.sock"
    config.write_text(json.dumps({"socket_path": str(endpoint)}))
    command = [
        sys.executable, "-c", "import time; time.sleep(2)",
        "serve", "--config", str(config),
    ]
    stalled = subprocess.run(
        command, env=_stall_watch_env(), capture_output=True, text=True,
        timeout=20, check=False,
    )
    assert "stall-watch armed: 0.5s" in stalled.stderr
    assert DUMPED in stalled.stderr


def test_stall_watch_leaves_an_unchanged_stale_endpoint_unopened(tmp_path):
    config = tmp_path / "client.json"
    endpoint = tmp_path / "client.sock"
    config.write_text(json.dumps({"socket_path": str(endpoint)}))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        endpoint.write_text(
            json.dumps({"port": listener.getsockname()[1], "token": "stale"})
        )
        command = [
            sys.executable, "-c", "import time; time.sleep(2)",
            "serve", "--config", str(config),
        ]
        stalled = subprocess.run(
            command, env=_stall_watch_env(), capture_output=True, text=True,
            timeout=20, check=False,
        )
        listener.settimeout(0.05)
        with pytest.raises(TimeoutError):
            listener.accept()
    assert DUMPED in stalled.stderr


def test_stall_watch_cancels_after_the_endpoint_is_replaced(tmp_path):
    config = tmp_path / "client.json"
    endpoint = tmp_path / "client.sock"
    config.write_text(json.dumps({"socket_path": str(endpoint)}))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        endpoint.write_text(
            json.dumps({"port": listener.getsockname()[1], "token": "stale"})
        )
        command = [
            sys.executable, "-c", "import time; time.sleep(2)",
            "serve", "--config", str(config),
        ]
        child = subprocess.Popen(
            command, env=_stall_watch_env(), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        try:
            time.sleep(0.3)
            replacement = tmp_path / "replacement.sock"
            replacement.write_text(json.dumps({
                "port": listener.getsockname()[1], "token": "fresh",
            }))
            os.replace(replacement, endpoint)
            listener.settimeout(5)
            connection, _ = listener.accept()
            connection.close()
            _, stderr = child.communicate(timeout=20)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    assert "stall-watch armed: 0.5s" in stderr
    assert DUMPED not in stderr


def test_stall_watch_dumps_once_then_cancels_a_late_ready_client(tmp_path):
    config = tmp_path / "client.json"
    endpoint = tmp_path / "client.sock"
    config.write_text(json.dumps({"socket_path": str(endpoint)}))
    env = _stall_watch_env() | {"TEAMUP_TEST_CLIENT_STALL_SECONDS": "1.0"}
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        endpoint.write_text(
            json.dumps({"port": listener.getsockname()[1], "token": "stale"})
        )
        command = [
            sys.executable, "-c", "import time; time.sleep(2.5)",
            "serve", "--config", str(config),
        ]
        child = subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        lines = []
        try:
            # Do not race child startup: wait for the first dump before
            # replacing the endpoint, so the dump provably precedes readiness.
            while line := child.stderr.readline():
                lines.append(line)
                if DUMPED in line:
                    break
            replacement = tmp_path / "replacement.sock"
            replacement.write_text(json.dumps({
                "port": listener.getsockname()[1], "token": "fresh",
            }))
            os.replace(replacement, endpoint)
            listener.settimeout(5)
            connection, _ = listener.accept()
            connection.close()
            lines.append(child.stderr.read())
            assert child.wait(timeout=20) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    stderr = "".join(lines)
    assert "stall-watch armed: 1.0s" in stderr
    assert stderr.count(DUMPED) == 1


@pytest.fixture
def long_temporary_root(tmp_path, monkeypatch):
    """Make the temporary root too long to hold a Unix socket, as a deep TMPDIR is (#440)."""
    padding = max(8, SOCKET_PATH_LIMIT + 6 - len(os.fsencode(str(tmp_path))) - 1)
    root = tmp_path / ("x" * padding)
    root.mkdir()
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    assert Path(tempfile.gettempdir()).resolve() == root.resolve()
    assert len(os.fsencode(str(root))) >= SOCKET_PATH_LIMIT
    return root


def test_a_socket_directory_stays_short_private_and_unique_under_a_long_temporary_root(
    long_temporary_root,
):
    with short_socket_dir("tu-guard-") as first, short_socket_dir("tu-guard-") as second:
        assert first != second
        assert first.is_dir() and second.is_dir()
        developer = Developer(first, "alice", 1)
        # The deepest path a fixture puts below its directory.
        deepest = first / "state" / ("f" * 24) / "client.sock"
        assert_socket_path_fits(developer.socket_path)
        assert_socket_path_fits(deepest)
        if sys.platform != "win32":
            for folder in (first, second):
                assert stat.S_IMODE(folder.stat().st_mode) == 0o700
                assert folder.stat().st_uid == os.getuid()
                assert not folder.resolve().is_relative_to(long_temporary_root.resolve())
                for home in real_home_values().values():
                    real = Path(home).resolve()
                    # A home that is a filesystem root contains every path; the helper exempts it too.
                    assert real == Path(real.anchor) or not folder.resolve().is_relative_to(real)
            deepest.parent.mkdir(parents=True)
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(deepest))
    assert not first.exists() and not second.exists()


def test_a_socket_directory_is_removed_when_its_test_fails(long_temporary_root):
    with pytest.raises(RuntimeError, match="fixture failed"), short_socket_dir() as directory:
        (directory / "client.sock").touch()
        raise RuntimeError("fixture failed")
    assert not directory.exists()


def test_a_fixture_socket_that_would_not_bind_is_named(long_temporary_root):
    if sys.platform == "win32":
        # The endpoint is a file that names a loopback port; no limit applies.
        assert Developer(long_temporary_root, "alice", 1).socket_path.parent.is_dir()
        return
    with pytest.raises(AssertionError, match="short_socket_dir"):
        Developer(long_temporary_root, "alice", 1)


def test_the_zcode_bridge_fixture_runs_under_a_long_temporary_root(long_temporary_root):
    from test_zcode_wake_merge import (
        test_zcode_client_delivers_consecutive_mentions_by_platform as fake_bridge_scenario,
    )

    fake_bridge_scenario()
