"""The operator readiness command of docs/modules/https-ingress-readiness.md.

Every check runs against real loopback listeners. Two things are stand-ins and
are named where they are used: the TLS proxy is a Python listener (the real
Caddyfile is covered in test_https_ingress_caddy.py), and a sign-in from another
device is a log line written by the test with a documentation address, because
every real connection on one machine has a local peer address.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from _ingress_fixtures import HOST, authority, backend, leaf, tls_proxy, write_pair

from scripts.ops.https_ingress import __main__ as command
from scripts.ops.https_ingress import config as configuration
from scripts.ops.https_ingress import probes, state
from tests._env import PROCESS_START_TIMEOUT, minimal_env

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the contract supports Linux and macOS hosts only"
)

ROOT = Path(__file__).resolve().parents[2]
OUTSIDE = "198.51.100.7"


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    directory = tmp_path_factory.mktemp("pki")
    ca = authority()
    ca_path = directory / "ca.pem"
    from cryptography.hazmat.primitives import serialization

    ca_path.write_bytes(ca[1].public_bytes(serialization.Encoding.PEM))
    certificate, key = write_pair(directory, "good", leaf(ca))
    return {"dir": directory, "ca": ca, "ca_path": ca_path, "cert": certificate, "key": key}


class Deployment:
    def __init__(self, root, pki):
        self.root = root
        self.state_dir = root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.env_file = root / "https.env"
        self.values = {
            "TEAMUP_HTTPS_HOST": HOST,
            "TEAMUP_HTTPS_PORT": "1",
            "TEAMUP_HTTPS_BIND": "127.0.0.1",
            "TEAMUP_TLS_CERT": str(pki["cert"]),
            "TEAMUP_TLS_KEY": str(pki["key"]),
            "TEAMUP_UPSTREAM_PORT": "1",
            "TEAMUP_HTTPS_TRUST": "private-ca",
            "TEAMUP_TLS_CA": str(pki["ca_path"]),
            "TEAMUP_HTTPS_STATE_DIR": str(self.state_dir),
        }

    def write(self, **changes):
        for name, value in changes.items():
            if value is None:
                self.values.pop(name, None)
            else:
                self.values[name] = str(value)
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in self.values.items()))
        return self

    def run(self, capsys, *arguments, verb="check"):
        capsys.readouterr()
        code = command.main([verb, "--env-file", str(self.env_file), *arguments])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def report(self, capsys, *arguments, verb="check"):
        code, out, _ = self.run(capsys, "--json", *arguments, verb=verb)
        return code, json.loads(out)

    @property
    def advertised_host(self):
        port = self.values.get("TEAMUP_HTTPS_PUBLIC_PORT", self.values["TEAMUP_HTTPS_PORT"])
        return f"{HOST}:{port}"

    def sign_in(self, peer, when=None, status=200, host=None, uri="/v1/auth/login"):
        """Append one line in the shape Caddy writes for the sign-in route."""
        host = self.advertised_host if host is None else host
        entry = {
            "level": "info",
            "ts": time.time() if when is None else when,
            "logger": "http.log.access",
            "msg": "handled request",
            "request": {"remote_ip": peer, "method": "POST", "host": host, "uri": uri},
            "status": status,
        }
        with (self.state_dir / state.LOG_NAME).open("a") as log:
            log.write(json.dumps(entry) + "\n")


@pytest.fixture
def deployment(tmp_path, pki):
    return Deployment(tmp_path, pki)


@contextmanager
def healthy(deployment, certificate=None, key=None, version_body=None):
    with (
        backend(version_body) as upstream,
        tls_proxy(
            certificate or deployment.values["TEAMUP_TLS_CERT"],
            key or deployment.values["TEAMUP_TLS_KEY"],
            upstream,
        ) as port,
    ):
        deployment.write(TEAMUP_HTTPS_PORT=port, TEAMUP_UPSTREAM_PORT=upstream)
        yield port, upstream


@contextmanager
def private_interface(monkeypatch, deployment, address="192.0.2.10"):
    """Configure a non-loopback bind address while the listener really is on loopback.

    One machine has no second interface to bind, so only the dial is redirected.
    Everything the command decides from the configured address stays real.
    """
    real = probes._connect

    def dial(config):
        return socket.create_connection(("127.0.0.1", config.port), timeout=probes.TIMEOUT)

    monkeypatch.setattr(probes, "_connect", dial)
    deployment.write(TEAMUP_HTTPS_BIND=address)
    try:
        yield
    finally:
        monkeypatch.setattr(probes, "_connect", real)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def stage_codes(report):
    return {name: stage.get("code") for name, stage in report["stages"].items()}


# --- Acceptance 1 and 2: one configuration, the address to share, trust, no secrets ---


def test_healthy_deployment_prints_the_address_trust_and_each_stage(deployment, capsys, pki):
    with healthy(deployment) as (port, upstream):
        code, out, err = deployment.run(capsys)

    assert code == 0, out + err
    assert f"Address to share:   https://{HOST}:{port}" in out
    assert f"Caddy listens on:   127.0.0.1 port {port}" in out
    assert "Loopback only: no other device can connect." in out
    assert "Trust (declared):   private CA" in out
    import hashlib

    assert hashlib.sha256(pki["ca_path"].read_bytes()).hexdigest() in out
    for stage in ("config", "certificate", "backend", "listener", "route"):
        assert any(line.split()[:2] == [stage, "ok"] for line in out.splitlines()), out
    assert f"TeamUp Server 9.9.9 on 127.0.0.1:{upstream}" in out
    assert "Outside sign-in:    PENDING." in out
    assert "Result: local checks pass. Outside access is not verified yet." in out


def test_default_port_is_443_and_the_origin_matches_the_client_form(deployment):
    config = configuration.load(
        deployment.write(TEAMUP_HTTPS_PORT=None).env_file, {}
    )
    assert (config.port, config.public_port, config.origin) == (443, 443, f"https://{HOST}")

    forwarded = configuration.load(
        deployment.write(TEAMUP_HTTPS_PORT=8443, TEAMUP_HTTPS_PUBLIC_PORT=443).env_file, {}
    )
    assert (forwarded.port, forwarded.origin) == (8443, f"https://{HOST}")

    other = configuration.load(deployment.write(TEAMUP_HTTPS_PUBLIC_PORT=9443).env_file, {})
    assert other.origin == f"https://{HOST}:9443"

    sys.path.insert(0, str(ROOT / "client/shared/src"))
    from teamup_client._config import server_origin

    for origin in (config.origin, other.origin):
        assert server_origin(origin) == origin


def test_public_ca_is_reported_and_verified_against_the_system_store(deployment, capsys):
    with healthy(deployment):
        deployment.write(TEAMUP_HTTPS_TRUST="public-ca", TEAMUP_TLS_CA=None)
        code, report = deployment.report(capsys)

    assert code == 1
    assert report["trust"] == {"mode": "public-ca"}
    assert stage_codes(report)["certificate"] == "certificate_untrusted"
    assert stage_codes(report)["listener"] == "certificate_untrusted"


def test_output_and_state_hold_no_key_material_paths_or_peer_addresses(
    deployment, capsys, pki, monkeypatch
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        deployment.sign_in("127.0.0.1")
        _, text, text_err = deployment.run(capsys)
        _, as_json, json_err = deployment.run(capsys, "--json")
        _, status, status_err = deployment.run(capsys, verb="status")
    stored = (deployment.state_dir / state.STATE_NAME).read_text()

    assert "VERIFIED" in text
    key_lines = [
        line for line in pki["key"].read_text().splitlines() if line and "-----" not in line
    ]
    report_in_state = json.dumps(json.loads(stored)["report"])
    for output in (text, text_err, as_json, json_err, status, status_err, report_in_state):
        assert OUTSIDE not in output
    for output in (text, text_err, as_json, json_err, status, status_err, stored):
        assert str(pki["key"]) not in output
        assert str(deployment.env_file) not in output
        assert "PRIVATE KEY" not in output
        assert not any(line in output for line in key_lines)
    assert oct((deployment.state_dir / state.STATE_NAME).stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"TEAMUP_HTTPS_HOST": None}, "TEAMUP_HTTPS_HOST is required."),
        ({"TEAMUP_HTTPS_HOST": "10.0.0.5"}, "must be a DNS name"),
        ({"TEAMUP_HTTPS_PORT": "0"}, "TEAMUP_HTTPS_PORT must be a port number"),
        ({"TEAMUP_HTTPS_PORT": ""}, "TEAMUP_HTTPS_PORT is set but empty"),
        ({"TEAMUP_HTTPS_BIND": ""}, "TEAMUP_HTTPS_BIND is set but empty"),
        ({"TEAMUP_HTTPS_BIND": "0.0.0.0"}, "not all interfaces"),
        ({"TEAMUP_HTTPS_BIND": "::"}, "not all interfaces"),
        ({"TEAMUP_HTTPS_BIND": "teamup.test"}, "exactly one IP address"),
        ({"TEAMUP_HTTPS_BIND": "10.0.0.5,10.0.0.6"}, "exactly one IP address"),
        ({"TEAMUP_TLS_KEY": "relative.key"}, "TEAMUP_TLS_KEY must be an absolute path"),
        ({"TEAMUP_TLS_CERT": "/tmp/with space.pem"}, "TEAMUP_TLS_CERT contains a character"),
        ({"TEAMUP_TLS_CERT": '"/tmp/quoted.pem"'}, "TEAMUP_TLS_CERT contains a character"),
        ({"TEAMUP_TLS_CERT": "/tmp/{$HOME}.pem"}, "TEAMUP_TLS_CERT contains a character"),
        ({"TEAMUP_UPSTREAM_PORT": None}, "TEAMUP_UPSTREAM_PORT is required."),
        ({"TEAMUP_HTTPS_TRUST": None}, "must be private-ca or public-ca"),
        ({"TEAMUP_HTTPS_TRUST": "self-signed"}, "must be private-ca or public-ca"),
        ({"TEAMUP_TLS_CA": None}, "TEAMUP_TLS_CA is required."),
        ({"TEAMUP_HTTPS_LOCAL_PEERS": "ten-dot"}, "comma-separated networks"),
        ({"TEAMUP_HTTPS_SECRET": "hunter2value"}, "which this command does not know"),
    ],
)
def test_invalid_configuration_is_refused_without_echoing_values(
    deployment, capsys, change, expected
):
    code, out, err = deployment.write(**change).run(capsys)

    assert code == 2
    assert out == ""
    assert "config FAILED  config_invalid" in err
    assert expected in err
    for value in change.values():
        if value:
            assert value not in err

    code, report = deployment.report(capsys)
    assert code == 2
    assert set(report) == {"schema_version", "stages", "ready"}
    assert report["stages"]["config"]["code"] == "config_invalid"
    assert report["ready"] == {"local": False, "external": False}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("TEAMUP_HTTPS_HOST=a.test\r\n", "Windows line endings"),
        ("\ufeffTEAMUP_HTTPS_HOST=a.test\n", "byte-order mark"),
        ("export TEAMUP_HTTPS_HOST=a.test\n", "Line 1 is not NAME=value."),
        ("TEAMUP_HTTPS_HOST = a.test\n", "Line 1 is not NAME=value."),
        ("# note\n\nTEAMUP_HTTPS_HOST=a.test\nTEAMUP_HTTPS_HOST=b.test\n", "Line 4 sets"),
    ],
)
def test_env_file_lines_outside_the_strict_format_are_refused(deployment, capsys, text, expected):
    deployment.env_file.write_text(text, encoding="utf-8")

    code, _, err = deployment.run(capsys)

    assert code == 2
    assert expected in err
    assert "a.test" not in err


def test_a_different_value_in_the_process_environment_is_refused(
    deployment, capsys, monkeypatch
):
    deployment.write()
    monkeypatch.setenv("TEAMUP_HTTPS_PORT", "9999")

    code, _, err = deployment.run(capsys)

    assert code == 2
    assert "TEAMUP_HTTPS_PORT is also set in this command's environment" in err


def test_without_an_env_file_the_environment_is_the_configuration(deployment, monkeypatch):
    for name, value in deployment.values.items():
        monkeypatch.setenv(name, value)
    assert configuration.load(None, os.environ).host == HOST


@pytest.mark.parametrize("kind", ["missing", "symlink", "group_writable", "file"])
def test_an_unsafe_state_directory_is_refused(deployment, capsys, tmp_path, kind):
    target = tmp_path / kind
    if kind == "symlink":
        target.symlink_to(deployment.state_dir, target_is_directory=True)
    elif kind == "group_writable":
        target.mkdir()
        target.chmod(0o770)
    elif kind == "file":
        target.write_text("")

    code, _, err = deployment.write(TEAMUP_HTTPS_STATE_DIR=target).run(capsys)

    assert code == 2
    assert "config FAILED  state_dir_unsafe" in err


def test_windows_hosts_are_refused(deployment, capsys, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    code, out, err = deployment.write().run(capsys)
    assert (code, out) == (2, "")
    assert "Linux and macOS hosts only" in err


# --- Acceptance 3 and 4: backend and listener checked separately, loud failures ---


def test_healthy_backend_behind_blocked_ingress(deployment, capsys):
    with backend() as upstream:
        deployment.write(TEAMUP_HTTPS_PORT=free_port(), TEAMUP_UPSTREAM_PORT=upstream)
        code, out, _ = deployment.run(capsys)
        _, report = deployment.report(capsys)

    assert code == 1
    assert report["stages"]["backend"] == {"result": "ok", "code": None, "version": "9.9.9"}
    assert report["stages"]["listener"] == {"result": "failed", "code": "listener_unreachable"}
    assert report["stages"]["route"]["result"] == "skipped"
    assert report["stages"]["external"]["result"] == "pending"
    assert report["ready"] == {"local": False, "external": False}
    assert "listener     FAILED  listener_unreachable" in out
    assert "Start Caddy and read its own log" in out
    assert "Result: NOT READY (listener). Do not share the address yet." in out


@pytest.mark.parametrize("occupant", ["plain_http", "silent"])
def test_another_program_on_the_port_is_a_port_conflict(
    deployment, capsys, monkeypatch, occupant
):
    monkeypatch.setattr(probes, "TIMEOUT", 1)
    with backend() as upstream:
        if occupant == "plain_http":
            holder = backend()
        else:
            holder = silent_listener()
        with holder as port:
            deployment.write(TEAMUP_HTTPS_PORT=port, TEAMUP_UPSTREAM_PORT=upstream)
            code, out, _ = deployment.run(capsys)

    assert code == 1
    assert "backend      ok" in out
    assert "listener     FAILED  port_conflict" in out
    assert "Another program holds the port." in out


@contextmanager
def silent_listener():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        yield listener.getsockname()[1]


def invalid_tls(pki, kind):
    directory = pki["dir"]
    ca = pki["ca"]
    if kind == "expired":
        return write_pair(directory, kind, leaf(ca, starts=-10, ends=-1)), "certificate_expired"
    if kind == "not_yet_valid":
        pair = leaf(ca, starts=2, ends=30)
        return write_pair(directory, kind, pair), "certificate_not_yet_valid"
    if kind == "wrong_name":
        pair = leaf(ca, names=("other.test",))
        return write_pair(directory, kind, pair), "certificate_name_mismatch"
    assert kind == "unknown_ca"
    return write_pair(directory, kind, leaf(authority("Another CA"))), "certificate_untrusted"


@pytest.mark.parametrize("kind", ["expired", "not_yet_valid", "wrong_name", "unknown_ca"])
def test_an_invalid_certificate_fails_on_disk_and_on_the_listener(deployment, capsys, pki, kind):
    (certificate, key), expected = invalid_tls(pki, kind)
    deployment.write(TEAMUP_TLS_CERT=certificate, TEAMUP_TLS_KEY=key)
    with healthy(deployment):
        code, report = deployment.report(capsys)
        _, out, _ = deployment.run(capsys)

    assert code == 1
    codes = stage_codes(report)
    assert codes["certificate"] == expected
    assert codes["listener"] == expected
    assert codes["backend"] is None and report["stages"]["backend"]["result"] == "ok"
    assert report["stages"]["route"]["result"] == "skipped"
    assert f"certificate  FAILED  {expected}" in out
    assert f"listener     FAILED  {expected}" in out


def test_a_certificate_that_only_lax_verification_accepts_fails(deployment, capsys, pki):
    """Python 3.13 Clients verify strictly; the check does so on every Python version."""
    certificate, key = write_pair(
        pki["dir"], "lax", leaf(pki["ca"], authority_key_identifier=False)
    )
    deployment.write(TEAMUP_TLS_CERT=certificate, TEAMUP_TLS_KEY=key)
    with healthy(deployment):
        code, report = deployment.report(capsys)

    assert code == 1
    assert stage_codes(report)["certificate"] == "certificate_invalid"
    assert stage_codes(report)["listener"] == "certificate_invalid"


def test_a_listener_serving_another_certificate_is_named(deployment, capsys, pki):
    other_certificate, other_key = write_pair(pki["dir"], "older", leaf(pki["ca"]))
    with healthy(deployment, certificate=other_certificate, key=other_key):
        code, report = deployment.report(capsys)
        _, out, _ = deployment.run(capsys)

    assert code == 1
    assert stage_codes(report)["certificate"] is None
    assert stage_codes(report)["listener"] == "listener_certificate_differs"
    assert "Restart Caddy after replacing the files" in out


@pytest.mark.parametrize("kind", ["mismatch", "encrypted", "missing", "garbage"])
def test_an_unusable_key_is_refused_without_a_prompt(deployment, capsys, pki, kind):
    key = pki["dir"] / f"key-{kind}.key"
    if kind == "mismatch":
        key = write_pair(pki["dir"], "unrelated", leaf(pki["ca"]))[1]
    elif kind == "encrypted":
        key = write_pair(pki["dir"], "locked", leaf(pki["ca"]), passphrase=b"not-used")[1]
        (pki["dir"] / "locked.pem").write_bytes(pki["cert"].read_bytes())
    elif kind == "garbage":
        key.write_text("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
        key.chmod(0o600)
    deployment.write(TEAMUP_TLS_KEY=key)
    with healthy(deployment, key=pki["key"]):
        code, report = deployment.report(capsys)

    assert code == 1
    assert report["stages"]["certificate"] == {
        "result": "failed", "code": "key_unusable", "path": str(key),
    }
    assert report["stages"]["listener"]["result"] == "ok"


def test_a_world_readable_key_fails_and_a_group_readable_key_passes(deployment, capsys, pki):
    key = pki["dir"] / "shared.key"
    key.write_bytes(pki["key"].read_bytes())
    deployment.write(TEAMUP_TLS_KEY=key)
    with healthy(deployment, key=pki["key"]):
        key.chmod(0o640)
        _, group = deployment.report(capsys)
        key.chmod(0o644)
        code, world = deployment.report(capsys)

    assert stage_codes(group)["certificate"] is None
    assert code == 1
    assert stage_codes(world)["certificate"] == "key_world_readable"


def test_an_unreadable_certificate_or_ca_file_is_named(deployment, capsys, pki, tmp_path):
    missing = tmp_path / "absent.pem"
    with healthy(deployment):
        _, no_cert = deployment.write(TEAMUP_TLS_CERT=missing).report(capsys)
        deployment.write(TEAMUP_TLS_CERT=pki["cert"], TEAMUP_TLS_CA=missing)
        _, no_ca = deployment.report(capsys)

    assert no_cert["stages"]["certificate"] == {
        "result": "failed", "code": "certificate_unreadable", "path": str(missing),
    }
    assert stage_codes(no_cert)["listener"] == "listener_certificate_differs"
    assert no_ca["stages"]["certificate"]["code"] == "certificate_unreadable"
    assert no_ca["stages"]["listener"] == {
        "result": "failed", "code": "certificate_unreadable", "path": str(missing),
    }


def test_a_proxy_whose_upstream_is_down_is_upstream_unreachable(deployment, capsys, pki):
    with backend() as upstream, tls_proxy(pki["cert"], pki["key"], free_port()) as port:
        deployment.write(TEAMUP_HTTPS_PORT=port, TEAMUP_UPSTREAM_PORT=upstream)
        code, report = deployment.report(capsys)
        _, out, _ = deployment.run(capsys)

    assert code == 1
    assert report["stages"]["backend"]["result"] == "ok"
    assert report["stages"]["listener"]["result"] == "ok"
    assert stage_codes(report)["route"] == "upstream_unreachable"
    assert "route        FAILED  upstream_unreachable" in out


@pytest.mark.parametrize(
    "other",
    [
        {"body": json.dumps({"version": "1.0.0"}).encode()},
        {"body": b"<html>hello</html>"},
        {"body": json.dumps({"version": "9.9.9"}).encode(), "status": 404},
        {"body": json.dumps({"version": 7}).encode()},
    ],
)
def test_a_proxy_pointing_at_another_program_is_wrong_upstream(deployment, capsys, pki, other):
    with (
        backend() as upstream,
        backend(**other) as elsewhere,
        tls_proxy(pki["cert"], pki["key"], elsewhere) as port,
    ):
        deployment.write(TEAMUP_HTTPS_PORT=port, TEAMUP_UPSTREAM_PORT=upstream)
        code, report = deployment.report(capsys)

    assert code == 1
    assert report["stages"]["backend"]["result"] == "ok"
    assert report["stages"]["listener"]["result"] == "ok"
    assert stage_codes(report)["route"] == "wrong_upstream"


def test_backend_failures_are_reported_apart_from_the_listener(deployment, capsys, pki):
    with tls_proxy(pki["cert"], pki["key"], free_port()) as port:
        deployment.write(TEAMUP_HTTPS_PORT=port, TEAMUP_UPSTREAM_PORT=free_port())
        _, down = deployment.report(capsys)
        with backend(b"not teamup") as stranger:
            _, foreign = deployment.write(TEAMUP_UPSTREAM_PORT=stranger).report(capsys)

    assert stage_codes(down)["backend"] == "backend_unreachable"
    assert down["stages"]["listener"]["result"] == "ok"
    assert down["stages"]["route"]["result"] == "skipped"
    assert stage_codes(foreign)["backend"] == "backend_not_teamup"


def test_an_unversioned_server_passes_with_the_weaker_route_strength(deployment, capsys):
    with healthy(deployment, version_body=json.dumps({"version": None}).encode()):
        code, report = deployment.report(capsys)
        _, out, _ = deployment.run(capsys)

    assert code == 0
    assert report["stages"]["backend"]["version"] is None
    assert report["stages"]["route"] == {"result": "ok", "code": None, "strength": "shape"}
    assert "the build has no version to compare" in out


# --- Acceptance 3 and 4: the external check stays pending until an outside sign-in ---


def test_the_hosts_own_sign_in_never_verifies_and_an_outside_one_does(
    deployment, capsys, monkeypatch
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.sign_in(OUTSIDE, when=time.time() - 60)
        code, first = deployment.report(capsys, "--require-external")
        assert code == 3
        assert first["stages"]["external"] == {
            "result": "pending", "reason": "no_sign_in", "local_sign_ins": 0,
            "verified_at": None, "certificate_current": None,
        }

        for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "192.0.2.10", "fe80::1", "junk"):
            deployment.sign_in(peer)
        deployment.sign_in(OUTSIDE, status=401)
        deployment.sign_in(OUTSIDE, host="other.test")
        deployment.sign_in(OUTSIDE, uri="/v1/auth/login?next=1")
        deployment.sign_in(OUTSIDE, uri="/v1/auth/session/renew")
        with (deployment.state_dir / state.LOG_NAME).open("a") as log:
            log.write('{"ts": 99999999999, "request": {"remote_ip": "198.51.100.7", "meth')
        code, local = deployment.report(capsys, "--require-external")
        _, text, _ = deployment.run(capsys)
        assert code == 3
        assert local["stages"]["external"]["reason"] == "local_only"
        assert local["stages"]["external"]["local_sign_ins"] == 6
        assert "6 sign-in(s) through the proxy came from this host and do not count." in text
        assert local["ready"] == {"local": True, "external": False}

        (deployment.state_dir / state.LOG_NAME).write_text("")
        moment = time.time()
        deployment.sign_in(OUTSIDE, when=moment, host=deployment.advertised_host.upper())
        code, verified = deployment.report(capsys, "--require-external")
        _, text, _ = deployment.run(capsys)

    assert code == 0
    external = verified["stages"]["external"]
    assert external["result"] == "verified"
    assert external["certificate_current"] is True
    assert external["verified_at"] == command._iso(moment)
    assert verified["ready"] == {"local": True, "external": True}
    assert "Outside sign-in:    VERIFIED. Last seen at" in text
    assert "Result: READY. Local checks pass and an outside sign-in was seen." in text


def test_a_loopback_bind_can_never_be_verified(deployment, capsys):
    with healthy(deployment):
        deployment.run(capsys)
        deployment.sign_in("127.0.0.1")
        code, report = deployment.report(capsys, "--require-external")
        _, out, _ = deployment.run(capsys)

    assert code == 3
    assert report["stages"]["external"]["reason"] == "loopback_bind"
    assert report["listen"]["loopback_only"] is True
    assert "Set TEAMUP_HTTPS_BIND to the private or VPN address before sharing." in out


def test_declared_local_networks_do_not_count(deployment, capsys, monkeypatch):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.write(TEAMUP_HTTPS_LOCAL_PEERS="198.51.100.0/24,fd00::/8")
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        deployment.sign_in("fd00::7")
        _, declared = deployment.report(capsys)
        deployment.sign_in("203.0.113.9")
        _, outside = deployment.report(capsys)

    assert declared["stages"]["external"]["reason"] == "local_only"
    assert declared["stages"]["external"]["local_sign_ins"] == 2
    assert outside["stages"]["external"]["result"] == "verified"


def test_a_host_that_binds_foreign_addresses_cannot_judge_locality(
    deployment, capsys, monkeypatch
):
    monkeypatch.setattr(state, "_can_bind", lambda address: True)
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        code, unknown = deployment.report(capsys)
        _, out, _ = deployment.run(capsys)
        deployment.write(TEAMUP_HTTPS_LOCAL_PEERS="192.0.2.0/24")
        _, declared = deployment.report(capsys)

    assert code == 0
    assert unknown["stages"]["external"]["result"] == "pending"
    assert unknown["stages"]["external"]["reason"] == "locality_unknown"
    assert "List this host's networks in TEAMUP_HTTPS_LOCAL_PEERS." in out
    assert declared["stages"]["external"]["result"] == "verified"


def test_verification_survives_log_rolling_and_a_restart_but_not_a_new_configuration(
    deployment, capsys, monkeypatch
):
    with healthy(deployment) as (port, _), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        deployment.run(capsys)
        (deployment.state_dir / state.LOG_NAME).unlink()
        _, rolled = deployment.report(capsys)
        assert rolled["stages"]["external"]["result"] == "verified"

        deployment.sign_in(OUTSIDE, when=time.time() - 1)
        _, moved = deployment.write(TEAMUP_HTTPS_PUBLIC_PORT=port + 1).report(capsys)
        assert moved["stages"]["external"]["result"] == "pending"
        assert moved["origin"].endswith(f":{port + 1}")
        _, again = deployment.report(capsys)
        assert again["stages"]["external"]["result"] == "pending"

        deployment.write(TEAMUP_HTTPS_PUBLIC_PORT=None)
        _, back = deployment.report(capsys)
        assert back["stages"]["external"]["result"] == "pending"


@pytest.mark.parametrize("damage", ["garbage", "other_schema", "deleted"])
def test_a_lost_state_file_starts_a_new_baseline(deployment, capsys, monkeypatch, damage):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        _, before = deployment.report(capsys)
        path = deployment.state_dir / state.STATE_NAME
        if damage == "garbage":
            path.write_text("{not json")
        elif damage == "other_schema":
            path.write_text(json.dumps(json.loads(path.read_text()) | {"schema_version": 99}))
        else:
            path.unlink()
        status_code, status_out, _ = deployment.run(capsys, verb="status")
        _, after = deployment.report(capsys)

    assert before["stages"]["external"]["result"] == "verified"
    assert status_code == 4
    assert "no check has run for this configuration" in status_out
    assert after["stages"]["external"]["result"] == "pending"
    assert json.loads(path.read_text())["schema_version"] == state.SCHEMA_VERSION


def test_a_replaced_certificate_keeps_verified_but_says_it_is_older(
    deployment, capsys, monkeypatch, pki
):
    renewed_certificate, renewed_key = write_pair(pki["dir"], "renewed", leaf(pki["ca"]))
    with backend() as upstream, private_interface(monkeypatch, deployment):
        with tls_proxy(pki["cert"], pki["key"], upstream) as port:
            deployment.write(TEAMUP_HTTPS_PORT=port, TEAMUP_UPSTREAM_PORT=upstream)
            deployment.run(capsys)
            deployment.sign_in(OUTSIDE)
            deployment.run(capsys)
        with tls_proxy(renewed_certificate, renewed_key, upstream, port=port):
            deployment.write(TEAMUP_TLS_CERT=renewed_certificate, TEAMUP_TLS_KEY=renewed_key)
            _, report = deployment.report(capsys)
            _, out, _ = deployment.run(capsys)
            deployment.sign_in(OUTSIDE)
            _, fresh = deployment.report(capsys)

    assert report["stages"]["external"]["result"] == "verified"
    assert report["stages"]["external"]["certificate_current"] is False
    assert "VERIFIED (before the current certificate)" in out
    assert fresh["stages"]["external"]["certificate_current"] is True


def test_status_reads_the_stored_report_without_connecting(deployment, capsys, monkeypatch):
    with healthy(deployment):
        _, checked = deployment.report(capsys)

    def refuse(*args, **kwargs):
        raise AssertionError("status must not open a connection")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    before = (deployment.state_dir / state.STATE_NAME).read_bytes()
    code, stored = deployment.report(capsys, verb="status")
    _, out, _ = deployment.run(capsys, verb="status")
    required, _, _ = deployment.run(capsys, "--require-external", verb="status")

    assert code == 0
    assert stored == checked
    assert out.startswith(
        f"TeamUp HTTPS ingress: STORED RESULT from just now ({checked['checked_at']})\n"
        "Nothing was probed now. Run check for the current state.\n"
    )
    assert required == 3
    assert (deployment.state_dir / state.STATE_NAME).read_bytes() == before


def test_status_reports_a_stored_failure_and_a_missing_check(deployment, capsys):
    code, report = deployment.write().report(capsys, verb="status")
    assert code == 4
    assert report["checked_at"] is None
    assert {stage["result"] for name, stage in report["stages"].items() if name != "config"} == {
        "skipped", "pending",
    }

    deployment.run(capsys)
    code, out, _ = deployment.run(capsys, verb="status")
    assert code == 1
    assert "listener     FAILED  listener_unreachable" in out


def test_two_checks_at_once_keep_the_evidence_either_one_found(
    deployment, capsys, monkeypatch
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        config = configuration.load(deployment.env_file, {})
        results, errors = [], []

        def check():
            try:
                results.append(command.run_check(config))
            except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=check) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        _, final = deployment.report(capsys, verb="status")

    assert errors == []
    assert [r["stages"]["external"]["result"] for r in results] == ["verified"] * 6
    assert final["stages"]["external"]["result"] == "verified"
    assert set(os.listdir(deployment.state_dir)) == {
        state.LOCK_NAME, state.STATE_NAME, state.LOG_NAME,
    }


def test_a_held_lock_ends_the_check_as_busy_and_a_crashed_writer_leaves_no_trace(
    deployment, capsys, monkeypatch
):
    import fcntl

    monkeypatch.setattr(state, "LOCK_WAIT", 0.3)
    with healthy(deployment):
        deployment.run(capsys)
        stored = (deployment.state_dir / state.STATE_NAME).read_bytes()
        (deployment.state_dir / (state.STATE_NAME + ".tmp")).write_text("{half")
        holder = os.open(deployment.state_dir / state.LOCK_NAME, os.O_RDWR)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX)
            code, out, err = deployment.run(capsys)
        finally:
            os.close(holder)
        assert (code, out) == (1, "")
        assert "state_busy" in err
        assert (deployment.state_dir / state.STATE_NAME).read_bytes() == stored

        code, _, _ = deployment.run(capsys)
        assert code == 0
        assert not (deployment.state_dir / (state.STATE_NAME + ".tmp")).exists()


def test_the_module_runs_as_a_command_in_a_clean_environment(deployment, tmp_path):
    with healthy(deployment):
        result = subprocess.run(
            [sys.executable, "-m", "scripts.ops.https_ingress", "check", "--json",
             "--env-file", str(deployment.env_file)],
            cwd=ROOT,
            env=minimal_env(),
            capture_output=True,
            text=True,
            timeout=PROCESS_START_TIMEOUT,
            check=False,
        )
    again = subprocess.run(
        [sys.executable, "-m", "scripts.ops.https_ingress", "status",
         "--env-file", str(deployment.env_file)],
        cwd=ROOT,
        env=minimal_env(),
        capture_output=True,
        text=True,
        timeout=PROCESS_START_TIMEOUT,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["ready"] == {"local": True, "external": False}
    assert again.returncode == 0, again.stderr
    assert "Address to share:" in again.stdout


# --- Findings of the independent review of 01f75069 ---


def own_address(monkeypatch, address="203.0.113.50"):
    """Make ``address`` one that this host can bind, as an interface address would be."""
    import ipaddress

    monkeypatch.setattr(state, "_can_bind", lambda candidate: candidate == ipaddress.ip_address(address))
    return address


@pytest.mark.parametrize("peers", [None, "172.17.0.0/16"])
def test_the_hosts_own_address_is_local_with_or_without_declared_networks(
    deployment, capsys, monkeypatch, peers
):
    mine = own_address(monkeypatch)
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.write(TEAMUP_HTTPS_LOCAL_PEERS=peers)
        deployment.run(capsys)
        deployment.sign_in(mine)
        code, own = deployment.report(capsys, "--require-external")
        deployment.sign_in("172.17.0.9")
        _, bridge = deployment.report(capsys)
        deployment.sign_in(OUTSIDE)
        _, outside = deployment.report(capsys)

    assert code == 3
    assert own["stages"]["external"]["reason"] == "local_only"
    assert own["stages"]["external"]["local_sign_ins"] == 1
    assert bridge["stages"]["external"]["result"] == ("pending" if peers else "verified")
    assert outside["stages"]["external"]["result"] == "verified"


def test_binding_tells_this_hosts_addresses_from_others():
    import ipaddress

    assert state._can_bind(ipaddress.ip_address("127.0.0.1"))
    locality = state.Locality.__new__(state.Locality)
    locality.bind_test = not state._can_bind(ipaddress.ip_address("192.0.2.1"))
    if locality.bind_test:
        assert not state._can_bind(ipaddress.ip_address("198.51.100.7"))


def test_a_stored_verification_is_rechecked_against_the_current_rules(
    deployment, capsys, monkeypatch, pki, tmp_path
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        _, verified = deployment.report(capsys)
        (deployment.state_dir / state.LOG_NAME).unlink()

        # The operator learns that the verifying address was the host's own NAT gateway.
        _, declared = deployment.write(TEAMUP_HTTPS_LOCAL_PEERS="198.51.100.0/24").report(capsys)
        _, undeclared = deployment.write(TEAMUP_HTTPS_LOCAL_PEERS=None).report(capsys)

    assert verified["stages"]["external"]["result"] == "verified"
    assert declared["stages"]["external"]["result"] == "pending"
    assert undeclared["stages"]["external"]["result"] == "pending"


@pytest.mark.parametrize("change", ["trust_mode", "ca_file"])
def test_a_changed_trust_declaration_returns_to_pending(
    deployment, capsys, monkeypatch, pki, tmp_path, change
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE, when=time.time())
        _, verified = deployment.report(capsys)
        if change == "trust_mode":
            deployment.write(TEAMUP_HTTPS_TRUST="public-ca", TEAMUP_TLS_CA=None)
        else:
            other = tmp_path / "other-ca.pem"
            other.write_bytes(pki["ca_path"].read_bytes() + b"\n")
            deployment.write(TEAMUP_TLS_CA=other)
        _, changed = deployment.report(capsys)

    assert verified["stages"]["external"]["result"] == "verified"
    assert changed["stages"]["external"]["result"] == "pending"


def test_reset_forgets_a_verification_and_old_sign_ins_do_not_bring_it_back(
    deployment, capsys, monkeypatch
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        deployment.run(capsys)
        code, out, _ = deployment.run(capsys, verb="reset")
        assert code == 0
        assert "The stored result was removed." in out
        assert not (deployment.state_dir / state.STATE_NAME).exists()
        assert deployment.run(capsys, verb="status")[0] == 4
        _, after = deployment.report(capsys)
        deployment.run(capsys, verb="reset")
        nothing, out, _ = deployment.run(capsys, verb="reset")

    assert after["stages"]["external"]["result"] == "pending"
    assert (nothing, out.strip()) == (0, "Nothing was stored.")


def test_only_a_sign_in_to_the_advertised_port_verifies(deployment, capsys, monkeypatch):
    with healthy(deployment) as (port, _), private_interface(monkeypatch, deployment):
        deployment.write(TEAMUP_HTTPS_PUBLIC_PORT=443)
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE, host=f"{HOST}:{port}")
        deployment.sign_in(OUTSIDE, host=f"{HOST}:notaport")
        deployment.sign_in(OUTSIDE, host="other.test:443")
        _, direct = deployment.report(capsys)
        deployment.sign_in(OUTSIDE, host=HOST)
        _, advertised = deployment.report(capsys)

    assert direct["origin"] == f"https://{HOST}"
    assert direct["stages"]["external"]["result"] == "pending"
    assert advertised["stages"]["external"]["result"] == "verified"


def test_an_intermediate_certificate_as_the_ca_file_is_refused(deployment, capsys, pki, tmp_path):
    from cryptography.hazmat.primitives import serialization

    root = authority("Root", path_length=1)
    intermediate = authority("Issuing", issuer=root)
    pem = serialization.Encoding.PEM
    certificate, key = write_pair(tmp_path, "chained", leaf(intermediate))
    certificate.write_bytes(
        certificate.read_bytes() + intermediate[1].public_bytes(pem)
    )
    root_path = tmp_path / "root.pem"
    root_path.write_bytes(root[1].public_bytes(pem))
    intermediate_path = tmp_path / "intermediate.pem"
    intermediate_path.write_bytes(intermediate[1].public_bytes(pem))
    deployment.write(TEAMUP_TLS_CERT=certificate, TEAMUP_TLS_KEY=key)

    with healthy(deployment):
        code, wrong = deployment.write(TEAMUP_TLS_CA=intermediate_path).report(capsys)
        _, out, _ = deployment.run(capsys)
        ok_code, right = deployment.write(TEAMUP_TLS_CA=root_path).report(capsys)

    assert code == 1
    for stage in ("certificate", "listener"):
        assert wrong["stages"][stage] == {
            "result": "failed", "code": "ca_not_root", "path": str(intermediate_path),
        }
    assert "Give teammates the root CA certificate" in out
    assert ok_code == 0, right

    # The Client's own verification on Python 3.12 refuses the same file.
    import ssl

    strict_client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    strict_client.load_verify_locations(cafile=str(intermediate_path))
    strict_client.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(str(certificate), str(key))
    with pytest.raises(ssl.SSLCertVerificationError):
        probes._memory_handshake(server, strict_client, HOST)


def test_without_a_state_directory_local_checks_run_and_outside_stays_pending(
    deployment, capsys
):
    with healthy(deployment):
        deployment.write(TEAMUP_HTTPS_STATE_DIR=None)
        code, report = deployment.report(capsys)
        required, out, _ = deployment.run(capsys, "--require-external")
        status_code, status_out, _ = deployment.run(capsys, verb="status")
        reset_code, reset_out, _ = deployment.run(capsys, verb="reset")

    assert code == 0
    assert {s["result"] for n, s in report["stages"].items() if n != "external"} == {"ok"}
    assert report["stages"]["external"] == {
        "result": "pending", "reason": "state_dir_unset", "local_sign_ins": 0,
        "verified_at": None, "certificate_current": None,
    }
    assert required == 3
    assert "TEAMUP_HTTPS_STATE_DIR is not set, so Caddy keeps no sign-in record" in out
    assert status_code == 4
    assert "TEAMUP_HTTPS_STATE_DIR is not set, so check results are not kept." in status_out
    assert (reset_code, reset_out.strip()) == (
        0, "TEAMUP_HTTPS_STATE_DIR is not set, so nothing is stored.",
    )
    assert os.listdir(deployment.state_dir) == []


def substituted(text, environ):
    """Caddy's own rule: ``{$NAME}`` and ``{$NAME:default}`` are replaced as plain text."""
    import re

    def value(match):
        name, _, default = match.group(1).partition(":")
        return environ.get(name, default)

    return re.sub(r"\{\$([^}]+)\}", value, text)


