"""The readiness command against the real ``deploy/Caddyfile``.

Opt in with ``TEAMUP_CADDY_BIN`` or a ``caddy`` on PATH, like test_https_proxy.py.
Caddy and the command read the same env file here, as an operator's would.
"""

import json
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from _ingress_fixtures import authority, leaf, write_pair
from test_account_pilot import login
from test_https_proxy import (
    CADDY,
    HttpsDeveloper,
    adapt_caddyfile,
    create_account,
    hold_loopback_ports,
    listen_addresses,
)
from test_loop import (
    ROOT,
    private_data_dir,
    process,
    tcp_is_ready,
    wait_for,
    wait_for_start,
)

from scripts.ops.https_ingress import __main__ as command
from scripts.ops.https_ingress import config as configuration
from scripts.ops.https_ingress import state
from tests._env import PROCESS_START_TIMEOUT, minimal_env

pytestmark = [
    pytest.mark.skipif(
        CADDY is None, reason="set TEAMUP_CADDY_BIN or put caddy on PATH to opt in"
    ),
    pytest.mark.skipif(
        sys.platform == "win32", reason="the contract supports Linux and macOS hosts only"
    ),
]

# What deploy/Caddyfile leaves in a sign-in line on the Caddy version under test.
LINE_KEYS = {"level", "ts", "logger", "msg", "request", "status"}
REQUEST_KEYS = {"remote_ip", "method", "host", "uri"}


class Site:
    def __init__(self, root):
        self.root = root
        self.state_dir = root / "state"
        self.state_dir.mkdir(mode=0o700)
        pki = root / "pki"
        pki.mkdir()
        from cryptography.hazmat.primitives import serialization

        self.ca = authority()
        self.ca_path = pki / "teamup-ca.pem"
        self.ca_path.write_bytes(self.ca[1].public_bytes(serialization.Encoding.PEM))
        self.cert, self.key = write_pair(pki, "localhost", leaf(self.ca, names=("localhost",)))
        self.env_file = root / "https.env"
        self.database = private_data_dir(root) / "server.db"

    def write(self, https_port, app_port, **changes):
        values = {
            "TEAMUP_HTTPS_HOST": "localhost",
            "TEAMUP_HTTPS_PORT": https_port,
            "TEAMUP_HTTPS_BIND": "127.0.0.1",
            "TEAMUP_TLS_CERT": self.cert,
            "TEAMUP_TLS_KEY": self.key,
            "TEAMUP_UPSTREAM_PORT": app_port,
            "TEAMUP_HTTPS_TRUST": "private-ca",
            "TEAMUP_TLS_CA": self.ca_path,
            "TEAMUP_HTTPS_STATE_DIR": self.state_dir,
        } | changes
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()))

    @contextmanager
    def caddy(self):
        with (self.root / "caddy.log").open("ab") as output:
            child = subprocess.Popen(
                [CADDY, "run", "--config", str(ROOT / "deploy" / "Caddyfile"),
                 "--adapter", "caddyfile", "--envfile", str(self.env_file)],
                env=minimal_env(
                    {
                        "XDG_DATA_HOME": str(self.root / "caddy-home"),
                        "XDG_CONFIG_HOME": str(self.root / "caddy-home"),
                    }
                ),
                stdout=output,
                stderr=output,
            )
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)

    def server(self, app_port):
        return process(
            "teamup_server.main", "server/src",
            ["--db", self.database, "--port", app_port], self.root / "server.log",
        )

    def check(self, capsys, *arguments, verb="check"):
        capsys.readouterr()
        code = command.main([verb, "--json", "--env-file", str(self.env_file), *arguments])
        return code, json.loads(capsys.readouterr().out)

    def codes(self, capsys):
        code, report = self.check(capsys)
        return code, {name: stage.get("code") for name, stage in report["stages"].items()}


@pytest.fixture
def site():
    directory = None if sys.platform == "win32" else "/tmp"
    with tempfile.TemporaryDirectory(prefix="tu-ingress-", dir=directory) as root:
        yield Site(Path(root))


def adapted(site, **changes):
    values = {
        "TEAMUP_HTTPS_HOST": "localhost",
        "TEAMUP_HTTPS_BIND": "127.0.0.1",
        "TEAMUP_TLS_CERT": str(site.cert),
        "TEAMUP_TLS_KEY": str(site.key),
        "TEAMUP_UPSTREAM_PORT": "8765",
        "TEAMUP_HTTPS_STATE_DIR": str(site.state_dir),
    } | changes
    return adapt_caddyfile({k: v for k, v in values.items() if v is not None})


