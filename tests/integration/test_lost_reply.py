"""Replay a committed room command after losing only its HTTP reply.

docs/modules/room-sync.md correlates an unkeyed intent while it is unresolved.
docs/architecture/local-storage-and-sync.md requires the original operation and
parameters for an authorized replay in the same generation. A new create_room
after a returned result is deliberately outside this test.
"""

import asyncio
import json
import re
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import httpx
import pytest
from teamup_client import ipc
from teamup_client.ipc import ClientError, call

from tests.contract.backend_parity.private_release_helpers import fixture_directory
from tests.integration.test_loop import Developer, private_data_dir, process, wait_for
from tests.server.src.teamup_server.test_contract import (
    KEYS,
    confirm,
    enroll,
    get,
    join,
    member,
)


@contextmanager
def _server(root, boot, sender):
    keys = {**KEYS, "alice": sender.enrollment_key}
    env = {
        "TEAMUP_ENROLLMENT_KEYS": json.dumps(keys),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(root),
        "TEMP": str(root),
        "TMP": str(root),
    }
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
        ["--db", private_data_dir(root) / "server.sqlite3", "--port", "0"],
        log,
        env,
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

    def handle(self):
        # Pin late requests to their own boot. Background heartbeats and the
        # event stream can still be in flight when the daemon shuts down.
        self.api, self.reads, stopping = self.server.boot
        if stopping.is_set():
            return
        try:
            super().handle()
        except (OSError, httpx.HTTPError, RuntimeError):
            if not stopping.is_set():
                raise

    def do_GET(self):
        self._forward()

    def do_POST(self):
        self._forward()

    def _forward(self):
        if not self.path.startswith("/v1/"):
            self.send_error(404)
            return
        headers = {
            "Authorization": self.headers["Authorization"],
            "Content-Type": "application/json",
            "Accept": self.headers.get("Accept", "*/*"),
        }
        if self.path == "/v1/events":
            self._events(headers)
            return
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        response = self.api.request(
            self.command, self.path, content=data, headers=headers
        )
        if self.command == "POST" and self.path == "/v1/room-commands":
            request = json.loads(data)
            if request["kind"] == self.server.kind:
                self.server.posts.append((request, response.json()))
                self.server.trace.append(response.status_code)
                if self.server.hold is not None:
                    self.server.hold.wait(30)
                if self.server.drop and response.status_code == 200:
                    self.server.drop = False
                    self.server.trace.append("dropped")
                    self.close_connection = True
                    return
        if self.command == "GET" and response.status_code == 200:
            self.reads.add(self.path.split("?")[0])
        self.send_response(response.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response.content)))
        self.end_headers()
        self.wfile.write(response.content)

    def _events(self, headers):
        # Forward the real event stream so the daemon runs its own recovery.
        url = self.api.base_url.join(self.path)
        with httpx.stream("GET", url, headers=headers, trust_env=False, timeout=30) as stream:
            self.send_response(stream.status_code)
            self.send_header("Content-Type", stream.headers["Content-Type"])
            self.end_headers()
            if stream.status_code == 200:
                self.reads.add(self.path)
            for chunk in stream.iter_bytes():
                self.wfile.write(chunk)


class _RelayServer(ThreadingHTTPServer):
    """The relay's listener: a Client start opens many connections at once, and the default
    backlog of 5 loses the excess."""

    request_queue_size = 128