def test_todays_variable_set_leaves_the_caddyfile_without_a_log():
    today = {
        "TEAMUP_HTTPS_HOST": "teamup.corp.example",
        "TEAMUP_HTTPS_PORT": "443",
        "TEAMUP_TLS_CERT": "/etc/teamup/tls/teamup.pem",
        "TEAMUP_TLS_KEY": "/etc/teamup/tls/teamup.key",
        "TEAMUP_UPSTREAM_PORT": "8765",
    }
    source = (ROOT / "deploy" / "Caddyfile").read_text()
    site = source[source.index("https://{$TEAMUP_HTTPS_HOST}") :]

    def directives(environ):
        lines = [line.split("#")[0].strip() for line in substituted(site, environ).splitlines()]
        return [line for line in lines if line]

    assert "{$TEAMUP_HTTPS_STATE_DIR}" not in source.split("import teamup_sign_ins ")[0]
    off = directives(today)
    assert "import teamup_sign_ins unset off" in off
    assert not any(line.startswith(("log", "servers", "protocols")) for line in off)
    assert "teamup_sign_ins_off) {\n}" in source

    on = directives(today | {"TEAMUP_HTTPS_STATE_DIR": "/var/lib/teamup/https"})
    assert (
        "import teamup_sign_ins /var/lib/teamup/https on /var/lib/teamup/https/sign-ins.log" in on
    )
    assert [line for line in on if not line.startswith("import teamup_sign_ins")] == [
        line for line in off if not line.startswith("import teamup_sign_ins")
    ]
    options = source[: source.index("}") + 1]
    assert options.split() == ["{", "admin", "off", "auto_https", "off", "}"]


