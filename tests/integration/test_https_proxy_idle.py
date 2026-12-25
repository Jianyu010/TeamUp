"""Caddy stops reusing a connection to the Server before the Server closes it (#753).

Contract: docs/modules/client-server-v1.md, "Idle connections", the reverse proxy rule.

The first two tests read ``deploy/Caddyfile`` as text and run everywhere. The others
need a Caddy binary: opt in with ``TEAMUP_CADDY_BIN`` or a ``caddy`` on PATH, like
test_https_proxy.py.
"""

import asyncio
import json
import re
import ssl
import sys
import tempfile
from base64 import urlsafe_b64encode
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
import uvicorn
from _ingress_fixtures import authority, leaf, write_pair
from cryptography.hazmat.primitives import serialization
from teamup_server import main as server_main
from teamup_server.http_limits import IDLE_CONNECTION_SECONDS
from test_https_proxy import CADDY, adapt_caddyfile, caddy_process
from test_loop import ROOT, available_port

from tests._env import PROCESS_START_TIMEOUT
from tests._private import private_data_dir

CADDYFILE = ROOT / "deploy" / "Caddyfile"

# The contract's numbers. Servers released before the rule close an idle connection
# after 5 s and stay in service, so the proxy keeps 3 s below that.
OLDER_SERVER_IDLE_SECONDS = 5
MARGIN_SECONDS = 3
LOWEST_SERVER_IDLE_SECONDS = min(IDLE_CONNECTION_SECONDS, OLDER_SERVER_IDLE_SECONDS)


def needs_caddy(test):
    for mark in (
        pytest.mark.skipif(
            CADDY is None, reason="set TEAMUP_CADDY_BIN or put caddy on PATH to opt in"
        ),
        pytest.mark.skipif(
            sys.platform == "win32", reason="the contract supports Linux and macOS hosts only"
        ),
    ):
        test = mark(test)
    return test


DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}


def upstream_keepalive_seconds(source):
    """How long the Caddyfile's one ``reverse_proxy`` reuses an idle upstream connection.

    None when the Caddyfile leaves it to Caddy's default. A value this cannot read as a
    plain duration is an error, so that nobody has to guess what Caddy makes of it.
    """
    lines = [line.split("#")[0].split() for line in source.splitlines()]
    lines = [words for words in lines if words]
    starts = [index for index, words in enumerate(lines) if words[0] == "reverse_proxy"]
    assert len(starts) == 1, "expected exactly one reverse_proxy in deploy/Caddyfile"
    (start,) = starts
    if lines[start][-1] != "{":
        return None
    found = []
    blocks = [lines[start]]
    for words in lines[start + 1 :]:
        if words == ["}"]:
            blocks.pop()
            if not blocks:
                break
        elif words[-1] == "{":
            blocks.append(words)
        elif words[0] == "keepalive" and blocks[1:] == [["transport", "http", "{"]]:
            found.append(words[1:])
    assert not blocks, "the reverse_proxy block does not end"
    if not found:
        return None
    assert len(found) == 1, found
    ((value,),) = found
    assert re.fullmatch(f"(?:{DURATION_PART.pattern})+", value), f"keepalive {value}"
    return sum(float(number) * UNIT_SECONDS[unit] for number, unit in DURATION_PART.findall(value))


def proxied(*block):
    """A Caddyfile whose reverse_proxy line ends with ``block[0]``, followed by the rest."""
    lines = [f"reverse_proxy 127.0.0.1:8765 {block[0]}", *block[1:]]
    return "\n".join(["site {", "\thandle {", *(f"\t\t{line}" for line in lines), "\t}", "}", ""])


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # The Caddyfile before this rule: the directive alone, or a block without the limit.
        (proxied(""), None),
        (proxied("{", "\theader_up X-Probe 1", "}"), None),
        (proxied("{", "\ttransport http {", "\t\tdial_timeout 2s", "\t}", "}"), None),
        (proxied("{", "\ttransport http {", "\t\t# keepalive 2s", "\t}", "}"), None),
        (proxied("{", "\ttransport http {", "\t\tkeepalive 2s", "\t}", "}"), 2),
        (proxied("{", "\ttransport http {", "\t\tkeepalive 1500ms # note", "\t}", "}"), 1.5),
        (proxied("{", "\ttransport http {", "\t\tkeepalive 1m30s", "\t}", "}"), 90),
    ],
)
def test_the_limit_is_read_from_the_upstream_transport_only(source, expected):
    assert upstream_keepalive_seconds(source) == expected


