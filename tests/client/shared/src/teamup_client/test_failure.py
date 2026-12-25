"""Classes of failure for a direct origin (#572), against real listeners.

These tests pin the classification to the exceptions the installed httpx and
ssl modules really raise. If a library upgrade changes the exception chain so
that a certificate failure looks like any other connection failure, the
certificate cases here fail.
"""

import asyncio
import socket
import ssl
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _server_settings, _upstream
from teamup_client._failure import FAILURES, direct, transport_failure
from teamup_client.communication import ProviderError
from teamup_client.ipc import ClientError

from tests._tls import Authority, listener

ROOM = "00000000-0000-4000-8000-000000000001"


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _request(origin, ca_file, method="GET", path="/auth/capabilities", **options):
    """One request through the production client construction (`connect`)."""
    config = SimpleNamespace(
        server_url=origin, tls=ssl.create_default_context(cafile=str(ca_file)),
        managed_ssh=None, server_socket=None,
    )

    async def scenario():
        async with _upstream.connect(config) as upstream:
            return await upstream.request(method, path, "token", member_auth=False, **options)

    return asyncio.run(scenario())


def _probe(origin, ca_file):
    return asyncio.run(_server_settings._probe(origin, str(ca_file)))


def _failed(call):
    with pytest.raises((ClientError, ProviderError)) as failed:
        call()
    error = failed.value
    if isinstance(error, ProviderError):
        return error.code
    assert error.code == "unavailable"
    assert error.message == "TeamUp Server is unavailable"
    return error.failure


CERTIFICATES = {
    "untrusted authority": {"trusted": False},
    "expired": {"expired": True},
    "issued for another name": {"names": ("other.example",), "addresses": ()},
}


@pytest.mark.parametrize("via", [_request, _probe])
@pytest.mark.parametrize("case", CERTIFICATES)
def test_a_certificate_that_fails_verification_is_never_a_connection_failure(tmp_path, via, case):
    options = dict(CERTIFICATES[case])
    trusted = Authority(tmp_path, "trusted")
    signer = trusted if options.pop("trusted", True) else Authority(tmp_path, "unknown")
    with listener(tls=signer.server_context(**options)) as (port, seen):
        assert _failed(lambda: via(f"https://127.0.0.1:{port}", trusted.ca_file)) == "certificate_untrusted"
    # Nothing is sent to a host whose certificate was not verified.
    assert seen == []


@pytest.mark.parametrize("via", [_request, _probe])
def test_a_verified_teamup_answer_has_no_failure(tmp_path, via):
    authority = Authority(tmp_path)
    with listener(tls=authority.server_context()) as (port, seen):
        origin = f"https://127.0.0.1:{port}"
        if via is _probe:
            assert _probe(origin, authority.ca_file) is None
        else:
            with pytest.raises(ClientError) as refused:
                _request(origin, authority.ca_file)
            # A TeamUp refusal keeps its own code and carries no class.
            assert refused.value.code == "unauthorized"
            assert getattr(refused.value, "failure", None) is None
    assert seen


@pytest.mark.parametrize("via", [_request, _probe])
def test_no_listener_and_a_listener_without_tls_are_connection_failures(tmp_path, via):
    authority = Authority(tmp_path)
    assert _failed(lambda: via(f"https://127.0.0.1:{_free_port()}", authority.ca_file)) == "connection_failed"
    with listener() as (port, _seen):  # Plain HTTP where TLS is expected.
        assert _failed(lambda: via(f"https://127.0.0.1:{port}", authority.ca_file)) == "connection_failed"
    assert _failed(
        lambda: via("https://teamup-no-such-host.invalid", authority.ca_file)
    ) == "connection_failed"


@pytest.mark.parametrize("via", [_request, _probe])
@pytest.mark.parametrize(
    "answer",
    [
        lambda _handler: (502, b"<html>Bad gateway</html>"),
        lambda _handler: (200, b"<html>Sign in to the network</html>"),
        lambda _handler: (302, b""),
        lambda _handler: (403, {"message": "blocked by policy"}),
    ],
)
def test_a_verified_answer_that_is_not_teamup_is_server_unavailable(tmp_path, via, answer):
    authority = Authority(tmp_path)
    with listener(answer, tls=authority.server_context()) as (port, _seen):
        assert _failed(lambda: via(f"https://127.0.0.1:{port}", authority.ca_file)) == "server_unavailable"


