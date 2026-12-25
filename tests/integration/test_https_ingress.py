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

WINDOWS = sys.platform == "win32"

# The command refuses to run on Windows (see test_windows_hosts_are_refused). Its
# logic below that refusal is tested on every platform through ``command.execute``.
# Only tests that need a POSIX facility are skipped on Windows, each for its reason.
posix_modes = pytest.mark.skipif(
    WINDOWS, reason="needs POSIX file mode bits, which Windows does not have"
)
symlinks = pytest.mark.skipif(
    WINDOWS,
    reason=(
        "needs a symbolic link, which Windows creates only with a privilege the CI "
        "runner is not guaranteed to have"
    ),
)
descriptors = pytest.mark.skipif(
    WINDOWS,
    reason=(
        "counts open descriptors in /dev/fd and checks the O_NOCTTY and O_NONBLOCK "
        "open flags, none of which Windows has"
    ),
)
private_key = pytest.mark.skipif(
    WINDOWS,
    reason=(
        "expects the certificate stage to accept the key file, and the stage refuses a "
        "world-readable key by POSIX mode bits, which every Windows file fails"
    ),
)


def stored(test):
    """A test that runs the command with a state directory."""
    skip = pytest.mark.skipif(
        WINDOWS,
        reason=(
            "runs the command with a state directory, which needs the POSIX advisory "
            "lock (fcntl) and the POSIX owner and mode rules for that directory"
        ),
    )
    return pytest.mark.usefixtures("state_directory")(skip(test))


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
    def __init__(self, root, pki, state_dir=None):
        self.root = root
        self.state_dir = state_dir
        self.env_file = root / "https.env"
        self.values = {}
        self.write(
            TEAMUP_HTTPS_HOST=HOST,
            TEAMUP_HTTPS_PORT="1",
            TEAMUP_HTTPS_BIND="127.0.0.1",
            TEAMUP_TLS_CERT=pki["cert"],
            TEAMUP_TLS_KEY=pki["key"],
            TEAMUP_UPSTREAM_PORT="1",
            TEAMUP_HTTPS_TRUST="private-ca",
            TEAMUP_TLS_CA=pki["ca_path"],
            TEAMUP_HTTPS_STATE_DIR=state_dir,
        )

    def write(self, **changes):
        for name, value in changes.items():
            if value is None:
                self.values.pop(name, None)
            elif isinstance(value, Path):
                # The env file allows no backslash, so a Windows path is written with "/".
                self.values[name] = value.as_posix()
            else:
                self.values[name] = str(value)
        # Bytes, so that Windows does not turn the line endings into CR LF.
        self.env_file.write_bytes(
            "".join(f"{k}={v}\n" for k, v in self.values.items()).encode("ascii")
        )
        return self

    def run(self, capsys, *arguments, verb="check", entry=None):
        """Run the command below the platform refusal, or through ``entry``."""
        capsys.readouterr()
        argv = [verb, "--env-file", str(self.env_file), *arguments]
        code = entry(argv) if entry else command.execute(command.parse(argv))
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
def state_directory(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def deployment(request, tmp_path, pki):
    """Without a state directory, unless the test asks for ``state_directory``."""
    root = tmp_path / "deployment"
    root.mkdir()
    wanted = "state_directory" in request.fixturenames
    return Deployment(root, pki, request.getfixturevalue("state_directory") if wanted else None)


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


@private_key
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


@private_key
def test_public_ca_is_reported_and_verified_against_the_system_store(deployment, capsys):
    with healthy(deployment):
        deployment.write(TEAMUP_HTTPS_TRUST="public-ca", TEAMUP_TLS_CA=None)
        code, report = deployment.report(capsys)

    assert code == 1
    assert report["trust"] == {"mode": "public-ca"}
    assert stage_codes(report)["certificate"] == "certificate_untrusted"
    assert stage_codes(report)["listener"] == "certificate_untrusted"


@stored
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
        ({"TEAMUP_HTTPS_PORT": "65536"}, "TEAMUP_HTTPS_PORT must be a port number"),
        ({"TEAMUP_HTTPS_PORT": "4" * 5000}, "TEAMUP_HTTPS_PORT must be a port number"),
        ({"TEAMUP_HTTPS_PUBLIC_PORT": "4" * 5000}, "TEAMUP_HTTPS_PUBLIC_PORT must be a port"),
        ({"TEAMUP_UPSTREAM_PORT": "4" * 5000}, "TEAMUP_UPSTREAM_PORT must be a port number"),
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
    deployment.env_file.write_bytes(text.encode("utf-8"))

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


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_a_state_directory_that_is_absent_or_a_file_is_refused(deployment, capsys, tmp_path, kind):
    target = tmp_path / kind
    if kind == "file":
        target.write_text("")

    code, _, err = deployment.write(TEAMUP_HTTPS_STATE_DIR=target).run(capsys)

    assert code == 2
    assert "config FAILED  state_dir_unsafe" in err


@stored
@pytest.mark.parametrize("kind", ["symlink", "group_writable", "owner_read_only"])
def test_an_unsafe_state_directory_is_refused(deployment, capsys, tmp_path, kind):
    target = tmp_path / kind
    if kind == "symlink":
        target.symlink_to(deployment.state_dir, target_is_directory=True)
    else:
        target.mkdir()
        target.chmod(0o770 if kind == "group_writable" else 0o500)

    code, _, err = deployment.write(TEAMUP_HTTPS_STATE_DIR=target).run(capsys)

    assert code == 2
    assert "config FAILED  state_dir_unsafe" in err


def test_windows_hosts_are_refused(deployment, capsys, monkeypatch):
    """On Windows this is the real refusal. Elsewhere the platform name is replaced."""
    if not WINDOWS:
        monkeypatch.setattr(sys, "platform", "win32")
    with healthy(deployment):
        code, out, err = deployment.run(capsys, entry=command.main)
        json_code, json_out, _ = deployment.run(capsys, "--json", entry=command.main)
        status_code, _, _ = deployment.run(capsys, verb="status", entry=command.main)
        reset_code, _, _ = deployment.run(capsys, verb="reset", entry=command.main)

    assert (code, out) == (2, "")
    assert err == "This command supports Linux and macOS hosts only.\n"
    assert (json_code, json_out) == (2, "")
    assert (status_code, reset_code) == (2, 2)


# --- Acceptance 3 and 4: backend and listener checked separately, loud failures ---


@private_key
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


@private_key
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


@private_key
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


@private_key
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


@posix_modes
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


@private_key
def test_an_unreadable_certificate_or_ca_file_is_named(deployment, capsys, pki, tmp_path):
    missing = tmp_path / "absent.pem"
    with healthy(deployment):
        _, no_cert = deployment.write(TEAMUP_TLS_CERT=missing).report(capsys)
        deployment.write(TEAMUP_TLS_CERT=pki["cert"], TEAMUP_TLS_CA=missing)
        _, no_ca = deployment.report(capsys)

    assert no_cert["stages"]["certificate"] == {
        "result": "failed", "code": "certificate_unreadable", "path": str(missing),
    }
    assert no_cert["stages"]["listener"] == no_cert["stages"]["certificate"]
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
        with backend(b"[" * 2000 + b"]" * 2000) as nested:
            _, deep = deployment.write(TEAMUP_UPSTREAM_PORT=nested).report(capsys)

    assert stage_codes(down)["backend"] == "backend_unreachable"
    assert down["stages"]["listener"]["result"] == "ok"
    assert down["stages"]["route"]["result"] == "skipped"
    assert stage_codes(foreign)["backend"] == "backend_not_teamup"
    assert stage_codes(deep)["backend"] == "backend_not_teamup"


@private_key
def test_an_unversioned_server_passes_with_the_weaker_route_strength(deployment, capsys):
    with healthy(deployment, version_body=json.dumps({"version": None}).encode()):
        code, report = deployment.report(capsys)
        _, out, _ = deployment.run(capsys)

    assert code == 0
    assert report["stages"]["backend"]["version"] is None
    assert report["stages"]["route"] == {"result": "ok", "code": None, "strength": "shape"}
    assert "the build has no version to compare" in out


# --- Acceptance 3 and 4: the external check stays pending until an outside sign-in ---


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@pytest.mark.usefixtures("state_directory")
def test_the_module_runs_as_a_command_in_a_clean_environment(deployment):
    """The real entry point in its own process: it works on POSIX and refuses on Windows."""

    def module(*arguments):
        return subprocess.run(
            [sys.executable, "-m", "scripts.ops.https_ingress", *arguments,
             "--env-file", str(deployment.env_file)],
            cwd=ROOT,
            env=minimal_env(),
            capture_output=True,
            text=True,
            timeout=PROCESS_START_TIMEOUT,
            check=False,
        )

    with healthy(deployment):
        result = module("check", "--json")
    again = module("status")

    if WINDOWS:
        for refused in (result, again):
            assert refused.returncode == 2
            assert refused.stdout == ""
            assert refused.stderr == "This command supports Linux and macOS hosts only.\n"
        assert list(deployment.state_dir.iterdir()) == []
        return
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@private_key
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


@private_key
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
    assert [path.name for path in deployment.root.iterdir()] == ["https.env"]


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

    # No snippet-argument syntax: {args[N]} needs Caddy 2.7 and {args.N} is deprecated.
    assert "{args" not in source
    off = directives(today)
    assert "import teamup_no_sign_in_log" in off
    assert not any(line.startswith(("log", "servers", "protocols")) for line in off)
    assert "(teamup_no_sign_in_log) {\n}" in source
    assert "(teamup_unset/sign-ins.log) {" in substituted(source, today)

    state_dir = "/var/lib/teamup/https"
    with_log = today | {"TEAMUP_HTTPS_STATE_DIR": state_dir}
    on = directives(with_log)
    assert f"import {state_dir}/sign-ins.log" in on
    assert f"({state_dir}/sign-ins.log) {{" in substituted(source, with_log)
    assert f"output file {state_dir}/sign-ins.log {{" in substituted(source, with_log)
    assert [line for line in on if not line.startswith("import ")] == [
        line for line in off if not line.startswith("import ")
    ]
    # Set but empty: the imported snippet's vars line has too few arguments.
    empty = substituted(source, today | {"TEAMUP_HTTPS_STATE_DIR": ""})
    assert "import /sign-ins.log" in empty and "(/sign-ins.log) {" in empty
    assert "\tvars teamup_https_state_dir \n" in empty
    options = source[: source.index("}") + 1]
    assert options.split() == ["{", "admin", "off", "auto_https", "off", "}"]


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


@stored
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


# --- The rules below the stored state, on every platform ---
#
# The tests marked ``stored`` reach these rules through the command and its state
# file. These call the same functions directly, so they also run on Windows.


def configured(deployment, tmp_path, **changes):
    """The parsed configuration, with a directory for the evidence log."""
    import dataclasses

    directory = tmp_path / "evidence"
    directory.mkdir(exist_ok=True)
    config = configuration.load(deployment.write(**changes).env_file, {})
    return dataclasses.replace(config, state_dir=directory)


def log_line(peer, when, host, status=200, method="POST", uri="/v1/auth/login"):
    request = {"remote_ip": peer, "method": method, "host": host, "uri": uri}
    return json.dumps({"ts": when, "request": request, "status": status}) + "\n"


def local_stages(listener="ok"):
    stage = {"result": "ok", "code": None}
    return {
        "config": dict(stage),
        "certificate": stage | {"not_after": "2030-01-01T00:00:00Z"},
        "backend": stage | {"version": "9.9.9"},
        "listener": dict(stage) if listener == "ok" else {"result": "failed", "code": listener},
        "route": stage | {"strength": "version"} if listener == "ok" else dict(probes.SKIPPED),
    }


def test_the_fingerprint_follows_what_a_verification_depends_on(deployment, tmp_path, pki):
    other_ca = tmp_path / "other-ca.pem"
    other_ca.write_bytes(pki["ca_path"].read_bytes() + b"\n")
    base = state.fingerprint(configured(deployment, tmp_path))

    changed = {
        "public port": {"TEAMUP_HTTPS_PUBLIC_PORT": 8443},
        "bind": {"TEAMUP_HTTPS_BIND": "192.0.2.10"},
        "port": {"TEAMUP_HTTPS_PORT": 2},
        "upstream": {"TEAMUP_UPSTREAM_PORT": 2},
        "trust": {"TEAMUP_HTTPS_TRUST": "public-ca", "TEAMUP_TLS_CA": None},
        "ca file": {"TEAMUP_TLS_CA": other_ca},
    }
    for name, change in changed.items():
        fresh = Deployment(deployment.root, pki)
        assert state.fingerprint(configured(fresh, tmp_path, **change)) != base, name
    fresh = Deployment(deployment.root, pki)
    same = configured(fresh, tmp_path, TEAMUP_HTTPS_LOCAL_PEERS="172.17.0.0/16")
    assert state.fingerprint(same) == base


def test_locality_rules_tell_this_hosts_peers_from_outside_ones(
    deployment, tmp_path, monkeypatch
):
    import ipaddress

    mine = own_address(monkeypatch)
    config = configured(
        deployment, tmp_path,
        TEAMUP_HTTPS_BIND="192.0.2.10", TEAMUP_HTTPS_LOCAL_PEERS="172.17.0.0/16,fd00::/8",
    )
    locality = state.Locality(config)

    assert locality.bind_test and locality.known
    for peer in (
        "127.0.0.1", "::1", "::ffff:127.0.0.1", "169.254.7.7", "fe80::1", "0.0.0.0",
        "192.0.2.10", "::ffff:192.0.2.10", "172.17.0.9", "fd00::9", mine, "not-an-address",
        "", None,
    ):
        assert locality.is_local(peer), peer
    for peer in (OUTSIDE, f"::ffff:{OUTSIDE}", "2001:db8::1", "172.18.0.9", "192.0.2.11"):
        assert not locality.is_local(peer), peer

    # A host that can bind any address learns nothing from binding.
    monkeypatch.setattr(state, "_can_bind", lambda address: True)
    declared = state.Locality(config)
    assert not declared.bind_test and declared.known
    assert not declared.is_local(OUTSIDE)
    assert declared.is_local("172.17.0.9")
    undeclared = state.Locality(configured(deployment, tmp_path, TEAMUP_HTTPS_LOCAL_PEERS=None))
    assert not undeclared.known
    assert ipaddress.ip_address(mine)


def test_only_sign_in_lines_for_the_advertised_origin_are_evidence(
    deployment, tmp_path, monkeypatch
):
    own_address(monkeypatch)
    config = configured(
        deployment, tmp_path,
        TEAMUP_HTTPS_BIND="192.0.2.10", TEAMUP_HTTPS_PORT=8443, TEAMUP_HTTPS_PUBLIC_PORT=443,
    )
    name = f"{HOST}:443"
    counted = [
        log_line(OUTSIDE, 110.0, name),
        log_line(OUTSIDE, 120, HOST),
        log_line("2001:db8::1", 130.5, name.upper()),
        log_line(OUTSIDE, 400.0, name),
    ]
    local = [log_line("127.0.0.1", 140.0, name), log_line("203.0.113.50", 150.0, name)]
    ignored = [
        log_line(OUTSIDE, 100.0, name),
        log_line(OUTSIDE, 99.0, name),
        log_line(OUTSIDE, 400.0 + state.CLOCK_SLACK + 1, name),
        log_line(OUTSIDE, 160.0, f"{HOST}:8443"),
        log_line(OUTSIDE, 160.0, f"{HOST}:notaport"),
        log_line(OUTSIDE, 160.0, f"{HOST}:"),
        log_line(OUTSIDE, 160.0, f"{HOST}:{'4' * 5000}"),
        log_line(OUTSIDE, 160.0, "other.test:443"),
        log_line(OUTSIDE, 160.0, "[2001:db8::1]"),
        log_line(OUTSIDE, 160.0, "[2001:db8::1]:443"),
        log_line(OUTSIDE, 160.0, f"[{HOST}]:443"),
        log_line(OUTSIDE, 160.0, f"{HOST}:443:443"),
        log_line(OUTSIDE, 160.0, f"{HOST}:-443"),
        log_line(OUTSIDE, 160.0, f"{HOST}:\u0664\u0664\u0663"),
        log_line(OUTSIDE, 160.0, name, status=10**400),
        log_line(OUTSIDE, 160.0, name, status="200"),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "-" + "9" * 400),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "1e999"),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "-Infinity"),
        log_line(OUTSIDE, 160.0, name, status=401),
        log_line(OUTSIDE, 160.0, name, method="GET"),
        log_line(OUTSIDE, 160.0, name, uri="/v1/auth/login?next=1"),
        log_line(OUTSIDE, 160.0, name, uri="/v1/version"),
        log_line(OUTSIDE, "soon", name),
        log_line(OUTSIDE, True, name),
        log_line(OUTSIDE, 160.0, 443),
        log_line(7, 160.0, name),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "NaN"),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "Infinity"),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "1e300"),
        log_line(OUTSIDE, 160.0, name).replace("160.0", "9" * 400),
        "[" * 100_000 + "\n",
        "[1, 2]\n",
        "null\n",
        "not json\n",
        "\n",
        log_line(OUTSIDE, 170.0, name)[:40],
    ]
    log = config.state_dir / state.LOG_NAME
    log.write_bytes("".join(ignored[:6] + counted + local + ignored[6:]).encode())

    found = state.read_evidence(config, 100.0, 400.0, state.Locality(config))

    assert found == (
        [(110.0, OUTSIDE), (120.0, OUTSIDE), (130.5, "2001:db8::1"), (400.0, OUTSIDE)], 2,
    )
    log.unlink()
    assert state.read_evidence(config, 100.0, 400.0, state.Locality(config)) == ([], 0)


