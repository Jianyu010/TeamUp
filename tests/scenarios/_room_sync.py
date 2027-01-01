"""Exercise room sync over the public Server and Client interfaces."""

import json
import threading
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx

from tests.scenarios._scenario_browser import (
    account_cli,
    console_listener,
    console_login,
)
from tests.scenarios._stack import Api, Developer, Server, allow, new_secret, wait_for

COMMANDS = "/v1/room-commands"


def _backlog(server_class, address, handler):
    """A listener whose backlog takes a Client start's burst of connections; the default is 5."""
    class _Server(server_class):
        request_queue_size = 128

    return _Server(address, handler)


class LoopbackRelay:
    """Keep Client HTTP online while deterministically withholding all SSE hints."""

    def __init__(self, upstream, socket_path=None, *, forward_events=False):
        self.upstream = upstream
        self.forward_events = forward_events
        self.client = httpx.Client(base_url=upstream.url, timeout=8, trust_env=False)
        self.online = threading.Event()
        self.online.set()
        self._closing = threading.Event()
        self._calls = []
        self._lock = threading.Lock()
        self._pause = None
        self._member_override = None
        # A Server that predates the session status check ignores its parameter.
        self.without_session_status = False
        # A Server that predates refusal reasons sends the code and message alone.
        self.without_error_reason = False
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle(self):
                # A stopping Client can reset an idle keep-alive connection.
                with suppress(ConnectionResetError):
                    super().handle()

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                relay.forward(self)

            do_POST = do_GET

        self.socket_path = socket_path
        if socket_path is None:
            self.listener = _backlog(ThreadingHTTPServer, ("127.0.0.1", 0), Handler)
        else:
            from socketserver import ThreadingUnixStreamServer

            self.listener = _backlog(ThreadingUnixStreamServer, str(socket_path), Handler)
            self.listener.daemon_threads = True
            socket_path.chmod(0o600)
        self.thread = threading.Thread(target=self.listener.serve_forever, daemon=True)

    @property
    def url(self):
        if self.socket_path is not None:
            return "http://127.0.0.1:8765"
        return f"http://127.0.0.1:{self.listener.server_port}"

    @property
    def tls(self):
        return None

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self._closing.set()
        self.listener.shutdown()
        self.listener.server_close()
        self.thread.join()
        self.client.close()
        if self.socket_path is not None:
            self.socket_path.unlink(missing_ok=True)

    def calls(self, path, method="GET"):
        with self._lock:
            return [
                call
                for call in self._calls
                if (call.path, call.method) == (path, method)
            ]

    @contextmanager
    def report_member_as(self, confirmed_id, replacement_id):
        """Substitute the member ID in an otherwise authentic profile reply."""
        assert self._member_override is None
        self._member_override = confirmed_id, replacement_id
        try:
            yield
        finally:
            self._member_override = None

    @contextmanager
    def pause_exchange(self, path, method="GET", *, before=False, drop=False):
        """Hold one request before forwarding or one reply after the Server responds."""
        pause = ExchangePause(method, path, before, drop)
        with self._lock:
            assert self._pause is None, "A reply is already held"
            self._pause = pause
        try:
            yield pause
        finally:
            pause.release.set()
            with self._lock:
                self._pause = None

    def forward(self, handler):
        request = urlsplit(handler.path)
        params = parse_qs(request.query)
        query = {key: values[0] for key, values in params.items()}
        if self.without_session_status:
            params.pop("include_session_status", None)
        if not self.online.is_set():
            # Closing before any response bytes simulates a transport outage.
            self.record(Exchange(handler.command, request.path, query, None))
            handler.close_connection = True
            return
        if request.path == "/v1/events":
            self.record(Exchange(handler.command, request.path, query, None))
            if self.forward_events:
                self.stream_events(handler)
            else:
                self.idle_events(handler)
            return
        headers = {
            name: handler.headers[name]
            for name in ("Authorization", "Content-Type")
            if name in handler.headers
        }
        length = int(handler.headers.get("Content-Length", "0"))
        body = handler.rfile.read(length) if length else None
        operation_id = kind = None
        if handler.command == "POST" and request.path == COMMANDS and body:
            sent = json.loads(body)
            operation_id, kind = sent["operation_id"], sent.get("kind")
        held = operation_id, kind
        if not self._release_exchange(handler.command, request.path, held, before=True):
            handler.close_connection = True
            return
        try:
            response = self.client.request(
                handler.command,
                request.path,
                params=params,
                headers=headers,
                content=body,
            )
        except httpx.TransportError:
            handler.close_connection = True
            return
        content = response.content
        overridden = None
        if self.without_error_reason and response.status_code == 409:
            answer = response.json()
            answer["error"].pop("reason", None)
            content = json.dumps(answer).encode()
        if (
            (replacement := self._member_override) is not None
            and handler.command == "GET"
            and request.path == "/v1/members/me"
            and response.status_code == 200
        ):
            profile = response.json()
            if profile["member_id"] == replacement[0]:
                overridden = replacement[1]
                content = json.dumps({**profile, "member_id": overridden}).encode()
        self.record(
            Exchange(
                handler.command,
                request.path,
                query,
                response.status_code,
                operation_id,
                overridden,
                kind,
            )
        )
        if not self._release_exchange(
            handler.command, request.path, held, before=False
        ):
            handler.close_connection = True
            return
        with suppress(BrokenPipeError, ConnectionResetError):
            handler.send_response(response.status_code)
            for name in ("Content-Type", "Cache-Control", "Retry-After"):
                if name in response.headers:
                    handler.send_header(name, response.headers[name])
            handler.send_header("Content-Length", str(len(content)))
            handler.end_headers()
            handler.wfile.write(content)

    def record(self, call):
        with self._lock:
            self._calls.append(call)

    def stream_events(self, handler):
        handler.close_connection = True
        with (
            suppress(httpx.TransportError, BrokenPipeError, ConnectionResetError),
            self.client.stream(
                "GET",
                "/v1/events",
                timeout=None,
                headers={
                    "Authorization": handler.headers["Authorization"],
                    "Accept": "text/event-stream",
                },
            ) as response,
        ):
            handler.send_response(response.status_code)
            handler.send_header("Content-Type", response.headers["Content-Type"])
            handler.end_headers()
            for chunk in response.iter_raw():
                if self._closing.is_set() or not self.online.is_set():
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()

    def idle_events(self, handler):
        # Keep the subscription healthy while discarding every real Server hint.
        def chunk(data):
            handler.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            handler.wfile.flush()

        handler.close_connection = True
        with suppress(BrokenPipeError, ConnectionResetError):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            chunk(b"event: ready\ndata: {}\n\n")
            while not self._closing.wait(0.25) and self.online.is_set():
                chunk(b": keepalive\n\n")
            handler.wfile.write(b"0\r\n\r\n")

    def _release_exchange(self, method, path, held, *, before):
        with self._lock:
            pause = self._pause
            if (
                not pause
                or pause.claimed
                or (pause.method, pause.path, pause.before) != (method, path, before)
            ):
                return True
            pause.claimed = True
            pause.operation_id, pause.kind = held
        pause.reached.set()
        return pause.release.wait(allow(8)) and not pause.drop


