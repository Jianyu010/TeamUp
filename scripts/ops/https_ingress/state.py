"""Sign-in evidence written by the proxy and the state file written by ``check``.

Contract: docs/modules/https-ingress-readiness.md ("Sign-in evidence", "State file").
"""

import hashlib
import ipaddress
import json
import math
import os
import socket
import stat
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
# deploy/Caddyfile keeps this many rolled sign-in logs (roll_keep).
ROLLED_KEPT = 2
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
    # Longer digit strings are no port, and int() refuses very long ones.
    if not port.isascii() or not port.isdigit() or len(port) > 5:
        return False
    return name.lower() == config.host and int(port) == config.public_port


def _log_lines(directory: Path):
    """Lines of the current sign-in log and of the files Caddy rolled it into.

    Caddy renames a full log to ``sign-ins-<time>-size.log`` and keeps two of them. Reading
    them means a sign-in that rolled away before a check still counts. The times in
    the lines decide what is new, so the order of the files does not matter.
    """
    stem, _, suffix = LOG_NAME.rpartition(".")

    def regular(name):
        # Follows a link: Caddy rolls by renaming, so a linked current log becomes a
        # linked rolled name at the first roll. This only chooses the names; whether a
        # name is read is decided again on the opened file in _regular_file_bytes.
        try:
            return stat.S_ISREG(os.stat(directory / name).st_mode)
        except OSError:
            return False

    try:
        rolled = sorted(
            name
            for name in os.listdir(directory)
            if name.startswith(f"{stem}-") and name.endswith(f".{suffix}") and regular(name)
        )
    except OSError:
        return
    # The names carry the time of the roll, so the last ones are the newest. Every name
    # is opened as named, so a link is followed with this account's own permissions.
    # Only the owner of the state directory can put a link there (the directory is
    # refused when anybody else can write to it), so a link reaches nothing that
    # account could not already read.
    for name in (*rolled[-ROLLED_KEPT:], LOG_NAME):
        try:
            yield from _regular_file_bytes(directory / name).split(b"\n")
        except OSError:
            continue


def _regular_file_bytes(path: Path) -> bytes:
    """The content of a regular file, following a link; nothing for anything else.

    A pipe would block the check while it holds the lock and a device might never end,
    so the open does not wait and the opened file itself is the one that is tested. A
    terminal named by a link must not become this process's controlling terminal.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
    descriptor = os.open(path, flags)
    # The descriptor is tested before a file object is made of it: making one of a
    # directory fails, and nothing would then close the descriptor.
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return b""
        with open(descriptor, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(descriptor)


def read_evidence(config: Config, after: float, now: float, locality: Locality):
    """((time, peer) of outside sign-ins, count of local sign-ins) later than ``after``."""
    external, local = [], 0
    for line in _log_lines(config.state_dir):
        try:
            entry = json.loads(line)
            request = entry["request"]
            when = entry["ts"]
            if (
                not _time(when)
                or entry["status"] != 200
                or request["method"] != "POST"
                or request["uri"] != "/v1/auth/login"
            ):
                continue
            host = request["host"]
            peer = request["remote_ip"]
            if not isinstance(host, str) or not isinstance(peer, str):
                continue
        except (ValueError, KeyError, TypeError, RecursionError):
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
    """A plausible time. The range is compared first: no huge integer reaches a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return 0 <= value < 2**40 and math.isfinite(value)


def _text(value) -> bool:
    return isinstance(value, str)


def _integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _keys(value, required: dict, optional: dict | None = None) -> bool:
    """Whether ``value`` is a dict of exactly these keys, each passing its test."""
    optional = optional or {}
    if not isinstance(value, dict) or not set(required) <= set(value) <= set(required) | set(optional):
        return False
    return all((required | optional)[name](item) for name, item in value.items())


def _local_stage(name: str, stage) -> bool:
    if not isinstance(stage, dict):
        return False
    result = stage.get("result")
    extra = {"path": _text} if result == "failed" else {}
    if result == "ok":
        extra = {
            "certificate": {"not_after": _text},
            "backend": {"version": lambda v: v is None or _text(v)},
            "route": {"strength": lambda v: v in ("version", "shape")},
        }.get(name, {})
        required = {"result": _text, "code": lambda v: v is None} | extra
        return _keys(stage, required)
    if result == "failed":
        return _keys(stage, {"result": _text, "code": _text}, extra)
    return result == "skipped" and _keys(stage, {"result": _text, "code": lambda v: v is None})


def _external_stage(stage) -> bool:
    if not _keys(
        stage,
        {
            "result": lambda v: v in ("pending", "verified"),
            "reason": lambda v: v is None or _text(v),
            "local_sign_ins": _integer,
            "verified_at": lambda v: v is None or _text(v),
            "certificate_current": lambda v: v is None or isinstance(v, bool),
        },
    ):
        return False
    verified = stage["result"] == "verified"
    return verified == (stage["verified_at"] is not None) and verified != _text(stage["reason"])


def _report(report) -> bool:
    """Whether a stored report has every value ``status`` reads, in the right shape."""
    if not _keys(
        report,
        {
            "schema_version": _integer,
            "checked_at": _text,
            "origin": _text,
            "public_port": _integer,
            "listen": lambda v: _keys(
                v,
                {
                    "address": _text,
                    "port": _integer,
                    "loopback_only": lambda b: isinstance(b, bool),
                },
            ),
            "trust": lambda v: _keys(
                v,
                {"mode": lambda m: m in ("private-ca", "public-ca")},
                {"ca_file_sha256": _text},
            ),
            "verifier": lambda v: _keys(v, {"python": _text, "openssl": _text}),
            "stages": lambda v: isinstance(v, dict) and set(v) == set(_STAGES),
            "ready": lambda v: _keys(
                v,
                {
                    "local": lambda b: isinstance(b, bool),
                    "external": lambda b: isinstance(b, bool),
                },
            ),
        },
    ):
        return False
    stages = report["stages"]
    return _external_stage(stages["external"]) and all(
        _local_stage(name, stages[name]) for name in _STAGES[:-1]
    )


def load(config: Config) -> dict | None:
    """The stored state for this configuration, or None when there is none to trust."""
    try:
        data = json.loads((config.state_dir / STATE_NAME).read_bytes())
    except (OSError, ValueError, RecursionError):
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
