"""The single ingress env file: parsing and validation.

Contract: docs/modules/https-ingress-readiness.md ("Configuration").
"""

import ipaddress
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

NAMES = (
    "TEAMUP_HTTPS_HOST",
    "TEAMUP_HTTPS_PORT",
    "TEAMUP_HTTPS_PUBLIC_PORT",
    "TEAMUP_HTTPS_BIND",
    "TEAMUP_TLS_CERT",
    "TEAMUP_TLS_KEY",
    "TEAMUP_UPSTREAM_PORT",
    "TEAMUP_HTTPS_TRUST",
    "TEAMUP_TLS_CA",
    "TEAMUP_HTTPS_STATE_DIR",
    "TEAMUP_HTTPS_LOCAL_PEERS",
)
_PREFIXES = ("TEAMUP_HTTPS_", "TEAMUP_TLS_")
_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)")
_VALUE = re.compile(r"[A-Za-z0-9._\-:/,@+%]+")
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class ConfigError(Exception):
    def __init__(self, message: str, code: str = "config_invalid"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    public_port: int
    bind: str
    cert: Path
    key: Path
    upstream_port: int
    trust: str
    ca: Path | None
    state_dir: Path | None
    local_peers: tuple

    @property
    def origin(self) -> str:
        suffix = "" if self.public_port == 443 else f":{self.public_port}"
        return f"https://{self.host}{suffix}"

    @property
    def loopback_only(self) -> bool:
        return ipaddress.ip_address(self.bind).is_loopback


def read_env_file(path: Path) -> dict[str, str]:
    try:
        raw = path.read_bytes()
    except OSError:
        raise ConfigError("The env file cannot be read.") from None
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ConfigError("The env file starts with a byte-order mark. Save it without one.")
    if b"\r" in raw:
        raise ConfigError("The env file has Windows line endings. Use LF line endings.")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise ConfigError("The env file contains non-ASCII bytes.") from None
    values: dict[str, str] = {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line or line.startswith("#"):
            continue
        match = _LINE.fullmatch(line)
        if match is None:
            raise ConfigError(f"Line {number} is not NAME=value.")
        name, value = match.groups()
        if name in values:
            raise ConfigError(f"Line {number} sets {name} a second time.")
        if name.startswith(_PREFIXES) and name not in NAMES:
            raise ConfigError(f"Line {number} sets {name}, which this command does not know.")
        values[name] = value
    return {name: value for name, value in values.items() if name in NAMES}


def from_environment(environ) -> dict[str, str]:
    for name in environ:
        if name.startswith(_PREFIXES) and name not in NAMES:
            raise ConfigError(f"The environment sets {name}, which this command does not know.")
    return {name: environ[name] for name in NAMES if name in environ}


def _port(values, name, default=None) -> int:
    if name not in values:
        if default is None:
            raise ConfigError(f"{name} is required.")
        return default
    value = values[name]
    # The length is checked first: int() refuses very long digit strings.
    if (
        not value.isascii()
        or not value.isdigit()
        or len(value) > 5
        or not 1 <= int(value) <= 65535
    ):
        raise ConfigError(f"{name} must be a port number from 1 to 65535.")
    return int(value)


def _path(values, name) -> Path:
    if name not in values:
        raise ConfigError(f"{name} is required.")
    path = Path(values[name])
    if not path.is_absolute():
        raise ConfigError(f"{name} must be an absolute path.")
    return path


def _host(values) -> str:
    if "TEAMUP_HTTPS_HOST" not in values:
        raise ConfigError("TEAMUP_HTTPS_HOST is required.")
    host = values["TEAMUP_HTTPS_HOST"].lower()
    labels = host.split(".")
    if (
        len(host) > 253
        or not all(_LABEL.fullmatch(label) for label in labels)
        or labels[-1].isdigit()
    ):
        raise ConfigError("TEAMUP_HTTPS_HOST must be a DNS name, not an IP address.")
    return host


def _bind(values) -> str:
    value = values.get("TEAMUP_HTTPS_BIND", "127.0.0.1")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ConfigError("TEAMUP_HTTPS_BIND must be exactly one IP address.") from None
    if address.is_unspecified:
        raise ConfigError("TEAMUP_HTTPS_BIND must name one interface address, not all interfaces.")
    return str(address)


def _state_dir(values) -> Path | None:
    if "TEAMUP_HTTPS_STATE_DIR" not in values:
        return None
    path = _path(values, "TEAMUP_HTTPS_STATE_DIR")
    try:
        info = os.lstat(path)
    except OSError:
        raise ConfigError(
            "TEAMUP_HTTPS_STATE_DIR does not exist. Create the directory first.",
            "state_dir_unsafe",
        ) from None
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError(
            "TEAMUP_HTTPS_STATE_DIR must be a real directory, not a link or a file.",
            "state_dir_unsafe",
        )
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ConfigError(
            "TEAMUP_HTTPS_STATE_DIR must be owned by the account running this command "
            "and writable by nobody else.",
            "state_dir_unsafe",
        )
    if info.st_mode & 0o700 != 0o700:
        raise ConfigError(
            "TEAMUP_HTTPS_STATE_DIR must be readable, writable and searchable by its owner.",
            "state_dir_unsafe",
        )
    return path


def build(values: dict[str, str]) -> Config:
    for name, value in values.items():
        if value == "":
            raise ConfigError(f"{name} is set but empty. Remove the line or give it a value.")
        if not _VALUE.fullmatch(value):
            raise ConfigError(
                f"{name} contains a character that is not allowed. Use only letters, "
                "digits and . _ - : / , @ + %"
            )
    host = _host(values)
    port = _port(values, "TEAMUP_HTTPS_PORT", 443)
    public_port = _port(values, "TEAMUP_HTTPS_PUBLIC_PORT", port)
    bind = _bind(values)
    cert = _path(values, "TEAMUP_TLS_CERT")
    key = _path(values, "TEAMUP_TLS_KEY")
    upstream_port = _port(values, "TEAMUP_UPSTREAM_PORT")
    trust = values.get("TEAMUP_HTTPS_TRUST")
    if trust not in ("private-ca", "public-ca"):
        raise ConfigError("TEAMUP_HTTPS_TRUST must be private-ca or public-ca.")
    ca = None
    if trust == "private-ca":
        ca = _path(values, "TEAMUP_TLS_CA")
    elif "TEAMUP_TLS_CA" in values:
        raise ConfigError("TEAMUP_TLS_CA is only for private-ca. Remove it for public-ca.")
    peers = []
    for item in values.get("TEAMUP_HTTPS_LOCAL_PEERS", "").split(","):
        if not item:
            if "TEAMUP_HTTPS_LOCAL_PEERS" in values:
                raise ConfigError("TEAMUP_HTTPS_LOCAL_PEERS has an empty entry.")
            continue
        try:
            peers.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise ConfigError(
                "TEAMUP_HTTPS_LOCAL_PEERS must be comma-separated networks such as 10.0.0.0/8."
            ) from None
    state_dir = _state_dir(values)
    return Config(
        host, port, public_port, bind, cert, key, upstream_port, trust, ca,
        state_dir, tuple(peers),
    )


def load(env_file: Path | None, environ) -> Config:
    if env_file is None:
        return build(from_environment(environ))
    values = read_env_file(env_file)
    for name in NAMES:
        if name in environ and environ[name] != values.get(name):
            raise ConfigError(
                f"{name} is also set in this command's environment with a different "
                "value. Caddy would get that value, not the one in the file."
            )
    return build(values)