def test_an_outside_line_on_a_loopback_bind_is_never_verified(deployment, capsys):
    with healthy(deployment):
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE)
        code, report = deployment.report(capsys, "--require-external")
        _, out, _ = deployment.run(capsys)

    assert code == 3
    assert report["stages"]["external"]["result"] == "pending"
    assert report["stages"]["external"]["reason"] == "loopback_bind"
    assert "VERIFIED" not in out and "Result: READY" not in out


@pytest.mark.parametrize(
    "damage",
    [
        {"report": {}},
        {"report": {"checked_at": "x", "stages": {}, "ready": {}}},
        {"verified_at": float("nan"), "verified_peer": OUTSIDE},
        {"verified_at": float("inf"), "verified_peer": OUTSIDE},
        {"verified_at": 1e300, "verified_peer": OUTSIDE},
        {"verified_at": 5.0},
        {"baseline_at": "yesterday"},
        {"checked_at": None},
    ],
)
def test_malformed_state_is_treated_as_absent_and_never_crashes(
    deployment, capsys, monkeypatch, damage
):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        path = deployment.state_dir / state.STATE_NAME
        path.write_text(json.dumps(json.loads(path.read_text()) | damage))
        status_code, status_out, status_err = deployment.run(capsys, verb="status")
        code, report = deployment.report(capsys)
        after, _, _ = deployment.run(capsys, verb="status")

    assert (status_code, status_err) == (4, "")
    assert "no check has run for this configuration" in status_out
    assert code == 0
    assert report["stages"]["external"]["result"] == "pending"
    assert after == 0


