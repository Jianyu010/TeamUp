"""Sign-in evidence written by the proxy and the state file written by ``check``.

Contract: docs/modules/https-ingress-readiness.md ("Sign-in evidence", "State file").
"""

import hashlib
import ipaddress
import json
import os
import socket
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

from .config import Config

SCHEMA_VERSION = 1
LOG_NAME = "sign-ins.log"
STATE_NAME = "ingress-state.json"
LOCK_NAME = "ingress.lock"
LOCK_WAIT = 10


class StateBusy(Exception):
    pass


def fingerprint(config: Config) -> str:
    identity = [config.origin, config.bind, config.port, config.upstream_port]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _can_bind(address) -> bool:
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.bind((str(address), 0))
    except OSError:
        return False
    return True


def locality_known(config: Config) -> bool:
    """False when the host can bind an address it does not own and no ranges are declared."""
    if config.local_peers:
        return True
    return not _can_bind(ipaddress.ip_address("192.0.2.1"))


def is_local(text, config: Config) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return True
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_loopback or address.is_link_local or address.is_unspecified:
        return True
    if address == ipaddress.ip_address(config.bind):
        return True
    if any(address.version == net.version and address in net for net in config.local_peers):
        return True
    if config.local_peers:
        return False
    return _can_bind(address)


def read_evidence(config: Config, after: float):
    """(times of external sign-ins, count of local sign-ins) later than ``after``."""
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
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        if name.lower() != config.host or when <= after:
            continue
        if is_local(peer, config):
            local += 1
        else:
            external.append(float(when))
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


def load(config: Config) -> dict | None:
    try:
        data = json.loads((config.state_dir / STATE_NAME).read_bytes())
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != SCHEMA_VERSION
        or data.get("fingerprint") != fingerprint(config)
        or not isinstance(data.get("report"), dict)
    ):
        return None
    for name in ("baseline_at", "leaf_since", "verified_at"):
        value = data.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            return None
    return data


def store(config: Config, data: dict) -> None:
    """Call under :func:`locked`."""
    directory: Path = config.state_dir
    temporary = directory / (STATE_NAME + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, directory / STATE_NAME)
    parent = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