def test_the_caddyfile_stops_reusing_a_server_connection_well_before_the_server_closes_it():
    keepalive = upstream_keepalive_seconds(CADDYFILE.read_text(encoding="utf-8"))
    assert keepalive is not None, (
        "deploy/Caddyfile leaves the upstream idle limit to Caddy's default of 2 minutes"
    )
    assert LOWEST_SERVER_IDLE_SECONDS == OLDER_SERVER_IDLE_SECONDS, "No Server closes sooner"
    assert 0 < keepalive <= LOWEST_SERVER_IDLE_SECONDS - MARGIN_SECONDS


# --- Real Caddy --------------------------------------------------------------------------


@needs_caddy
def test_caddy_reads_the_same_limit_from_the_caddyfile(tmp_path):
    adapted = adapt_caddyfile(
        {
            "TEAMUP_HTTPS_HOST": "localhost",
            "TEAMUP_TLS_CERT": str(tmp_path / "localhost.pem"),
            "TEAMUP_TLS_KEY": str(tmp_path / "localhost.key"),
            "TEAMUP_UPSTREAM_PORT": "8765",
        }
    )
    assert adapted.returncode == 0, adapted.stderr

    def handlers(value):
        if isinstance(value, dict):
            if value.get("handler") == "reverse_proxy":
                yield value
            for item in value.values():
                yield from handlers(item)
        elif isinstance(value, list):
            for item in value:
                yield from handlers(item)

    (proxy,) = handlers(json.loads(adapted.stdout))
    keepalive = upstream_keepalive_seconds(CADDYFILE.read_text(encoding="utf-8"))
    # Caddy writes durations in nanoseconds. Nothing else about the upstream changes.
    assert proxy == {
        "handler": "reverse_proxy",
        "transport": {"protocol": "http", "keep_alive": {"idle_timeout": keepalive * 10**9}},
        "upstreams": [{"dial": "127.0.0.1:8765"}],
    }


def credential(label):
    return urlsafe_b64encode(sha256(label.encode()).digest()).decode().rstrip("=")


@asynccontextmanager
async def serving(db_path):
    """Yield the port of the real Server application under Uvicorn in this event loop.

    It closes an idle connection as soon as any Server in service does.
    """
    app = server_main.create_app(db_path, {"alice": credential("enroll-alice")})
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="error",
        timeout_keep_alive=LOWEST_SERVER_IDLE_SECONDS, timeout_graceful_shutdown=5,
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
                "description": "Sends the messages in the idle proxy connection scenario.",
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
    """Carries Caddy's connections to the Server and holds back the Server's close.

    That is the moment the failure needs: the Server has closed the connection and Caddy
    has not seen it yet. A request Caddy forwards on that connection is lost, and Caddy
    then sees the close. The relay also records which side ended each connection.
    """

    def __init__(self, port):
        self._port = port
        self.opened = 0
        self.lost_requests = 0
        self.ended_by = []
        self.ended = asyncio.Event()

    async def serve(self, reader, writer):
        self.opened += 1
        enders = []

        def end(side):
            if not enders:
                enders.append(side)
                self.ended_by.append(side)
                self.ended.set()

        from_server, to_server = await asyncio.open_connection("127.0.0.1", self._port)

        async def answers():
            with suppress(ConnectionError):
                while data := await from_server.read(65536):
                    writer.write(data)
                    await writer.drain()
            end("server")

        answering = asyncio.create_task(answers())
        try:
            while data := await reader.read(65536):
                if enders:
                    self.lost_requests += 1
                    break
                to_server.write(data)
                await to_server.drain()
            else:
                end("caddy")
        except ConnectionError:
            pass
        finally:
            answering.cancel()
            to_server.close()
            writer.close()


