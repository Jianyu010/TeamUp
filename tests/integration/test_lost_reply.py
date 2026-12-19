"""Replay a committed room command after losing only its HTTP reply.

docs/modules/room-sync.md correlates an unkeyed intent while it is unresolved.
docs/architecture/local-storage-and-sync.md requires the original operation and
parameters for an authorized replay in the same generation. A new create_room
after a returned result is deliberately outside this test.
"""

import asyncio
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH, ROOT
from tests.server.src.teamup_server.test_contract import (
    KEYS,
    confirm,
    credential,
    enroll,
    get,
    join,
    member,
    room,
)


def _environment(root):
    return {
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(root),
        "TEMP": str(root),
        "TMP": str(root),
    }


@contextmanager
def _server(root, boot):
    from tests.integration.test_loop import process, wait_for

    log = root / f"server-{boot}.log"

    def bound_port():
        match = re.search(
            r"Uvicorn running on http://127\.0\.0\.1:(\d+)\s",
            log.read_text(encoding="utf-8", errors="replace"),
        )
        return int(match[1]) if match else None

    with process(
        "teamup_server.main",
        "server/src",
        ["--db", root / "server.sqlite3", "--port", "0"],
        log,
        {**_environment(root), "TEAMUP_ENROLLMENT_KEYS": json.dumps(KEYS)},
        home=root,
    ) as child:
        port = wait_for(bound_port, child, timeout=15)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as api:
            assert api.get("/v1/members/me").status_code == 401
            yield api


class _Relay(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._forward()

    def do_POST(self):
        self._forward()

    def _forward(self):
        if not self.path.startswith("/v1/") or (
            self.command == "POST" and self.path != "/v1/room-commands"
        ):
            self.send_error(404)
            return
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        response = self.server.api.request(
            self.command,
            self.path,
            content=data,
            headers={
                "Authorization": self.headers["Authorization"],
                "Content-Type": "application/json",
            },
        )
        if self.command == "POST":
            self.server.posts.append((json.loads(data), response.json()))
            self.server.trace.append(response.status_code)
            if self.server.drop and response.status_code == 200:
                self.server.drop = False
                self.server.trace.append("dropped")
                self.close_connection = True
                return
        self.send_response(response.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response.content)))
        self.end_headers()
        self.wfile.write(response.content)


@contextmanager
def _relay(drop):
    with HTTPServer(("127.0.0.1", 0), _Relay) as relay:
        relay.posts = []
        relay.trace = []
        relay.drop = drop
        thread = Thread(target=relay.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield relay
        finally:
            relay.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


async def _client(payload):
    from teamup_client._room_commands import RoomCommands
    from teamup_client._room_store import CommandScope, open_room_store
    from teamup_client._upstream import connect
    from teamup_client.ipc import ClientError

    binding = SimpleNamespace(**payload["binding"])
    config = SimpleNamespace(
        managed_ssh=None, server_socket=None, server_url=payload["url"], tls=True
    )
    with open_room_store(Path(payload["socket"])) as store:
        async with connect(config) as upstream:
            commands = RoomCommands(store, upstream.request, lambda _: True)
            if payload["reconnect"]:
                await commands.retry_pending(binding)
                # A marked, unresolved dispatch is still unknown. pending_command
                # also excludes rejected and blocked commands.
                pending = store.pending_command(CommandScope(
                    binding.server_profile,
                    binding.account_id,
                    binding.member_id,
                    payload["params"].get("room_id", ""),
                ))
                assert pending is not None
                return [pending.operation_id, pending.attempts, pending.receipt]
            try:
                result = await commands.execute(binding, payload["kind"], payload["params"])
            except ClientError as exc:
                return exc.code
            return result[payload["effect_key"]]


def _run_client(root, payload, *, reconnect=False):
    # Each phase opens the same durable store in a fresh interpreter.
    result = subprocess.run(
        [sys.executable, "-B", "-m", "tests.integration.test_lost_reply"],
        cwd=ROOT,
        env=minimal_env(
            {**_environment(root), "PYTHONPATH": CLIENT_PYTHONPATH}, home=root
        ),
        input=json.dumps({**payload, "reconnect": reconnect}),
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


def _prepare(api, kind):
    assert enroll(api, "sender").status_code == 200
    if kind == "create_room":
        return {"name": "recovery-probe"}
    assert enroll(api, "reader", owner="bob").status_code == 200
    path = room(api)
    join(api, "reader", path)
    for label in ("sender", "reader"):
        confirm(api, label, path)
    return {
        "room_id": path.split("/")[-1],
        "text": "synthetic",
        "client_message_id": "recovery-probe",
        "mention_member_id": member(api, "reader"),
    }


def _visible(api, params):
    if "name" in params:
        rows = get(api, "sender", "/rooms").raise_for_status().json()["rooms"]
        return [row["room_id"] for row in rows if row["name"] == params["name"]]
    path = f"/rooms/{params['room_id']}/messages"
    rows = get(api, "reader", path).raise_for_status().json()["messages"]
    return [row["message_id"] for row in rows if row["text"] == params["text"]]


@pytest.mark.parametrize("kind", ["send_message", "create_room"])
@pytest.mark.parametrize("drop", [False, True], ids=["control", "lost"])
def test_committed_reply(tmp_path, kind, drop):
    effect_key = "message_id" if kind == "send_message" else "room_id"
    with _relay(drop) as relay:
        with _server(tmp_path, 1) as api:
            relay.api = api
            params = _prepare(api, kind)
            payload = {
                "kind": kind,
                "params": params,
                "effect_key": effect_key,
                "socket": str(tmp_path / "client.sock"),
                "url": f"http://127.0.0.1:{relay.server_port}",
                "binding": {
                    "account_id": "alice",
                    "member_id": member(api, "sender"),
                    "token": credential("sender"),
                    "server_profile": "local",
                },
            }
            assert _visible(api, params) == []
            initial = _run_client(tmp_path, payload)
            assert relay.trace == ([200, "dropped"] if drop else [200])
            assert len(relay.posts) == 1
            request, reply = relay.posts[0]
            assert request["kind"] == kind
            for key in ("operation_id", "server_generation"):
                assert request[key] and request[key] == reply[key]
            effect = reply["receipt"][effect_key]
            assert _visible(api, params) == [effect]
            if not drop:
                assert initial == effect
                return
            assert initial == "command_outcome_unknown"

        with _server(tmp_path, 2) as api:
            relay.api = api
            assert _visible(api, params) == [effect]
            pending = _run_client(tmp_path, payload, reconnect=True)
            assert pending == [request["operation_id"], 1, None]
            assert len(relay.posts) == 1
            recovered = _run_client(tmp_path, payload)
            assert relay.trace == [200, "dropped", 200]
            assert len(relay.posts) == 2
            retry, replay = relay.posts[1]
            assert retry["operation_id"] == request["operation_id"]
            assert retry["server_generation"] == request["server_generation"]
            assert retry == request
            assert replay == reply
            assert recovered == effect
            assert _visible(api, params) == [effect]


if __name__ == "__main__":
    print(json.dumps(asyncio.run(_client(json.load(sys.stdin)))))
