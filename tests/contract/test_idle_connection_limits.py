"""The Client stops reusing a connection before the Server closes it (#724).

Contract: docs/modules/client-server-v1.md, "Idle connections".
"""

import asyncio
import sys
import tempfile
import time
from base64 import urlsafe_b64encode
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from httpcore._async import http11
from teamup_client import _upstream
from teamup_client.ipc import ClientError
from teamup_server import main as server_main
from teamup_server.http_limits import IDLE_CONNECTION_SECONDS

from tests._env import PROCESS_START_TIMEOUT
from tests._private import private_data_dir

# The contract's numbers. Servers released before the rule close an idle connection
# after 5 s and Clients released before it reuse one for 5 s. Both stay in service.
OLDER_SERVER_IDLE_SECONDS = 5
OLDER_CLIENT_REUSE_SECONDS = 5
MARGIN_SECONDS = 3

UDS_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="The Client forwards over a Unix socket only off Windows"
)
TRANSPORTS = ["tcp", pytest.param("uds", marks=UDS_ONLY)]


def credential(label):
    return urlsafe_b64encode(sha256(label.encode()).digest()).decode().rstrip("=")


def client_config(port=1, server_socket=None):
    return SimpleNamespace(
        managed_ssh=None, server_socket=server_socket, tls=True,
        server_url=f"http://127.0.0.1:{port}",
    )


@pytest.fixture
def socket_path():
    # Unix socket paths are short, and pytest's own directories are too deep for them.
    with tempfile.TemporaryDirectory(prefix="tu-idle-") as folder:
        yield Path(folder) / "s"


def idle_expiry(client):
    return client._transport._pool._keepalive_expiry


def client_idle_expiries(transport, socket_path):
    """What each of the Client's real request pools was built with."""

    async def read():
        async with AsyncExitStack() as stack:
            server_socket = None
            if transport == "uds":
                server_socket = socket_path
                listener = await asyncio.start_unix_server(lambda *_: None, path=server_socket)
                stack.push_async_callback(listener.wait_closed)
                stack.callback(listener.close)
                server_socket.chmod(0o600)
            upstream = await stack.enter_async_context(
                _upstream.connect(client_config(server_socket=server_socket))
            )
            assert (upstream.server_socket is not None) == (transport == "uds")
            # The event stream keeps no idle connection, so it has nothing to reuse.
            assert upstream._streams._transport._pool._max_keepalive_connections == 0
            return [idle_expiry(client) for client in upstream._request_clients]

    return asyncio.run(read())


def server_idle_limit(tmp_path, monkeypatch):
    """The limit the real Server command passes to Uvicorn, and whether it passed one."""
    passed, built = [], []

    def config(*args, **kwargs):
        passed.append(kwargs)
        return uvicorn_config(*args, **kwargs)

    class NeverServes:
        def __init__(self, config, gateway, **_):
            built.append((config, gateway))

        def run(self):
            pass

    uvicorn_config = server_main.uvicorn.Config
    monkeypatch.setattr(server_main.uvicorn, "Config", config)
    monkeypatch.setattr(server_main, "_Server", NeverServes)
    database = private_data_dir(tmp_path) / "limits.sqlite3"
    monkeypatch.setattr(sys, "argv", ["teamup-server", "--db", str(database), "--port", "0"])
    server_main.main()
    [(config, gateway)] = built
    gateway._collaboration.close()
    [kwargs] = passed
    assert "timeout_keep_alive" in kwargs, "The Server left its idle limit to Uvicorn's default"
    assert config.timeout_keep_alive == kwargs["timeout_keep_alive"]
    return config.timeout_keep_alive


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_the_client_stops_reusing_a_connection_well_before_the_server_closes_it(
    transport, tmp_path, socket_path, monkeypatch
):
    server = server_idle_limit(tmp_path, monkeypatch)
    assert server == IDLE_CONNECTION_SECONDS
    assert server >= OLDER_SERVER_IDLE_SECONDS, "No Server closes sooner than the older ones"
    assert server - OLDER_CLIENT_REUSE_SECONDS >= MARGIN_SECONDS, "Older Clients lose their margin"
    expiries = client_idle_expiries(transport, socket_path)
    assert len(expiries) == _upstream.REQUEST_POOL_COUNT
    for expiry in expiries:
        assert expiry is not None, "The Client would reuse an idle connection forever"
        assert 0 < expiry <= min(server, OLDER_SERVER_IDLE_SECONDS) - MARGIN_SECONDS


# --- The failure itself ----------------------------------------------------------------

# The real Server application under Uvicorn, with the idle limit shortened so that the
# test waits for one real idle close without waiting 5 or 15 seconds for it.
SHORTENED_SERVER_IDLE_SECONDS = 0.5


@asynccontextmanager
async def serving(db_path):
    """Yield the port of a Server in this event loop, which picks its own port."""
    app = server_main.create_app(db_path, {"alice": credential("enroll-alice")})
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="error",
        timeout_keep_alive=SHORTENED_SERVER_IDLE_SECONDS, timeout_graceful_shutdown=5,
    ))
    running = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(PROCESS_START_TIMEOUT):
            while not server.started:
                assert not running.done(), "Server did not start"
                await asyncio.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await running