@contextmanager
def _relay(kind, drop):
    with _RelayServer(("127.0.0.1", 0), _Relay) as relay:
        relay.daemon_threads = False
        relay.kind = kind
        relay.posts = []
        relay.trace = []
        relay.drop = drop
        relay.hold = None
        thread = Thread(target=relay.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield relay
        finally:
            relay.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def _call(sender, method, **params):
    return asyncio.run(call(sender.socket_path, sender.binding_key, method, params))


def _prepare(api, sender, kind):
    _call(sender, "register", name="Sender", description="Tests command recovery.")
    if kind == "create_room":
        return {"name": "recovery-probe"}
    assert enroll(api, "reader", owner="bob").status_code == 200
    room_id = _call(sender, "create_room", name="Fixture")["room_id"]
    board = _call(sender, "get_board", room_id=room_id)
    _call(sender, "ack_board", room_id=room_id, version=board["version"])
    path = f"/rooms/{room_id}"
    join(api, "reader", path)
    confirm(api, "reader", path)
    return {
        "room_id": room_id,
        "text": "synthetic",
        "client_message_id": "recovery-probe",
        "mention_member_id": member(api, "reader"),
    }


def _visible(api, sender, params):
    if "name" in params:
        rows = _call(sender, "list_rooms")["rooms"]
        return [row["room_id"] for row in rows if row["name"] == params["name"]]
    path = f"/rooms/{params['room_id']}/messages"
    rows = get(api, "reader", path).raise_for_status().json()["messages"]
    return [row["message_id"] for row in rows if row["text"] == params["text"]]


@contextmanager
def _stack(root, boot, sender, relay):
    with _server(root, boot, sender) as api:
        stopping = Event()
        reads = set()
        relay.boot = api, reads, stopping
        with sender.daemon() as child:
            try:
                yield api, child, reads
            finally:
                stopping.set()


@pytest.mark.parametrize("kind", ["send_message", "create_room"])
@pytest.mark.parametrize("drop", [False, True], ids=["control", "lost"])
def test_committed_reply(kind, drop):
    effect_key = "message_id" if kind == "send_message" else "room_id"
    with fixture_directory() as directory, _relay(kind, drop) as relay:
        root = Path(directory)
        sender = Developer(root, "alice", relay.server_port)
        with _stack(root, 1, sender, relay) as (api, _, _):
            params = _prepare(api, sender, kind)
            assert _visible(api, sender, params) == []
            if drop:
                with pytest.raises(ClientError) as error:
                    _call(sender, kind, **params)
                assert error.value.code == "command_outcome_unknown"
            else:
                initial = _call(sender, kind, **params)
            assert relay.trace == ([200, "dropped"] if drop else [200])
            assert len(relay.posts) == 1
            request, reply = relay.posts[0]
            for key in ("operation_id", "server_generation"):
                assert request[key] and request[key] == reply[key]
            effect = reply["receipt"][effect_key]
            assert _visible(api, sender, params) == [effect]
            if not drop:
                assert initial[effect_key] == effect
                return

        with _stack(root, 2, sender, relay) as (api, child, reads):
            # Only the restarted daemon has issued requests since this boot.
            # Wait for verified membership, stream and inbox catch-up before IPC.
            expected = {"/v1/members/me", "/v1/events", "/v1/inbox"}
            wait_for(lambda: expected <= reads, child, timeout=20)
            status = _call(sender, "binding_status")
            assert status["bound_member"]["member_id"] == request["expected_member_id"]
            with pytest.raises(ClientError) as denied:
                asyncio.run(call(sender.socket_path, "wrong-key", kind, params))
            assert denied.value.code == "unauthorized"
            assert _visible(api, sender, params) == [effect]
            assert len(relay.posts) == 1
            recovered = _call(sender, kind, **params)
            assert relay.trace == [200, "dropped", 200]
            assert len(relay.posts) == 2
            retry, replay = relay.posts[1]
            assert retry["operation_id"] == request["operation_id"]
            assert retry["server_generation"] == request["server_generation"]
            assert retry == request
            assert replay == reply
            assert recovered[effect_key] == effect
            assert _visible(api, sender, params) == [effect]


async def _time_out_after_the_commit(monkeypatch, relay, sender, params):
    """Send a message whose time limit runs out once the Server has committed it."""
    limits = []
    timeout = asyncio.timeout

    def recording(delay):
        limits.append(timeout(delay))
        return limits[-1]

    with monkeypatch.context() as patched:
        patched.setattr(asyncio, "timeout", recording)
        sending = asyncio.create_task(
            call(sender.socket_path, sender.binding_key, "send_message", params)
        )
        while not relay.posts and not sending.done():
            await asyncio.sleep(0.02)
        if not sending.done():
            [limit] = limits
            limit.reschedule(asyncio.get_running_loop().time())
        await sending


def test_a_call_that_times_out_after_the_commit_is_retried_without_a_duplicate(monkeypatch):
    """The Client commits the message, then takes too long to answer its caller."""
    with fixture_directory() as directory, _relay("send_message", False) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, _, _):
            params = _prepare(api, sender, "send_message")
            relay.hold = Event()
            try:
                with pytest.raises(ClientError) as error:
                    asyncio.run(_time_out_after_the_commit(monkeypatch, relay, sender, params))
                assert error.value.code == "unavailable"
                assert error.value.message == ipc.TIMED_OUT
                # The message is there although its sender saw a failure.
                [effect] = _visible(api, sender, params)
            finally:
                relay.hold.set()
            assert _call(sender, "send_message", **params)["message_id"] == effect
            assert _visible(api, sender, params) == [effect]
