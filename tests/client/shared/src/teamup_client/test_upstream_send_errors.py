"""#417: Native send transport failures distinguish not_sent from outcome_unknown."""

import asyncio

import httpx
import pytest
from teamup_client import _upstream
from teamup_client.communication import TextMessage
from teamup_client.ipc import ClientError
from teamup_client.providers.native import NativeSender

ROOM = "00000000-0000-4000-8000-000000000001"
DM = "00000000-0000-4000-8000-000000000002"
SEND_PATHS = (
    f"/rooms/{ROOM}/messages",
    f"/dms/{DM}/messages",
    "/room-commands",
)


def upstream(handler, *, ready=None):
    http = httpx.AsyncClient(
        base_url="https://teamup.example.test", transport=httpx.MockTransport(handler)
    )
    return http, _upstream.Upstream(
        [http], http, transport_ready=(None if ready is None else lambda: ready[0])
    )


@pytest.mark.parametrize("path", SEND_PATHS)
@pytest.mark.parametrize(
    "problem",
    [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout],
)
def test_connection_failure_before_dispatch_is_not_sent_without_retry(path, problem):
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise problem("could not connect")

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request("POST", path, "token", body={"client_message_id": "r1"})
        assert failed.value.code == "not_sent"
        assert calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("path", SEND_PATHS)
@pytest.mark.parametrize(
    "problem",
    [
        httpx.RemoteProtocolError,
        httpx.ReadError,
        httpx.WriteError,
        httpx.ReadTimeout,
    ],
)
def test_failure_after_dispatch_may_be_unknown_without_retry(path, problem):
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise problem("connection interrupted")

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request("POST", path, "token", body={"client_message_id": "r1"})
        assert failed.value.code == "outcome_unknown"
        assert calls == 1

    asyncio.run(scenario())


def test_stale_keepalive_reuse_is_unknown_not_resendable():
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.RemoteProtocolError("server disconnected")

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request(
                    "POST", f"/rooms/{ROOM}/messages", "token",
                    body={"client_message_id": "r1", "text": "x"},
                )
        assert failed.value.code == "outcome_unknown"
        assert calls == 1

    asyncio.run(scenario())


def test_forwarder_accepts_then_upstream_failure_is_unknown():
    # A local forwarder accepting the connection proves nothing upstream: the
    # later protocol/read failure is uncertain, not not_sent.
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.RemoteProtocolError("forwarder closed after accepting")

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request(
                    "POST", f"/rooms/{ROOM}/messages", "token",
                    body={"client_message_id": "r1", "text": "x"},
                )
        assert failed.value.code == "outcome_unknown"
        assert calls == 1

    asyncio.run(scenario())


def test_not_ready_transport_is_not_sent_for_send_and_unavailable_for_read():
    async def unused(request):
        raise AssertionError("no request is made while the transport is not ready")

    async def scenario():
        ready = [False]
        http, server = upstream(unused, ready=ready)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request("POST", "/room-commands", "token", body={"operation_id": "op"})
            assert failed.value.code == "not_sent"
            with pytest.raises(ClientError) as read_failed:
                await server.request("GET", "/rooms", "token")
            assert read_failed.value.code == "unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [502, 503, 504])
@pytest.mark.parametrize("body", [b"<html>bad gateway</html>", b'{"ok": false}'])
def test_proxy_responses_without_server_error_code_are_unknown(status, body):
    asyncio.run(_check_status(status, body, "outcome_unknown"))


@pytest.mark.parametrize("status", [301, 302, 400, 500, 502, 503, 504])
@pytest.mark.parametrize("code", ["internal_error", "conflict"])
def test_non_4xx_or_undefined_code_never_becomes_a_definite_send_rejection(
    status, code
):
    body = (
        b'{"error":{"code":"' + code.encode() + b'","message":"synthetic"}}'
    )
    if status == 400:
        # 4xx with an undefined code is unknown; 409/422 conflict/invalid_request
        # are covered as defined 4xx rejections below.
        body = b'{"error":{"code":"undefined_code","message":"synthetic"}}'
    asyncio.run(_check_status(status, body, "outcome_unknown"))