@symlinks
def test_a_linked_log_is_read_under_the_current_and_rolled_names_when_its_target_is_a_regular_file(
    deployment, tmp_path, monkeypatch
):
    own_address(monkeypatch)
    config = configured(deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10")
    name = f"{HOST}:{config.public_port}"
    directory = config.state_dir
    current = directory / state.LOG_NAME
    elsewhere = tmp_path / "logs"
    elsewhere.mkdir()

    def target(file_name, *lines):
        (elsewhere / file_name).write_bytes("".join(lines).encode())
        return elsewhere / file_name

    def rolled(day):
        return directory / f"sign-ins-2026-12-{day:02}T00-00-00.000-size.log"

    def read():
        return state.read_evidence(config, 100.0, 400.0, state.Locality(config))

    # Only a regular file is read. A pipe would block the check while it holds the
    # lock, and a device would never end. Each read runs in a thread so that a
    # blocked one fails this test and not the whole run.
    def read_promptly():
        result = []
        reader = threading.Thread(target=lambda: result.append(read()), daemon=True)
        reader.start()
        reader.join(10)
        assert not reader.is_alive(), "reading the sign-in log did not return"
        return result[0]

    # A linked current log, and what Caddy makes of it: a roll renames the link itself
    # to a rolled name and starts a new regular sign-ins.log beside it.
    current.symlink_to(target("first.log", log_line(OUTSIDE, 110.0, name)))
    assert read() == ([(110.0, OUTSIDE)], 0)
    current.rename(rolled(2))
    assert rolled(2).is_symlink()
    current.write_bytes(log_line("127.0.0.1", 130.0, name).encode())
    assert read() == ([(110.0, OUTSIDE)], 1)
    report, data = command.assess(
        config, {"baseline_at": 100.0}, local_stages(), "leaf", 400.0
    )
    assert report["stages"]["external"]["result"] == "verified"
    assert data["verified_at"] == 110.0

    # A linked rolled log is evidence under the same rules as any other log: only lines
    # inside the window count, and only the two newest rolled names are read.
    rolled(3).symlink_to(
        target(
            "second.log",
            log_line(OUTSIDE, 100.0, name),
            log_line("2001:db8::1", 120.0, name),
            log_line(OUTSIDE, 400.0 + state.CLOCK_SLACK + 1, name),
        )
    )
    rolled(1).symlink_to(target("oldest.log", log_line(OUTSIDE, 105.0, name)))
    assert read() == ([(110.0, OUTSIDE), (120.0, "2001:db8::1")], 1)
    assert state.read_evidence(config, 110.0, 400.0, state.Locality(config)) == (
        [(120.0, "2001:db8::1")], 1,
    )
    rolled(4).write_bytes(log_line(OUTSIDE, 140.0, name).encode())
    assert read() == ([(120.0, "2001:db8::1"), (140.0, OUTSIDE)], 1)
    for day in (1, 3, 4):
        rolled(day).unlink()

    # Under a rolled name, anything but a regular file behind the link is no log. It
    # is passed over without waiting, and the logs beside it are still read.
    pipe = elsewhere / "pipe"
    os.mkfifo(pipe)
    newest = rolled(9)
    expected = ([(110.0, OUTSIDE)], 1)
    newest.symlink_to(pipe)
    assert read_promptly() == expected, "a rolled link to a pipe"
    newest.unlink()
    newest.symlink_to("/dev/zero")
    assert read_promptly() == expected, "a rolled link to a device"
    newest.unlink()
    newest.symlink_to(elsewhere, target_is_directory=True)
    assert read_promptly() == expected, "a rolled link to a directory"
    newest.unlink()
    newest.symlink_to(elsewhere / "absent.log")
    assert read_promptly() == expected, "a rolled link to nothing"
    newest.unlink()
    os.mkfifo(newest)
    assert read_promptly() == expected, "a pipe as a rolled log"
    newest.unlink()
    rolled(2).unlink()

    # The same holds under the current name.
    current.unlink()
    current.symlink_to(elsewhere / "absent.log")
    assert read_promptly() == ([], 0), "a link to nothing"
    current.unlink()
    current.symlink_to(elsewhere, target_is_directory=True)
    assert read_promptly() == ([], 0), "a link to a directory"
    current.unlink()
    os.mkfifo(current)
    assert read_promptly() == ([], 0), "a pipe as the log"
    current.unlink()
    current.symlink_to(pipe)
    assert read_promptly() == ([], 0), "a link to a pipe"
    current.unlink()
    current.symlink_to("/dev/zero")
    assert read_promptly() == ([], 0), "a link to a device"


@descriptors
def test_a_log_name_that_is_a_directory_leaves_no_descriptor_open_and_no_open_takes_a_terminal(
    deployment, tmp_path, monkeypatch
):
    own_address(monkeypatch)
    config = configured(deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10")
    name = f"{HOST}:{config.public_port}"
    directory = config.state_dir
    (directory / state.LOG_NAME).mkdir()
    rolled = directory / "sign-ins-2026-12-01T00-00-00.000-size.log"
    rolled.write_bytes(log_line(OUTSIDE, 110.0, name).encode())
    locality = state.Locality(config)
    flags = []
    real_open = os.open

    def recording_open(path, flag, *args, **kwargs):
        flags.append(flag)
        return real_open(path, flag, *args, **kwargs)

    def open_descriptors():
        return len(os.listdir("/dev/fd"))

    before = open_descriptors()
    monkeypatch.setattr(os, "open", recording_open)
    for _ in range(50):
        # The directory is opened and then found not to be a regular file.
        assert state.read_evidence(config, 100.0, 400.0, locality) == ([(110.0, OUTSIDE)], 0)
    monkeypatch.undo()

    assert open_descriptors() == before
    # Two opens a read: the rolled file and the directory under the current name. A
    # terminal behind a link must not become the controlling terminal, and no open waits.
    assert len(flags) == 100
    assert all(flag & os.O_NOCTTY and flag & os.O_NONBLOCK for flag in flags)


def test_sign_ins_in_rolled_logs_count_and_other_files_do_not(deployment, tmp_path, monkeypatch):
    own_address(monkeypatch)
    config = configured(deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10")
    name = f"{HOST}:{config.public_port}"
    directory = config.state_dir

    def write(file_name, *lines):
        (directory / file_name).write_bytes("".join(lines).encode())

    # Caddy v2.11.9 renames a full log to sign-ins-<UTC time>-size.log and keeps two.
    write("sign-ins-2026-12-01T00-00-00.000-size.log", log_line(OUTSIDE, 105.0, name))
    write("sign-ins-2026-12-02T00-00-00.000-size.log", log_line(OUTSIDE, 110.0, name))
    write(
        "sign-ins-2026-12-03T00-00-00.000-size.log",
        log_line("2001:db8::1", 120.0, name), log_line("127.0.0.1", 125.0, name),
    )
    write(state.LOG_NAME, log_line(OUTSIDE, 130.0, name))
    # Not the proxy's files: another name, a compressed roll, a directory, the state file.
    write("sign-ins.log.bak", log_line(OUTSIDE, 140.0, name))
    write("other-2026-12-03.log", log_line(OUTSIDE, 141.0, name))
    write("sign-ins-2026-12-04T00-00-00.000-size.log.gz", log_line(OUTSIDE, 142.0, name))
    (directory / "sign-ins-2026-12-05.log").mkdir()
    write(state.STATE_NAME, log_line(OUTSIDE, 143.0, name))

    found = state.read_evidence(config, 100.0, 400.0, state.Locality(config))

    # The oldest roll is past the two that are kept, so it is not read.
    assert found == ([(110.0, OUTSIDE), (120.0, "2001:db8::1"), (130.0, OUTSIDE)], 1)

    # A sign-in that rolled away before the check still verifies.
    (directory / state.LOG_NAME).unlink()
    report, data = command.assess(
        config, {"baseline_at": 100.0}, local_stages(), "leaf", 400.0
    )
    assert report["stages"]["external"]["result"] == "verified"
    assert data["verified_at"] == 120.0


def test_the_outside_sign_in_is_judged_from_the_prior_state_and_the_log(
    deployment, tmp_path, monkeypatch
):
    mine = own_address(monkeypatch)
    config = configured(deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10")
    name = f"{HOST}:{config.public_port}"
    log = config.state_dir / state.LOG_NAME

    def add(peer, when):
        with log.open("ab") as handle:
            handle.write(log_line(peer, when, name).encode())

    def external(report):
        return report["stages"]["external"]

    # A check with the listener down sets no baseline, so nothing can count yet.
    add(OUTSIDE, 900.0)
    report, data = command.assess(config, {}, local_stages("listener_unreachable"), None, 950.0)
    assert data["baseline_at"] is None
    assert external(report) == command._pending("no_sign_in")
    assert report["ready"] == {"local": False, "external": False}

    # The first check with the listener up is the baseline. Older lines never count.
    report, data = command.assess(config, data, local_stages(), "leaf-1", 1000.0)
    assert (data["baseline_at"], data["leaf_since"]) == (1000.0, 1000.0)
    assert external(report) == command._pending("no_sign_in")
    assert report["ready"] == {"local": True, "external": False}

    add(mine, 1010.0)
    add("127.0.0.1", 1011.0)
    report, data = command.assess(config, data, local_stages(), "leaf-1", 1020.0)
    assert external(report) == command._pending("local_only", 2)

    add(OUTSIDE, 1030.0)
    report, data = command.assess(config, data, local_stages(), "leaf-1", 1040.0)
    assert external(report) == {
        "result": "verified", "reason": None, "local_sign_ins": 2,
        "verified_at": "1970-01-01T00:17:10Z", "certificate_current": True,
    }
    assert report["ready"] == {"local": True, "external": True}
    assert (data["verified_at"], data["verified_peer"]) == (1030.0, OUTSIDE)
    assert OUTSIDE not in json.dumps(report)
    assert state._report(report)
    verified = data

    # It survives a rolled log, and a new certificate marks it as older.
    log.unlink()
    report, data = command.assess(config, verified, local_stages(), "leaf-2", 1050.0)
    assert external(report)["result"] == "verified"
    assert external(report)["certificate_current"] is False
    add(OUTSIDE, 1060.0)
    report, data = command.assess(config, data, local_stages(), "leaf-2", 1070.0)
    assert external(report)["certificate_current"] is True
    log.unlink()

    # It is tested again on every check: the peer turns out to be this host's.
    declared = configured(
        deployment, tmp_path,
        TEAMUP_HTTPS_BIND="192.0.2.10", TEAMUP_HTTPS_LOCAL_PEERS="198.51.100.0/24",
    )
    report, data = command.assess(declared, verified, local_stages(), "leaf-1", 1080.0)
    assert external(report) == command._pending("no_sign_in")
    assert (data["verified_at"], data["verified_peer"]) == (None, None)

    # A loopback bind is never verified, whatever was stored or logged.
    loopback = configured(
        deployment, tmp_path, TEAMUP_HTTPS_BIND="127.0.0.1", TEAMUP_HTTPS_LOCAL_PEERS=None
    )
    add(OUTSIDE, 1085.0)
    report, data = command.assess(loopback, verified, local_stages(), "leaf-1", 1090.0)
    assert external(report) == command._pending("loopback_bind")
    assert data["verified_peer"] is None
    log.unlink()

    # A verification dated after the check is not believed.
    report, _ = command.assess(config, verified, local_stages(), "leaf-1", 100.0)
    assert external(report)["result"] == "pending"

    # A host that can bind any address cannot judge locality without declared networks.
    monkeypatch.setattr(state, "_can_bind", lambda address: True)
    add(OUTSIDE, 1100.0)
    report, _ = command.assess(config, verified, local_stages(), "leaf-1", 1110.0)
    assert external(report) == command._pending("locality_unknown")


def test_a_stored_state_is_used_only_when_whole_and_for_this_configuration(
    deployment, tmp_path, monkeypatch
):
    own_address(monkeypatch)
    config = configured(
        deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10", TEAMUP_HTTPS_PUBLIC_PORT=443
    )
    (config.state_dir / state.LOG_NAME).write_bytes(log_line(OUTSIDE, 1030.0, HOST).encode())
    prior = {"baseline_at": 1000.0, "leaf_sha256": "leaf", "leaf_since": 1000.0}
    _, data = command.assess(config, prior, local_stages(), "leaf", 1040.0)
    path = config.state_dir / state.STATE_NAME

    def save(document):
        path.write_text(json.dumps(document))

    save(data)
    assert state.load(config) == data
    report, stored_at = command.run_status(config)
    assert (report, stored_at) == (data["report"], 1040.0)
    text = command.render(report, config, stored_at, now=lambda: 1040.0 + 7200)
    assert text.startswith(
        "TeamUp HTTPS ingress: STORED RESULT from 2 hours ago (1970-01-01T00:17:20Z)\n"
        "Nothing was probed now. Run check for the current state.\n"
    )
    assert f"Address to share:   https://{HOST}\n" in text
    assert "The forward from public port 443 to this port is not checked." in text
    assert "Outside sign-in:    VERIFIED. Last seen at 1970-01-01T00:17:10Z" in text
    assert "Result: READY. Local checks pass and an outside sign-in was seen." in text
    assert OUTSIDE not in text

    other = configured(
        deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10", TEAMUP_HTTPS_PUBLIC_PORT=8443
    )
    assert state.load(other) is None
    absent, stored_at = command.run_status(other)
    assert stored_at is None and absent["checked_at"] is None
    assert command._exit_code(absent, False) == 4
    assert "no check has run for this configuration" in command.render(absent, other)

    damaged = [
        {"schema_version": 1},
        {"report": {}},
        {"report": None},
        {"checked_at": None},
        {"checked_at": True},
        {"baseline_at": "yesterday"},
        {"verified_at": float("nan")},
        {"verified_at": float("inf")},
        {"verified_at": 1e300},
        {"verified_at": 10**400},
        {"checked_at": 10**400},
        {"verified_at": None},
        {"verified_peer": None},
        {"verified_peer": 7},
        {"leaf_sha256": 7},
    ]
    for change in damaged:
        save(data | change)
        assert state.load(config) is None, change
    for text in ("", "not json", "[]", "null", "[" * 100_000):
        path.write_text(text)
        assert state.load(config) is None, text[:20]
    path.unlink()
    assert state.load(config) is None


def test_no_single_changed_value_in_a_stored_report_reaches_the_renderer(
    deployment, tmp_path, monkeypatch
):
    def paths(value, prefix=()):
        yield prefix
        if isinstance(value, dict):
            for key, item in value.items():
                yield from paths(item, (*prefix, key))

    def changed(document, where, replacement):
        copy = json.loads(json.dumps(document))
        parent = copy
        for key in where[:-1]:
            parent = parent[key]
        if replacement is DELETED:
            del parent[where[-1]]
        else:
            parent[where[-1]] = replacement
        return copy

    DELETED = object()
    own_address(monkeypatch)
    config = configured(
        deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10", TEAMUP_HTTPS_PUBLIC_PORT=443
    )
    (config.state_dir / state.LOG_NAME).write_bytes(log_line(OUTSIDE, 1030.0, HOST).encode())
    failing = local_stages() | {
        "certificate": {"result": "failed", "code": "key_unusable", "path": "/etc/x.key"}
    }
    tried = refused = 0
    for stages in (local_stages(), failing):
        report, _ = command.assess(config, {"baseline_at": 1000.0}, stages, "leaf", 1040.0)
        assert state._report(report)
        for where in paths(report):
            if not where:
                continue
            for replacement in (DELETED, None, {}, [], "x", 5, True, 1.5):
                candidate = changed(report, where, replacement)
                tried += 1
                if not state._report(candidate):
                    refused += 1
                    continue
                command.render(candidate, config, 1040.0)
                json.dumps(candidate)
                assert command._exit_code(candidate, True) in (0, 1, 3)
    assert tried > 500 and refused > tried // 2


HOSTILE = (
    None, True, False, 0, -1, 7, 200, 2**40, 10**400, -(10**400), 1.5, 1e308, -1e308,
    float("nan"), float("inf"), float("-inf"), "", "x", "x" * 10_000, "9" * 5000,
    f"{HOST}:{'9' * 5000}", "[::1]:443", ":", "::", "\x00", "\ud800", [], [[]], {}, {"a": {}},
)


def _paths(value, prefix=()):
    if prefix:
        yield prefix
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _paths(item, (*prefix, key))


def _with(document, where, replacement):
    copy = json.loads(json.dumps(document))
    parent = copy
    for key in where[:-1]:
        parent = parent[key]
    parent[where[-1]] = replacement
    return copy


def test_no_value_in_the_log_or_the_state_file_makes_check_or_status_fail(
    deployment, tmp_path, monkeypatch
):
    """Anyone who can reach the port writes log lines; nothing in them may end a check."""
    own_address(monkeypatch)
    config = configured(deployment, tmp_path, TEAMUP_HTTPS_BIND="192.0.2.10")
    name = f"{HOST}:{config.public_port}"
    log = config.state_dir / state.LOG_NAME
    stored = config.state_dir / state.STATE_NAME
    good = json.loads(log_line(OUTSIDE, 1030.0, name))

    lines = [
        json.dumps(_with(good, where, value))
        for where in _paths(good)
        for value in HOSTILE
    ]
    lines += [json.dumps(value) for value in HOSTILE]
    raw = [line.encode("utf-8", "surrogatepass") for line in lines]
    raw += [b"\xff\xfe\x00", b"\x00" * 64, b"{" * 50_000, b"[" * 50_000, b'{"ts":' + b"9" * 5000]
    log.write_bytes(b"\n".join(raw) + b"\r\n\n")
    locality = state.Locality(config)

    outside, local = state.read_evidence(config, 1000.0, 1040.0, locality)

    assert len(raw) > 200
    # Only a line that is still a whole sign-in for this origin is counted.
    assert all(when == 1030.0 or peer != OUTSIDE for when, peer in outside)
    assert len(outside) + local < len(raw) // 4
    report, data = command.assess(config, {"baseline_at": 1000.0}, local_stages(), "leaf", 1040.0)
    assert state._report(report)
    command.render(report, config)

    # The same values in every place of a stored state: it is used whole or not at all.
    log.write_bytes(log_line(OUTSIDE, 1030.0, name).encode())
    _, data = command.assess(config, {"baseline_at": 1000.0}, local_stages(), "leaf", 1040.0)
    assert data["verified_peer"] == OUTSIDE
    used = 0
    for where in _paths(data):
        for value in HOSTILE:
            document = _with(data, where, value)
            stored.write_bytes(json.dumps(document).encode("utf-8", "surrogatepass"))
            loaded = state.load(config)
            report, stored_at = command.run_status(config)
            command.render(report, config, stored_at)
            assert command._exit_code(report, True) in (0, 1, 3, 4)
            json.dumps(report)
            if loaded is not None:
                used += 1
                again, _ = command.assess(config, loaded, local_stages(), "leaf", 1050.0)
                command.render(again, config)
    assert used < len(HOSTILE) * 12
    for junk in (b"\xff\xfe", b"\x00", b"9" * 5000, b"[" * 50_000, b'{"report":' * 20_000):
        stored.write_bytes(junk)
        assert state.load(config) is None
        assert command.run_status(config)[1] is None


def test_a_state_directory_that_cannot_be_used_ends_without_a_traceback(
    deployment, capsys, monkeypatch
):
    def unusable(config):
        raise PermissionError(13, "Permission denied")

    for verb, name in (("check", "run_check"), ("status", "run_status")):
        monkeypatch.setattr(command, name, unusable)
        code, out, err = deployment.run(capsys, verb=verb)
        assert (code, out) == (1, ""), verb
        assert err == (
            "state_unusable: the state directory could not be read or written "
            "(Permission denied). Nothing was stored.\n"
        ), verb


@pytest.mark.parametrize("option", ["--json", "--require-external"])
def test_reset_takes_no_report_options(option, capsys):
    with pytest.raises(SystemExit) as refused:
        command.parse(["reset", option])
    assert refused.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
    plain = command.parse(["reset"])
    assert (plain.json, plain.require_external) == (False, False)


def test_exit_codes_follow_the_report():
    def report(local, external, checked="2026-01-01T00:00:00Z"):
        return {"checked_at": checked, "ready": {"local": local, "external": external}}

    assert command._exit_code(report(True, True), True) == 0
    assert command._exit_code(report(True, False), False) == 0
    assert command._exit_code(report(True, False), True) == 3
    assert command._exit_code(report(False, False), True) == 1
    assert command._exit_code(report(False, False), False) == 1
    assert command._exit_code(report(False, False, checked=None), True) == 4