@dataclass
class Exchange:
    method: str
    path: str
    query: dict[str, str]
    status: int | None
    operation_id: str | None = None
    overridden_member_id: str | None = None
    kind: str | None = None


@dataclass
class ExchangePause:
    method: str
    path: str
    before: bool
    drop: bool
    reached: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    claimed: bool = False
    # The room command that was held. A dropped one never becomes one of the calls.
    operation_id: str | None = None
    kind: str | None = None


class RoomSyncStack:
    account = "reader"
    writer_account = "writer"

    def __init__(self, ws, relay, api, password, writer_password):
        self.ws, self.relay, self.api = ws, relay, api
        self.password = password
        self.writer_password = writer_password
        self.bin_dir = relay.upstream.bin_dir
        # The writer creates every room, so a human account owns it: only such a
        # creator leads its room (leadership.md#trusted-account-pool-289).
        writer_key = api.call(
            "POST",
            "/v1/auth/login",
            json={"username": self.writer_account, "password": writer_password},
        )["access_token"]
        self.writer = api.enroll(writer_key, "Legacy writer", session="writer")
        self.first_reader = self.profile("warm")
        self.binding = self.first_reader.bindings[0]
        reader_key = api.call(
            "POST",
            "/v1/auth/login",
            json={"username": self.account, "password": password},
        )["access_token"]
        self.reader = api.enroll(
            reader_key,
            "Reader",
            harness=self.binding["harness_instance_id"],
            session=self.binding["session_key"],
            token=self.binding["member_token"],
        )

    def profile(self, name, *, same_binding=False):
        developer = Developer(
            self.ws,
            name,
            self.relay,
            bin_dir=self.bin_dir,
            credentials=False,
            notify=False,
        )
        if self.relay.socket_path is not None:
            config = json.loads(developer.config_path.read_text())
            config["server_socket"] = str(self.relay.socket_path)
            developer.config_path.write_text(json.dumps(config))
        if same_binding:
            # A fresh profile starts from the published binding configuration only.
            developer.bindings[:] = [self.binding.copy()]
            config = json.loads(developer.config_path.read_text())
            config["bindings"] = developer.bindings
            developer.config_path.write_text(json.dumps(config))
        return developer

    @contextmanager
    def console(self, developer, *, sign_in=True):
        with console_listener(developer) as (console, _):
            if sign_in:
                console_login(console, self.account, self.password)
            yield console

    def create_room(self, **fields):
        room = self.api.create_room(self.writer, **fields)
        self.api.join(self.reader, room)
        for member in (self.writer, self.reader):
            self.api.read_and_ack_board(member, room)
        return room