@pytest.mark.parametrize("path", SEND_PATHS)
@pytest.mark.parametrize(
    "content",
    [b"", b"<html>proxy unauthorized</html>", b'{"error":{"code":"made_up","message":"x"}}'],
)
def test_malformed_401_is_unknown_for_every_send_path(path, content):
    asyncio.run(_check_path_status(path, 401, content, "outcome_unknown"))


@pytest.mark.parametrize("path", SEND_PATHS)
def test_valid_unauthorized_401_envelope_is_not_registered_on_every_send_path(path):
    body = b'{"error":{"code":"unauthorized","message":"credential rejected"}}'
    asyncio.run(_check_path_status(path, 401, body, "not_registered"))


@pytest.mark.parametrize("path", SEND_PATHS)
def test_non_auth_defined_code_on_401_is_unknown_on_every_send_path(path):
    body = b'{"error":{"code":"conflict","message":"not an auth rejection"}}'
    asyncio.run(_check_path_status(path, 401, body, "outcome_unknown"))


@pytest.mark.parametrize("path", SEND_PATHS)
def test_html_403_is_unknown_for_every_send_path(path):
    asyncio.run(_check_path_status(path, 403, b"<html>proxy denied</html>", "outcome_unknown"))


async def _check_status(status, body, expected_code):
    await _check_path_status(f"/rooms/{ROOM}/messages", status, body, expected_code)


async def _check_path_status(path, status, body, expected_code):
    async def handler(request):
        content_type = (
            "application/json" if body.lstrip().startswith(b"{") else "text/html"
        )
        return httpx.Response(status, content=body, headers={"content-type": content_type})

    http, server = upstream(handler)
    async with http:
        with pytest.raises(ClientError) as failed:
            await server.request(
                "POST", path, "token",
                body={"client_message_id": "r1", "text": "x"},
            )
    assert failed.value.code == expected_code


@pytest.mark.parametrize(
    "status,code,content",
    [
        (409, "conflict", b'{"error":{"code":"conflict","message":"changed"}}'),
        (422, "invalid_request", b'{"error":{"code":"invalid_request","message":"bad"}}'),
        (401, "not_registered", b'{"error":{"code":"unauthorized","message":"bad"}}'),
    ],
)
def test_defined_server_error_code_is_preserved_for_send(status, code, content):
    async def handler(request):
        return httpx.Response(
            status, content=content, headers={"content-type": "application/json"}
        )

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request(
                    "POST", f"/rooms/{ROOM}/messages", "token",
                    body={"client_message_id": "r1", "text": "x"},
                )
        assert failed.value.code == code

    asyncio.run(scenario())

@pytest.mark.parametrize("content", [b"{", b"[]", b"{}", b"null"])
def test_malformed_or_empty_successful_send_response_is_unknown(content):
    async def handler(request):
        return httpx.Response(200, content=content, headers={"content-type": "application/json"})

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request(
                    "POST", f"/rooms/{ROOM}/messages", "token",
                    body={"client_message_id": "r1", "text": "x"},
                )
        assert failed.value.code == "outcome_unknown"

    asyncio.run(scenario())


def test_non_send_and_read_failures_keep_legacy_unavailable():
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("connection refused")

    async def scenario():
        http, server = upstream(handler)
        async with http:
            with pytest.raises(ClientError) as failed:
                await server.request("POST", f"/rooms/{ROOM}/tasks", "token", body={"title": "x"})
            assert failed.value.code == "unavailable"
            with pytest.raises(ClientError) as read_failed:
                await server.request("GET", "/rooms", "token")
            assert read_failed.value.code == "unavailable"
        assert calls == 3  # one non-send POST plus the existing GET retry

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode,problem,expected",
    [
        ("connect", httpx.ConnectError, "not_sent"),
        ("timeout", httpx.ReadTimeout, "outcome_unknown"),
    ],
)
def test_direct_native_sender_passes_classified_errors_without_retry(
    mode, problem, expected
):
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        raise problem(
            "reply lost after commit" if mode == "timeout" else "connection refused"
        )

    async def scenario():
        http, server = upstream(handler)
        async with http:
            sender = NativeSender(server.request, "token", None, None)
            with pytest.raises(ClientError) as failed:
                await sender.send_message(TextMessage(ROOM, "r1", "text"))
        assert failed.value.code == expected
        assert calls == 1

    asyncio.run(scenario())
