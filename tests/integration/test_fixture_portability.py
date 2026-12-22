import json
import socket
import sqlite3
from contextlib import ExitStack, closing, nullcontext
from types import SimpleNamespace

from test_codex_registration import create_workspace_escape
from test_codex_wake import CodexDeveloper
from test_loop import client_is_ready, endpoint_snapshot, process
from test_wake import harness_states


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