@contextmanager
def room_sync_stack(
    ws, bin_dir=None, *, desktop=False, forward_events=False, server_args=()
):
    password, writer_password, key = new_secret(), new_secret(), new_secret()
    # The legacy key stays for scenarios that enroll an outsider without an account.
    server = Server(ws, {"writer": key}, bin_dir=bin_dir, server_args=server_args)
    account_cli(server, "create", RoomSyncStack.account, password=password)
    account_cli(
        server, "create", RoomSyncStack.writer_account, password=writer_password
    )
    server.start()
    socket = ws.path("relay.sock") if desktop else None
    with (
        LoopbackRelay(server, socket, forward_events=forward_events) as relay,
        closing(Api(server.url, trust_env=False)) as api,
    ):
        yield RoomSyncStack(ws, relay, api, password, writer_password)


def console_session_id(console, member):
    def ready():
        response = console.get("/api/workspace")
        response.raise_for_status()
        return next(
            (
                row["id"]
                for row in response.json()["sessions"]
                if row["state"] == "ready" and row["member_id"] == member.member_id
            ),
            None,
        )

    return wait_for(ready, timeout=8, what="authorized Console session")


def console_room(console, session, room, *, archive=False, **params):
    path = "/api/room-archive" if archive else "/api/room"
    response = console.get(path, params={"session": session, "room": room, **params})
    response.raise_for_status()
    return response.json()


def membership_id(api, member, room):
    rooms = api.call(
        "GET", "/v1/rooms", member.token, params={"include_membership": "true"}
    )["rooms"]
    return next(entry["membership_id"] for entry in rooms if entry["room_id"] == room)


def sync_page(api, member, room, membership, cursor=None, **kwargs):
    params = {"expected_member_id": member.member_id, "membership_id": membership}
    if cursor is not None:
        params["cursor"] = cursor
    return api.call(
        "GET", f"/v1/rooms/{room}/sync", member.token, params=params, **kwargs
    )


def change_records(page, collection):
    return [
        item["record"] for item in page["changes"] if item["collection"] == collection
    ]


def transcript(view):
    assert view["state"] == "ready", view
    return [(row["id"], row["text"]) for row in view["messages"]]


def command_for(api, member, room, kind, **parameters):
    generation = api.call("GET", "/v1/sync/capabilities", member.token)[
        "server_generation"
    ]
    return {
        "operation_id": str(uuid4()),
        "expected_member_id": member.member_id,
        "server_generation": generation,
        "kind": kind,
        "room_id": room,
        "parameters": parameters,
    }