def test_the_port_defaults_to_443_and_an_empty_port_is_rejected(site):
    default = adapted(site)
    assert default.returncode == 0, default.stderr
    assert listen_addresses(json.loads(default.stdout)) == ["127.0.0.1:443"]

    explicit = adapted(site, TEAMUP_HTTPS_PORT="8443")
    assert listen_addresses(json.loads(explicit.stdout)) == ["127.0.0.1:8443"]

    empty = adapted(site, TEAMUP_HTTPS_PORT="")
    assert empty.returncode != 0, empty.stdout
    assert empty.stderr


def test_todays_variable_set_still_adapts_and_serves_what_it_served_before(site):
    """An upgraded deployment that sets nothing new gets no log and no protocol change."""
    today = adapt_caddyfile(
        {
            "TEAMUP_HTTPS_HOST": "localhost",
            "TEAMUP_HTTPS_PORT": "8443",
            "TEAMUP_TLS_CERT": str(site.cert),
            "TEAMUP_TLS_KEY": str(site.key),
            "TEAMUP_UPSTREAM_PORT": "8765",
        }
    )
    assert today.returncode == 0, today.stderr
    config = json.loads(today.stdout)
    assert set(config) == {"admin", "apps"}
    (server,) = config["apps"]["http"]["servers"].values()
    assert set(server) == {"listen", "routes", "automatic_https", "tls_connection_policies"}
    assert server["listen"] == ["127.0.0.1:8443"]

    opted_in = json.loads(adapted(site, TEAMUP_HTTPS_PORT="8443").stdout)
    (logged,) = opted_in["apps"]["http"]["servers"].values()
    assert opted_in["logging"]["logs"]["log0"]["writer"] == {
        "output": "file",
        "filename": f"{site.state_dir}/sign-ins.log",
        "mode": "0600",
        "roll_size_mb": 1,
        "roll_keep": 2,
        "roll_gzip": False,
    }
    for name in ("protocols", "trusted_proxies", "client_ip_headers"):
        assert name not in logged
    assert logged["listen"] == server["listen"]
    assert logged["tls_connection_policies"] == server["tls_connection_policies"]
    # The opt-in adds only the log and its skip rule in front of the same routes.
    assert json.dumps(server["routes"][0]["handle"][0]["routes"][-2:]) in json.dumps(
        logged["routes"][0]["handle"][0]["routes"][-2:]
    )

    empty = adapted(site, TEAMUP_HTTPS_STATE_DIR="")
    assert empty.returncode != 0, empty.stdout
    assert empty.stderr


def test_a_real_client_sign_in_through_caddy_is_seen_as_local_and_stays_pending(site, capsys):
    with hold_loopback_ports() as (app_reservation, https_reservation):
        app_port = app_reservation.getsockname()[1]
        https_port = https_reservation.getsockname()[1]
        site.write(https_port, app_port)
        app_reservation.close()
        with site.server(app_port) as server:
            https_reservation.close()
            with site.caddy() as proxy:
                wait_for_start(lambda: tcp_is_ready(app_port), server)
                wait_for(lambda: tcp_is_ready(https_port), proxy)

                code, first = site.check(capsys)
                assert code == 0, first
                assert first["origin"] == f"https://localhost:{https_port}"
                assert {s["result"] for n, s in first["stages"].items() if n != "external"} == {
                    "ok"
                }
                assert first["stages"]["route"]["strength"] in ("version", "shape")

                developer = HttpsDeveloper(site.root, "alice", https_port)
                shutil.copy(site.ca_path, developer.config_path.parent / "teamup-ca.pem")
                password = secrets.token_urlsafe(24)
                create_account(site.database, "ingress-alice", password)
                login(developer, "ingress-alice", password)
                assert "account_token" in json.loads(developer.config_path.read_text())

                trusted = ssl.create_default_context(cafile=str(site.ca_path))
                refused = httpx.post(
                    f"https://localhost:{https_port}/v1/auth/login",
                    json={"username": "ingress-alice", "password": "wrong-" + password},
                    verify=trusted,
                    trust_env=False,
                )
                assert refused.status_code == 401

                log = site.state_dir / state.LOG_NAME
                wait_for(lambda: log.exists() and log.read_text().count("\n") >= 2, proxy)
                lines = [json.loads(line) for line in log.read_text().splitlines()]
                for line in lines:
                    assert set(line) == LINE_KEYS, line
                    assert set(line["request"]) == REQUEST_KEYS, line
                    assert line["request"]["uri"] == "/v1/auth/login"
                    assert line["request"]["method"] == "POST"
                assert sorted(line["status"] for line in lines) == [200, 401]
                assert password not in log.read_text()
                assert oct(log.stat().st_mode & 0o777) == "0o600"

                config = configuration.load(site.env_file, {})
                found = state.read_evidence(config, 0, time.time(), state.Locality(config))
                assert found == ([], 1)
                code, after = site.check(capsys, "--require-external")

    assert code == 3
    assert after["stages"]["external"]["result"] == "pending"
    assert after["stages"]["external"]["reason"] == "loopback_bind"
    assert after["stages"]["external"]["local_sign_ins"] == 1


