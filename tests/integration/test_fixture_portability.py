import json
import socket
import sqlite3
from contextlib import closing, nullcontext
from types import SimpleNamespace

from test_codex_registration import create_workspace_escape
from test_codex_wake import CodexDeveloper
from test_loop import client_is_ready, process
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
            endpoint.write_text(json.dumps({"port": listener.getsockname()[1], "token": "new"}))
            assert client_is_ready(endpoint, child)
    finally:
        listener.close()