def test_log_lines_with_impossible_times_are_ignored(deployment, capsys, monkeypatch):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        template = (
            '{"ts": WHEN, "status": 200, "request": {"remote_ip": "PEER", "method": "POST",'
            ' "host": "HOST", "uri": "/v1/auth/login"}}\n'
        ).replace("PEER", OUTSIDE).replace("HOST", deployment.advertised_host)
        with (deployment.state_dir / state.LOG_NAME).open("a") as log:
            for when in ("NaN", "Infinity", "1e300", str(time.time() + 86400), '"soon"', "true"):
                log.write(template.replace("WHEN", when))
        code, report = deployment.report(capsys)
        _, out, err = deployment.run(capsys)

    # The stand-in servers of this test share stderr; only the command's own code matters.
    assert code == 0
    assert "https_ingress" not in err
    assert report["stages"]["external"]["result"] == "pending"
    assert "PENDING" in out


def test_status_never_crashes_on_a_stored_report_with_one_value_changed(
    deployment, capsys, monkeypatch
):
    def paths(value, prefix=()):
        yield prefix
        if isinstance(value, dict):
            for key, item in value.items():
                yield from paths(item, (*prefix, key))

    def changed(document, path, replacement):
        copy = json.loads(json.dumps(document))
        parent = copy
        for key in path[:-1]:
            parent = parent[key]
        if replacement is DELETED:
            del parent[path[-1]]
        else:
            parent[path[-1]] = replacement
        return copy

    DELETED = object()
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.write(TEAMUP_HTTPS_PUBLIC_PORT=443)
        deployment.run(capsys)
        deployment.sign_in(OUTSIDE, host=HOST)
        deployment.run(capsys)
    path = deployment.state_dir / state.STATE_NAME
    stored = json.loads(path.read_text())
    assert stored["report"]["stages"]["external"]["result"] == "verified"

    tried = refused = 0
    for where in paths(stored["report"]):
        if not where:
            continue
        for replacement in (DELETED, None, {}, [], "x", 5, True, 1.5):
            path.write_text(json.dumps(stored | {"report": changed(stored["report"], where, replacement)}))
            for arguments in ((), ("--json",)):
                code, _, err = deployment.run(capsys, *arguments, verb="status")
                assert code in (0, 4) and err == "", (where, replacement, code, err)
                refused += code == 4
                tried += 1
    assert tried > 500 and refused > tried // 2


