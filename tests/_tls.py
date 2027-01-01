"""Temporary certificate authorities and loopback TLS listeners for tests."""

import datetime
import ipaddress
import json
import random
import socket
import ssl
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def closed_port():
    """A loopback port where nothing listens, for a test that needs a refused connection.

    It is below the range that Linux, macOS and Windows assign ports from, so no
    listener that binds port 0 meanwhile can get it. Holding it bound without
    listening is no alternative: macOS then drops the connection attempt instead of
    refusing it, and the caller only times out.
    """
    for port in random.sample(range(20_000, 32_000), 50):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise AssertionError("No free loopback port")


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _pem(path, key=None, certificate=None):
    path.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM) if certificate is not None
        else key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        )
    )
    return path


class Authority:
    """A private CA that lives in ``directory`` for one test."""

    def __init__(self, directory, name="TeamUp test CA"):
        self._directory = directory
        self._key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.UTC)
        self._certificate = (
            x509.CertificateBuilder()
            .subject_name(_name(name)).issuer_name(_name(name))
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                    key_encipherment=False, data_encipherment=False, key_agreement=False,
                    encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()), critical=False)
            .sign(self._key, hashes.SHA256())
        )
        self.ca_file = _pem(directory / f"{name.replace(' ', '-')}.pem", certificate=self._certificate)

    def server_context(self, *, names=("localhost",), addresses=("127.0.0.1",), expired=False):
        """An ``ssl.SSLContext`` for a listener whose certificate this CA signed."""
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.UTC)
        start, end = (
            (now - datetime.timedelta(days=3), now - datetime.timedelta(days=1)) if expired
            else (now - datetime.timedelta(days=1), now + datetime.timedelta(days=2))
        )
        certificate = (
            x509.CertificateBuilder()
            .subject_name(_name(names[0] if names else "listener")).issuer_name(self._certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start).not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(name) for name in names]
                    + [x509.IPAddress(ipaddress.ip_address(address)) for address in addresses]
                ),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()), critical=False,
            )
            .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(self._key, hashes.SHA256())
        )
        serial = format(certificate.serial_number, "x")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            _pem(self._directory / f"{serial}.pem", certificate=certificate),
            _pem(self._directory / f"{serial}.key", key=key),
        )
        return context


def teamup_answer(handler):
    """Answer like a TeamUp Server that knows no account: build metadata, else 401."""
    if handler.command == "GET" and handler.path == "/v1/version":
        return 200, {"version": None}
    return 401, {"error": {"code": "unauthorized"}}


@contextmanager
def listener(answer=teamup_answer, *, tls=None, port=0):
    """A loopback listener. Yields ``(port, seen)``; ``seen`` records each request.

    ``answer(handler)`` returns ``(status, body)``; a ``dict`` body is sent as
    JSON and ``bytes`` as HTML.
    """
    seen: list = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _reply(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append({
                "method": self.command, "path": self.path,
                "authorization": self.headers.get("Authorization"), "body": body.decode("utf-8", "replace"),
            })
            status, payload = answer(self)
            content = json.dumps(payload).encode() if isinstance(payload, dict) else payload
            self.send_response(status)
            self.send_header(
                "Content-Type", "application/json" if isinstance(payload, dict) else "text/html",
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = _reply

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        # A Client start opens many connections at once; the default backlog of 5 loses the excess.
        request_queue_size = 128

        def finish_request(self, request, client_address):
            """Runs in the connection's own thread, so a silent peer blocks nobody else."""
            if tls is not None:
                try:
                    request.do_handshake()
                except OSError:  # The client refused the certificate, does not speak TLS or left.
                    return
            super().finish_request(request, client_address)

    server = Server(("127.0.0.1", port), Handler)
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        yield server.server_port, seen
    finally:
        server.shutdown()
        server.server_close()
