"""Loopback stand-ins for the HTTPS ingress tests: a private CA, a backend and a TLS proxy.

The proxy here is a Python TLS listener that forwards to a loopback port, so the
readiness checks can be exercised on every platform without a Caddy binary. The
tests that need the real ``deploy/Caddyfile`` live next to it and opt in on a
Caddy binary, like ``test_https_proxy.py``.
"""

import datetime
import http.client
import json
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HOST = "teamup.test"


def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _usage(**enabled):
    names = (
        "digital_signature", "content_commitment", "key_encipherment",
        "data_encipherment", "key_agreement", "key_cert_sign", "crl_sign",
        "encipher_only", "decipher_only",
    )
    return x509.KeyUsage(**{name: enabled.get(name, False) for name in names})


def authority(common_name="TeamUp ingress test CA", issuer=None, path_length=0):
    """A root CA, or with ``issuer`` (a key and certificate pair) an intermediate CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    signer, issuer_name = (key, _name(common_name)) if issuer is None else (
        issuer[0], issuer[1].subject,
    )
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=path_length), critical=True)
        .add_extension(_usage(key_cert_sign=True, crl_sign=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if issuer is not None:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),
            critical=False,
        )
    return key, builder.sign(signer, hashes.SHA256())


def leaf(ca, names=(HOST,), starts=-1, ends=30, authority_key_identifier=True):
    """A server certificate that passes strict X.509 checking. Days are relative to now."""
    ca_key, ca_certificate = ca
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    builder = x509.CertificateBuilder()
    if authority_key_identifier:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
    certificate = (
        builder
        .subject_name(_name(names[0]))
        .issuer_name(ca_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now + datetime.timedelta(days=starts))
        .not_valid_after(now + datetime.timedelta(days=ends))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_usage(digital_signature=True), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name) for name in names]), critical=False
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return key, certificate


def write_pair(directory, stem, pair, passphrase=None):
    key, certificate = pair
    certificate_path = directory / f"{stem}.pem"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = directory / f"{stem}.key"
    encryption = (
        serialization.BestAvailableEncryption(passphrase)
        if passphrase
        else serialization.NoEncryption()
    )
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption
        )
    )
    key_path.chmod(0o600)
    return certificate_path, key_path


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.daemon = True
    thread.start()
    return thread


@contextmanager
def _running(server):
    thread = _serve(server)
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def backend(body=None, status=200, port=0):
    """A loopback HTTP server that answers every GET with ``body``."""
    payload = json.dumps({"version": "9.9.9"}).encode() if body is None else body

    class Handler(_Quiet):
        def do_GET(self):
            self._send(status, payload)

    return _running(ThreadingHTTPServer(("127.0.0.1", port), Handler))


def tls_proxy(certificate_path, key_path, upstream_port, port=0):
    """A TLS listener on loopback that forwards GET requests to ``upstream_port``."""

    class Handler(_Quiet):
        def do_GET(self):
            connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=5)
            try:
                connection.request("GET", self.path)
                response = connection.getresponse()
                status, body = response.status, response.read()
            except OSError:
                status, body = 502, b""
            finally:
                connection.close()
            self._send(status, body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(certificate_path), str(key_path))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return _running(server)
