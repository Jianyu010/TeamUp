"""Separate probes of the certificate files, the backend, the TLS listener and the route.

Contract: docs/modules/https-ingress-readiness.md ("Checks").
"""

import hashlib
import http.client
import json
import os
import socket
import ssl

from .config import Config

TIMEOUT = 5
_VERIFY_CODES = {
    10: "certificate_expired",
    9: "certificate_not_yet_valid",
    62: "certificate_name_mismatch",
    2: "certificate_untrusted",
    18: "certificate_untrusted",
    19: "certificate_untrusted",
    20: "certificate_untrusted",
    21: "certificate_untrusted",
}


def ok(**extra):
    return {"result": "ok", "code": None, **extra}


def failed(code, **extra):
    return {"result": "failed", "code": code, **extra}


SKIPPED = {"result": "skipped", "code": None}


def _verify_failure(exc: ssl.SSLCertVerificationError) -> dict:
    return failed(_VERIFY_CODES.get(exc.verify_code, "certificate_invalid"))


def client_context(config: Config) -> ssl.SSLContext:
    """Verify the way this host's Python does, with the strict checks of Python 3.13 on."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if config.ca is not None:
        context.load_verify_locations(cafile=str(config.ca))
    else:
        context.load_default_certs()
    context.verify_flags |= ssl.VERIFY_X509_STRICT | ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def configured_leaf(config: Config) -> bytes:
    """DER bytes of the first certificate in TEAMUP_TLS_CERT."""
    text = config.cert.read_text("ascii")
    start = text.index(ssl.PEM_HEADER)
    end = text.index(ssl.PEM_FOOTER, start) + len(ssl.PEM_FOOTER)
    der = ssl.PEM_cert_to_DER_cert(text[start:end])
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=der)
    return der


def _no_passphrase():
    raise ValueError("encrypted key")


def check_certificate(config: Config) -> dict:
    try:
        configured_leaf(config)
    except (OSError, ValueError, ssl.SSLError):
        return failed("certificate_unreadable", path=str(config.cert))
    try:
        key_mode = os.stat(config.key).st_mode
        config.key.read_bytes()
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(str(config.cert), str(config.key), password=_no_passphrase)
    except (OSError, ValueError, ssl.SSLError):
        return failed("key_unusable", path=str(config.key))
    if key_mode & 0o004:
        return failed("key_world_readable", path=str(config.key))
    try:
        client = client_context(config)
    except (OSError, ssl.SSLError):
        return failed("certificate_unreadable", path=str(config.ca))
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_side = server.wrap_bio(to_server, to_client, server_side=True)
    client_side = client.wrap_bio(to_client, to_server, server_hostname=config.host)
    try:
        for _ in range(20):
            done = 0
            for side in (client_side, server_side):
                try:
                    side.do_handshake()
                    done += 1
                except ssl.SSLWantReadError:
                    pass
            if done == 2:
                break
        else:
            return failed("certificate_invalid")
    except ssl.SSLCertVerificationError as exc:
        return _verify_failure(exc)
    except ssl.SSLError:
        return failed("certificate_invalid")
    not_after = ssl.cert_time_to_seconds(client_side.getpeercert()["notAfter"])
    return ok(not_after=not_after)


def _version_body(status: int, body: bytes):
    """(True, version) for a TeamUp /v1/version answer, else (False, None)."""
    if status != 200:
        return False, None
    try:
        data = json.loads(body)
    except ValueError:
        return False, None
    if not isinstance(data, dict) or "version" not in data:
        return False, None
    version = data["version"]
    if version is not None and not isinstance(version, str):
        return False, None
    return True, version


def check_backend(config: Config) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", config.upstream_port, timeout=TIMEOUT)
    try:
        connection.request("GET", "/v1/version", headers={"Connection": "close"})
        response = connection.getresponse()
        status, body = response.status, response.read(4096)
    except (OSError, http.client.HTTPException):
        return failed("backend_unreachable")
    finally:
        connection.close()
    teamup, version = _version_body(status, body)
    if not teamup:
        return failed("backend_not_teamup")
    return ok(version=version)


def _connect(config: Config) -> socket.socket:
    return socket.create_connection((config.bind, config.port), timeout=TIMEOUT)


def check_listener(config: Config):
    """Returns (stage, verified TLS socket or None, served leaf SHA-256 or None)."""
    try:
        expected = configured_leaf(config)
    except (OSError, ValueError, ssl.SSLError):
        expected = None
    try:
        raw = _connect(config)
    except OSError:
        return failed("listener_unreachable"), None, None
    unverified = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    try:
        with unverified.wrap_socket(raw, server_hostname=config.host) as probe:
            served = probe.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError):
        raw.close()
        return failed("port_conflict"), None, None
    if not served:
        return failed("port_conflict"), None, None
    served_sha256 = hashlib.sha256(served).hexdigest()
    if expected is None or served != expected:
        return failed("listener_certificate_differs"), None, served_sha256
    try:
        context = client_context(config)
        raw = _connect(config)
    except (OSError, ssl.SSLError):
        return failed("listener_unreachable"), None, served_sha256
    try:
        verified = context.wrap_socket(raw, server_hostname=config.host)
    except ssl.SSLCertVerificationError as exc:
        raw.close()
        return _verify_failure(exc), None, served_sha256
    except (OSError, ssl.SSLError):
        raw.close()
        return failed("certificate_invalid"), None, served_sha256
    return ok(), verified, served_sha256


def check_route(config: Config, tls: socket.socket, backend: dict) -> dict:
    host = config.host if config.port == 443 else f"{config.host}:{config.port}"
    request = f"GET /v1/version HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
    try:
        tls.sendall(request.encode("ascii"))
        response = http.client.HTTPResponse(tls, method="GET")
        response.begin()
        status, body = response.status, response.read(4096)
    except (OSError, http.client.HTTPException):
        return failed("upstream_unreachable")
    if status in (502, 503, 504):
        return failed("upstream_unreachable")
    teamup, version = _version_body(status, body)
    if not teamup or version != backend.get("version"):
        return failed("wrong_upstream")
    return ok(strength="shape" if version is None else "version")