async def room_for(port, token):
    """A room the member can send to, set up directly on the Server."""
    auth = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/v1", trust_env=False) as client:
        enrolled = await client.post(
            "/members",
            headers={"Authorization": f"Bearer {credential('enroll-alice')}"},
            json={
                "harness_instance_id": "idle", "session_key": "sender", "name": "sender",
                "description": "Sends the messages in the idle connection scenario.",
                "member_token": token,
            },
        )
        assert enrolled.status_code == 200, enrolled.text
        created = await client.post("/rooms", headers=auth, json={"name": "Idle"})
        room = f"/rooms/{created.json()['room_id']}"
        assert (await client.get(f"{room}/board", headers=auth)).status_code == 200
        acknowledged = await client.post(f"{room}/board/ack", headers=auth, json={"version": 1})
        assert acknowledged.status_code == 200
    return room


async def saved_texts(port, room, token):
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/v1", trust_env=False) as client:
        history = await client.get(f"{room}/messages", headers={"Authorization": f"Bearer {token}"})
    return [message["text"] for message in history.json()["messages"]]


class Relay:
    """Carries the Client's connections to the Server, as a forwarder or a network does.

    It holds back the Server's close. That is the moment the failure needs: the Server has
    closed the connection and the Client has not seen it yet. A request the Client sends
    on that connection is lost, and the Client then sees the close.
    """

    def __init__(self, port):
        self._port = port
        self.opened = 0
        self.lost_requests = 0
        self.server_closed = asyncio.Event()

    async def serve(self, reader, writer):
        self.opened += 1
        closed = asyncio.Event()
        from_server, to_server = await asyncio.open_connection("127.0.0.1", self._port)

        async def answers():
            with suppress(ConnectionError):
                while data := await from_server.read(65536):
                    writer.write(data)
                    await writer.drain()
            closed.set()
            self.server_closed.set()

        answering = asyncio.create_task(answers())
        try:
            while data := await reader.read(65536):
                if closed.is_set():
                    self.lost_requests += 1
                    break
                to_server.write(data)
                await to_server.drain()
        except ConnectionError:
            pass
        finally:
            answering.cancel()
            to_server.close()
            writer.close()


async def send_after_the_server_closed(db_path, transport, socket_path, clock):
    """Send one message, let the Server close the idle connection, then send another.

    The wait for the Server's own idle close is real. The Client's clock is ``clock``, so
    the test decides how long the Client believes the connection was idle: just under
    5 s, the limit of the Servers that close soonest, as when the Client read the first
    response late. Returns what the second send reported, how many connections the Client
    opened, how many requests it wrote to a connection the Server had closed, and the
    texts the Server saved.
    """
    token = credential("sender")
    loop = asyncio.get_running_loop()
    async with AsyncExitStack() as stack:
        port = await stack.enter_async_context(serving(db_path))
        room = await room_for(port, token)
        relay = Relay(port)
        if transport == "uds":
            listener = await asyncio.start_unix_server(relay.serve, path=socket_path)
            socket_path.chmod(0o600)
            config = client_config(server_socket=socket_path)
        else:
            listener = await asyncio.start_server(relay.serve, "127.0.0.1", 0)
            config = client_config(listener.sockets[0].getsockname()[1])
        await stack.enter_async_context(listener)
        upstream = await stack.enter_async_context(_upstream.connect(config))

        async def send(key):
            body = {"client_message_id": key, "text": key}
            return await upstream.request("POST", f"{room}/messages", token, body=body)

        began = loop.time()
        assert (await send("first"))["message_id"]
        assert clock.readings, "HTTPX did not read the patched clock"
        async with asyncio.timeout(SHORTENED_SERVER_IDLE_SECONDS + 30):
            await relay.server_closed.wait()
        # The Server closed on its idle limit, not sooner and not for another reason. A
        # timer can fire one tick of the loop's clock early (about 16 ms on Windows), so
        # allow that tick and nothing more.
        tick = time.get_clock_info("monotonic").resolution
        assert loop.time() - began >= SHORTENED_SERVER_IDLE_SECONDS - tick
        assert (relay.opened, relay.lost_requests) == (1, 0)
        clock.now += OLDER_SERVER_IDLE_SECONDS - 0.1
        try:
            outcome = "sent" if (await send("second"))["message_id"] else "empty"
        except ClientError as error:
            outcome = error.code
        return outcome, relay.opened, relay.lost_requests, await saved_texts(port, room, token)


@pytest.mark.parametrize(
    ("transport", "client_limit", "expected"),
    [
        # Before the rule, the Client reused connections for as long as the Server kept
        # them. The pool settings are shared, so one transport shows it.
        pytest.param(
            "tcp", OLDER_CLIENT_REUSE_SECONDS, ("outcome_unknown", 1, 1, ["first"]),
            id="equal-limits-tcp",
        ),
        *(
            pytest.param(
                transport, None, ("sent", 2, 0, ["first", "second"]),
                id=f"contract-limits-{transport}", marks=marks,
            )
            for transport, marks in (("tcp", ()), ("uds", UDS_ONLY))
        ),
    ],
)
def test_a_send_never_goes_out_on_a_connection_the_server_closed(
    transport, client_limit, expected, tmp_path, socket_path, monkeypatch
):
    clock = SimpleNamespace(now=1000.0, readings=0)

    def read_clock():
        clock.readings += 1
        return clock.now

    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=read_clock))
    if client_limit is not None:
        monkeypatch.setattr(_upstream, "IDLE_REUSE_SECONDS", client_limit)
    database = private_data_dir(tmp_path) / "idle.sqlite3"
    result = asyncio.run(send_after_the_server_closed(database, transport, socket_path, clock))
    assert result == expected
