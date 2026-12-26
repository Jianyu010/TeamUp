"""The Client's own HTTP transport keeps HTTPX's trust and its errors (#845)."""

import asyncio
import json
import ssl
from types import SimpleNamespace

import pytest
from teamup_client import _upstream
from teamup_client._failure import CERTIFICATE_UNTRUSTED
from teamup_client.ipc import ClientError

from tests._tls import Authority, closed_port, listener

MESSAGES = "/rooms/00000000-0000-4000-8000-000000000001/messages"


def config(port, *, scheme="http", tls=True):
    return SimpleNamespace(
        managed_ssh=None, server_socket=None, tls=tls, server_url=f"{scheme}://127.0.0.1:{port}",
    )


def answer(handler):
    if handler.path == "/v1/events":
        return 200, b""
    return 200, {"ok": True}


async def outcomes(settings):
    """What a read and a send report, and why the read failed."""

    async def outcome(operation):
        try:
            return await operation
        except ClientError as error:
            return error.code, getattr(error, "failure", None)

    async with _upstream.connect(settings) as upstream:
        return (
            await outcome(upstream.request("GET", "/rooms", "token")),
            await outcome(upstream.request("POST", MESSAGES, "token", body={"text": "x"})),
        )


REFUSED = (("unavailable", CERTIFICATE_UNTRUSTED), ("not_sent", None))
ANSWERED = ({"ok": True}, {"ok": True})


def test_only_the_configured_trust_decides_which_server_is_accepted(tmp_path, monkeypatch):
    authority = Authority(tmp_path)
    trusted = ssl.create_default_context(cafile=authority.ca_file)
    untrusted = ssl.create_default_context(cafile=Authority(tmp_path, "Another CA").ca_file)
    with listener(answer, tls=authority.server_context()) as (port, seen):
        assert asyncio.run(outcomes(config(port, scheme="https", tls=trusted))) == ANSWERED
        seen.clear()
        assert asyncio.run(outcomes(config(port, scheme="https", tls=untrusted))) == REFUSED
        # HTTPX's default trust, which the environment must not widen.
        monkeypatch.setenv("SSL_CERT_FILE", str(authority.ca_file))
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
        assert asyncio.run(outcomes(config(port, scheme="https", tls=True))) == REFUSED
        assert seen == [], "A credential went to a Server that was not trusted"


def test_a_certificate_for_another_name_is_refused(tmp_path):
    authority = Authority(tmp_path)
    trusted = ssl.create_default_context(cafile=authority.ca_file)
    tls = authority.server_context(names=("elsewhere.test",), addresses=())
    with listener(answer, tls=tls) as (port, seen):
        assert asyncio.run(outcomes(config(port, scheme="https", tls=trusted))) == REFUSED
        assert seen == []


def test_a_proxy_named_by_the_environment_is_not_used(monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{closed_port()}")
    with listener(answer) as (port, seen):
        assert asyncio.run(outcomes(config(port))) == ANSWERED
        assert len(seen) == 2


@pytest.mark.parametrize("framing", ["length", "chunked"])
def test_an_answer_that_breaks_off_in_its_body_is_an_ordinary_failure(framing):
    """The headers arrive, the body does not. A read is repeated once and a send never."""

    async def scenario():
        requests = []

        async def serve(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            requests.append(head.split(b" ", 2)[1].decode())
            writer.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
                + (
                    b"content-length: 100\r\n\r\n" if framing == "length"
                    else b"transfer-encoding: chunked\r\n\r\n64\r\n"
                )
                + json.dumps({"ok": True}).encode()
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        async with server:
            settings = config(server.sockets[0].getsockname()[1])
            read, send = await outcomes(settings)
            assert read[0] == "unavailable"
            assert send[0] == "outcome_unknown"
            assert requests == ["/v1/rooms", "/v1/rooms", f"/v1{MESSAGES}"]
            async with _upstream.connect(settings) as upstream:
                with pytest.raises(ClientError) as failed:
                    async with upstream.events("token") as lines:
                        async for _ in lines:
                            pass
            assert failed.value.code == "unavailable"

    asyncio.run(scenario())