def test_a_deeply_nested_log_line_is_ignored(deployment, capsys, monkeypatch):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        deployment.run(capsys)
        with (deployment.state_dir / state.LOG_NAME).open("a") as log:
            log.write("[" * 100_000 + "\n")
        deployment.sign_in(OUTSIDE)
        code, report = deployment.report(capsys)
        (deployment.state_dir / state.STATE_NAME).write_text("[" * 100_000)
        status_code, _, _ = deployment.run(capsys, verb="status")

    assert code == 0
    assert report["stages"]["external"]["result"] == "verified"
    assert status_code == 4


def test_a_stored_verification_does_not_survive_on_a_loopback_bind(deployment, capsys):
    with healthy(deployment):
        deployment.run(capsys)
        path = deployment.state_dir / state.STATE_NAME
        stored = json.loads(path.read_text())
        assert stored["verified_at"] is None
        path.write_text(
            json.dumps(stored | {"verified_at": stored["checked_at"], "verified_peer": OUTSIDE})
        )
        code, report = deployment.report(capsys, "--require-external")

    assert code == 3
    assert report["stages"]["external"]["reason"] == "loopback_bind"
    assert json.loads(path.read_text())["verified_peer"] is None


def test_a_differing_public_port_is_called_out_in_the_output(deployment, capsys, monkeypatch):
    with healthy(deployment), private_interface(monkeypatch, deployment):
        _, same, _ = deployment.run(capsys)
        deployment.write(TEAMUP_HTTPS_PUBLIC_PORT=443)
        _, pending, _ = deployment.run(capsys)
        deployment.sign_in(OUTSIDE, host=HOST)
        _, verified, _ = deployment.run(capsys)
        _, stored, _ = deployment.run(capsys, verb="status")

    assert "is not checked" not in same
    for out in (pending, verified, stored):
        assert "The forward from public port 443 to this port is not checked." in out
    for out in (verified, stored):
        assert "Whether it came through public port 443 is not known." in out

