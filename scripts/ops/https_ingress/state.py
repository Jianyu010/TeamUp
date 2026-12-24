"""Sign-in evidence written by the proxy and the state file written by ``check``.

Contract: docs/modules/https-ingress-readiness.md ("Sign-in evidence", "State file").
"""

import hashlib
import ipaddress
import json
import math
import os
import socket
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

from .config import Config

SCHEMA_VERSION = 2
LOG_NAME = "sign-ins.log"
STATE_NAME = "ingress-state.json"
LOCK_NAME = "ingress.lock"
LOCK_WAIT = 10
# A log line dated further ahead than this is not believed.
CLOCK_SLACK = 300
_STAGES = ("config", "certificate", "backend", "listener", "route", "external")


class StateBusy(Exception):
    pass


def fingerprint(config: Config) -> str:
    """Everything a stored verification depends on, except the local-network list."""
    ca_sha256 = None
    if config.ca is not None:
        try:
            ca_sha256 = hashlib.sha256(config.ca.read_bytes()).hexdigest()
        except OSError:
            pass
    identity = [
        config.origin, config.bind, config.port, config.upstream_port, config.trust, ca_sha256,
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _can_bind(address) -> bool:
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.bind((str(address), 0))
    except OSError:
        return False
    return True


class Locality:
    """Decides whether a peer address belongs to this host, as the contract defines it."""

    def __init__(self, config: Config):
        self.config = config
        # A host that can bind a documentation address can bind anything, so
        # binding says nothing there and only the declared networks are used.
        self.bind_test = not _can_bind(ipaddress.ip_address("192.0.2.1"))
        self.known = self.bind_test or bool(config.local_peers)

    def is_local(self, text) -> bool:
        try:
            address = ipaddress.ip_address(text)
        except (ValueError, TypeError):
            return True
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_loopback or address.is_link_local or address.is_unspecified:
            return True
        if address == ipaddress.ip_address(self.config.bind):
            return True
        peers = self.config.local_peers
        if any(address.version == net.version and address in net for net in peers):
            return True
        return self.bind_test and _can_bind(address)


def _advertised(host: str, config: Config) -> bool:
    """Whether a logged Host header names the advertised origin: host and public port."""
    name, separator, port = host.rpartition(":")
    if not separator:
        name, port = host, "443"
    if not port.isascii() or not port.isdigit():
        return False
    return name.lower() == config.host and int(port) == config.public_port


def read_evidence(config: Config, after: float, now: float, locality: Locality):
    """((time, peer) of outside sign-ins, count of local sign-ins) later than ``after``."""
    external, local = [], 0
    try:
        lines = (config.state_dir / LOG_NAME).read_bytes().split(b"\n")
    except OSError:
        return external, local
    for line in lines:
        try:
            entry = json.loads(line)
            request = entry["request"]
            when = entry["ts"]
            if (
                isinstance(when, bool)
                or not isinstance(when, (int, float))
                or not math.isfinite(when)
                or entry["status"] != 200
                or request["method"] != "POST"
                or request["uri"] != "/v1/auth/login"
            ):
                continue
            host = request["host"]
            peer = request["remote_ip"]
            if not isinstance(host, str) or not isinstance(peer, str):
                continue
        except (ValueError, KeyError, TypeError):
            continue
        if not _advertised(host, config) or not after < when <= now + CLOCK_SLACK:
            continue
        if locality.is_local(peer):
            local += 1
        else:
            external.append((float(when), peer))
    return external, local


@contextmanager
def locked(config: Config):
    import fcntl  # POSIX only; the command refuses to run on Windows before this

    descriptor = os.open(config.state_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if monotonic() >= deadline:
                    raise StateBusy from None
                sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def _time(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value < 2**40
    )


def _report(report) -> bool:
    """Whether a stored report has the shape ``status`` prints without looking further."""
    if not isinstance(report, dict) or not isinstance(report.get("checked_at"), str):
        return False
    stages, ready = report.get("stages"), report.get("ready")
    if not isinstance(stages, dict) or not isinstance(ready, dict):
        return False
    if set(ready) != {"local", "external"} or not all(isinstance(v, bool) for v in ready.values()):
        return False
    for name in _STAGES:
        stage = stages.get(name)
        if not isinstance(stage, dict) or not isinstance(stage.get("result"), str):
            return False
    for name in ("origin", "listen", "trust", "verifier"):
        if name not in report:
            return False
    return True


def load(config: Config) -> dict | None:
    """The stored state for this configuration, or None when there is none to trust."""
    try:
        data = json.loads((config.state_dir / STATE_NAME).read_bytes())
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != SCHEMA_VERSION
        or data.get("fingerprint") != fingerprint(config)
        or not _report(data.get("report"))
        or not _time(data.get("checked_at"))
    ):
        return None
    for name in ("baseline_at", "leaf_since", "verified_at"):
        if data.get(name) is not None and not _time(data[name]):
            return None
    for name in ("leaf_sha256", "verified_peer"):
        if data.get(name) is not None and not isinstance(data[name], str):
            return None
    if (data.get("verified_at") is None) != (data.get("verified_peer") is None):
        return None
    return data


def store(config: Config, data: dict) -> None:
    """Call under :func:`locked`."""
    directory: Path = config.state_dir
    temporary = directory / (STATE_NAME + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(data, handle, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, directory / STATE_NAME)
    parent = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def reset(config: Config) -> bool:
    """Forget the stored result. Call under :func:`locked`. True when something was removed."""
    removed = False
    for name in (STATE_NAME, STATE_NAME + ".tmp"):
        try:
            os.unlink(config.state_dir / name)
            removed = True
        except FileNotFoundError:
            pass
    return removed