async def caddy_is_listening(port, child):
    async with asyncio.timeout(PROCESS_START_TIMEOUT):
        while True:
            assert child.poll() is None, f"Caddy exited with status {child.returncode}"
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.05)
                continue
            writer.close()
            return


async def send_twice_through_caddy(root):
    """Send one message through Caddy, let the idle connection end, then send another.

    Returns which side ended Caddy's first connection to the Server, the status of each
    send, how many connections Caddy opened, how many requests it forwarded on a
    connection the Server had closed, and the texts the Server saved.
    """
    token = credential("sender")
    pki = root / "pki"
    pki.mkdir()
    ca = authority()
    ca_path = pki / "teamup-ca.pem"
    ca_path.write_bytes(ca[1].public_bytes(serialization.Encoding.PEM))
    certificate, key = write_pair(pki, "localhost", leaf(ca, names=("localhost",)))
    async with AsyncExitStack() as stack:
        port = await stack.enter_async_context(serving(private_data_dir(root) / "server.db"))
        room = await room_for(port, token)
        relay = Relay(port)
        listener = await asyncio.start_server(relay.serve, "127.0.0.1", 0)
        await stack.enter_async_context(listener)
        https_port = available_port()
        proxy = stack.enter_context(
            caddy_process(
                CADDYFILE,
                {
                    "TEAMUP_HTTPS_HOST": "localhost",
                    "TEAMUP_HTTPS_PORT": str(https_port),
                    "TEAMUP_HTTPS_BIND": "127.0.0.1",
                    "TEAMUP_TLS_CERT": str(certificate),
                    "TEAMUP_TLS_KEY": str(key),
                    "TEAMUP_UPSTREAM_PORT": str(listener.sockets[0].getsockname()[1]),
                    "XDG_DATA_HOME": str(root / "caddy-home"),
                    "XDG_CONFIG_HOME": str(root / "caddy-home"),
                },
                root / "caddy.log",
            )
        )
        await caddy_is_listening(https_port, proxy)
        api = await stack.enter_async_context(
            httpx.AsyncClient(
                base_url=f"https://localhost:{https_port}/v1",
                verify=ssl.create_default_context(cafile=str(ca_path)),
                headers={"Authorization": f"Bearer {token}"},
                trust_env=False,
            )
        )

        async def send(key):
            body = {"client_message_id": key, "text": key}
            return (await api.post(f"{room}/messages", json=body)).status_code

        first = await send("first")
        assert (relay.opened, relay.lost_requests, relay.ended_by) == (1, 0, [])
        # Either Caddy lets the idle connection go, or the Server closes it on its limit.
        async with asyncio.timeout(LOWEST_SERVER_IDLE_SECONDS + 30):
            await relay.ended.wait()
        (ended_by,) = relay.ended_by
        second = await send("second")
        saved = await saved_texts(port, room, token)
        return ended_by, first, second, relay.opened, relay.lost_requests, saved


@needs_caddy
def test_caddy_never_forwards_a_send_on_a_connection_the_server_closed():
    with tempfile.TemporaryDirectory(prefix="tu-idle-", dir="/tmp") as directory:

        async def run():
            async with asyncio.timeout(120):
                return await send_twice_through_caddy(Path(directory))

        result = asyncio.run(run())
    # With Caddy's default the Server closes first, and the second send is forwarded on
    # the closed connection: ("server", 200, 502, 1, 1, ["first"]).
    assert result == ("caddy", 200, 200, 2, 0, ["first", "second"])