@pytest.mark.parametrize(
    "answer,expected",
    [
        (lambda _handler: (200, {"access_token": "x"}), "server_unavailable"),
        (lambda _handler: (404, {"error": {"code": "not_found"}}), "server_unavailable"),
    ],
)
def test_a_sign_in_answer_that_is_not_teamups_is_server_unavailable(tmp_path, answer, expected):
    authority = Authority(tmp_path)
    config = SimpleNamespace(
        tls=ssl.create_default_context(cafile=str(authority.ca_file)), managed_ssh=None, server_socket=None,
    )

    async def scenario():
        async with _upstream.connect(config) as upstream:
            await upstream.login("alice", "a password")

    with listener(answer, tls=authority.server_context()) as (port, _seen):
        config.server_url = f"https://127.0.0.1:{port}"
        assert _failed(lambda: asyncio.run(scenario())) == expected


@pytest.mark.parametrize("status,code,expected", [
    (403, "forbidden", "forbidden"),
    (403, "sign_in_disabled", "sign_in_disabled"),
    (401, "account_locked", "account_locked"),
    # Sign-in names no session, so this must not reach the code that ends one.
    (401, "session_revoked", "unavailable"),
    (401, "session_expired", "unavailable"),
])
def test_a_teamup_refusal_of_a_sign_in_never_gets_a_class(tmp_path, status, code, expected):
    config = SimpleNamespace(tls=None, managed_ssh=None, server_socket=None)

    async def scenario():
        async with _upstream.connect(config) as upstream:
            await upstream.login_workspace("alice", "a password")

    with listener(lambda _handler: (status, {"error": {"code": code}})) as (port, seen):
        config.server_url = f"http://127.0.0.1:{port}"
        with pytest.raises(ClientError) as refused:
            asyncio.run(scenario())
    assert (refused.value.code, getattr(refused.value, "failure", None)) == (expected, None)
    assert len(seen) == 1


def test_a_send_keeps_its_own_outcome_when_the_certificate_fails(tmp_path):
    trusted, unknown = Authority(tmp_path, "trusted"), Authority(tmp_path, "unknown")
    with listener(tls=unknown.server_context()) as (port, seen), pytest.raises(ClientError) as failed:
        _request(
            f"https://127.0.0.1:{port}", trusted.ca_file, "POST", f"/rooms/{ROOM}/messages",
            body={"client_message_id": "r1"},
        )
    assert failed.value.code == "not_sent"
    assert seen == []


def test_the_class_is_found_through_cause_and_context():
    verification = ssl.SSLCertVerificationError(1, "certificate verify failed")
    try:
        try:
            raise verification
        except ssl.SSLError as inner:
            raise httpx.ConnectError("all connection attempts failed") from inner
    except httpx.ConnectError as caused:
        assert transport_failure(caused) == "certificate_untrusted"
    try:
        try:
            raise verification
        except ssl.SSLError:
            raise OSError("wrapped without a cause")
    except OSError as contextual:
        assert transport_failure(contextual) == "certificate_untrusted"
    assert transport_failure(ssl.SSLError(1, "wrong version number")) == "connection_failed"
    assert transport_failure(httpx.ConnectTimeout("timed out")) == "connection_failed"
    loop = OSError("a")
    loop.__cause__ = loop
    assert transport_failure(loop) == "connection_failed"
    assert FAILURES == {"connection_failed", "certificate_untrusted", "server_unavailable"}


def test_only_https_and_plain_loopback_http_destinations_are_direct():
    assert direct({"transport": "https", "origin": "https://team.example.com"})
    assert direct({"transport": "http", "origin": "http://127.0.0.1:8765"})
    assert not direct({"transport": "http", "origin": "http://127.0.0.1:8765", "private_socket": True})
    assert not direct({"transport": "ssh", "host": "team-server", "port": 8765})
    assert not direct(None)