def test_requests_with_a_query_string_are_logged_without_it(site):
    with hold_loopback_ports() as (app_reservation, https_reservation):
        app_port = app_reservation.getsockname()[1]
        https_port = https_reservation.getsockname()[1]
        site.write(https_port, app_port)
        app_reservation.close()
        with site.server(app_port) as server:
            https_reservation.close()
            with site.caddy() as proxy:
                wait_for_start(lambda: tcp_is_ready(app_port), server)
                wait_for(lambda: tcp_is_ready(https_port), proxy)
                trusted = ssl.create_default_context(cafile=str(site.ca_path))
                with httpx.Client(
                    base_url=f"https://localhost:{https_port}", verify=trusted, trust_env=False
                ) as api:
                    api.post(
                        "/v1/auth/login?token=query-secret",
                        json={"username": "nobody", "password": "body-secret"},
                        headers={"Authorization": "Bearer header-secret", "X-Probe": "x-secret"},
                    )
                    api.get("/v1/version")
                    api.get("/v1/auth/login")
                log = site.state_dir / state.LOG_NAME
                wait_for(lambda: log.exists() and log.read_text().count("\n") >= 1, proxy)
                text = log.read_text()

    (line,) = [json.loads(item) for item in text.splitlines()]
    assert line["request"]["uri"] == "/v1/auth/login"
    assert "secret" not in text


def test_real_caddy_failures_are_named(site, capsys):
    with hold_loopback_ports() as (app_reservation, https_reservation):
        app_port = app_reservation.getsockname()[1]
        https_port = https_reservation.getsockname()[1]
        site.write(https_port, app_port)
        app_reservation.close()
        https_reservation.close()

        with site.server(app_port) as server:
            wait_for_start(lambda: tcp_is_ready(app_port), server)
            code, blocked = site.codes(capsys)
            assert code == 1
            assert blocked["backend"] is None
            assert blocked["listener"] == "listener_unreachable"

            with socket.socket() as holder:
                holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                holder.bind(("127.0.0.1", https_port))
                holder.listen(8)
                with site.caddy() as conflicted:
                    assert conflicted.wait(timeout=PROCESS_START_TIMEOUT) != 0
                assert "address already in use" in (site.root / "caddy.log").read_text()

            with site.caddy() as proxy:
                wait_for(lambda: tcp_is_ready(https_port), proxy)
                assert site.codes(capsys)[0] == 0

                renewed = write_pair(site.root / "pki", "renewed", leaf(site.ca, names=("localhost",)))
                site.write(https_port, app_port, TEAMUP_TLS_CERT=renewed[0], TEAMUP_TLS_KEY=renewed[1])
                assert site.codes(capsys)[1]["listener"] == "listener_certificate_differs"
                site.write(https_port, app_port)

        with site.caddy() as proxy:
            wait_for(lambda: tcp_is_ready(https_port), proxy)
            code, down = site.codes(capsys)
            assert code == 1
            assert down["backend"] == "backend_unreachable"
            assert down["listener"] is None
            assert down["route"] is None

            with site.server(app_port + 0) as server:
                wait_for_start(lambda: tcp_is_ready(app_port), server)
                other = socket.socket()
                other.bind(("127.0.0.1", 0))
                site.write(https_port, other.getsockname()[1])
                other.close()
                # The file now names a dead upstream; Caddy still forwards to the live one.
                assert site.codes(capsys)[1]["backend"] == "backend_unreachable"


def test_caddy_pointing_at_a_dead_upstream_is_upstream_unreachable(site, capsys):
    with hold_loopback_ports() as (app_reservation, https_reservation):
        app_port = app_reservation.getsockname()[1]
        https_port = https_reservation.getsockname()[1]
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()
        site.write(https_port, dead_port)
        app_reservation.close()
        https_reservation.close()
        with site.server(app_port) as server, site.caddy() as proxy:
            wait_for_start(lambda: tcp_is_ready(app_port), server)
            wait_for(lambda: tcp_is_ready(https_port), proxy)
            # Caddy started with the dead upstream. The operator then corrects the
            # file but does not restart Caddy.
            site.write(https_port, app_port)
            code, codes = site.codes(capsys)

    assert code == 1
    assert codes["backend"] is None
    assert codes["listener"] is None
    assert codes["route"] == "upstream_unreachable"
