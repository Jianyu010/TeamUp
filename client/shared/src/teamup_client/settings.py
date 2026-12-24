"""Private single-request desktop helper. Configuration comes from the host over stdin."""

import asyncio
import json
import os
import socket
import sqlite3
import stat
import sys
from pathlib import Path

import httpx

from . import _server_settings
from ._config import ConfigError, private_socket_directory
from ._connection import TransportError
from .communication import ProviderError

FORMS = _server_settings.FORMS


def validate(form: dict, values: dict) -> None:
    fields = {f["id"]: f for f in form["fields"]}
    if not isinstance(values, dict) or not values.keys() <= fields.keys():
        raise ProviderError("invalid_configuration")
    for key, field in fields.items():
        value = values.get(key, "")
        if (
            not isinstance(value, str)
            or len(value) > 4096
            or "\0" in value
            or (not field.get("optional") and not value.strip())
        ):
            raise ProviderError("invalid_configuration")


async def handle(request: dict, ssh_program: Path) -> dict:
    op = request["op"]
    if op == "describe":
        return {"providers": FORMS}
    kind = request["provider"]
    form = next((row for row in FORMS if row["id"] == kind), None)
    if not form:
        raise ProviderError("invalid_provider")
    values = request["values"]
    validate(form, values)
    if op in ("test", "create"):
        path = Path(request["config"]).expanduser() if op == "create" else None
        await _server_settings.prepare(kind, values, ssh_program, path)
        return {"state": "ready"}
    if op == "setup":
        # First run (#571): publish the original profile. The checks that need
        # no network come first, so a refusal never costs a probe.
        path = Path(request["config"]).expanduser()
        if not path.is_absolute():
            raise ProviderError("invalid_configuration")
        if os.path.lexists(path):
            raise ProviderError("profile_exists")
        _check_socket_directory(private_socket_directory(path))
        try:
            await _server_settings.prepare(kind, values, ssh_program, path, original=True)
        except FileExistsError:
            raise ProviderError("profile_exists") from None
        return {"state": "ready"}
    raise ProviderError("invalid_request")


def _check_socket_directory(directory: Path) -> None:
    """Refuse a leftover socket directory that is not private or still serves a Client."""
    try:
        entry = directory.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(entry.st_mode) or (
        sys.platform != "win32" and (entry.st_uid != os.getuid() or entry.st_mode & 0o077)
    ):
        raise ProviderError("invalid_configuration")
    if not hasattr(socket, "AF_UNIX"):
        return
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(directory / "client.sock"))
        except OSError:
            return
    raise ProviderError("client_running")


def main():
    os.umask(0o077)
    try:
        raw = sys.stdin.buffer.readline(65537)
        if len(raw) > 65536:
            raise ValueError
        result = asyncio.run(handle(json.loads(raw), Path(sys.argv[1])))
    except (TransportError, ProviderError) as exc:
        result = {"error": exc.code}
    except (ConfigError, ValueError, KeyError, TypeError):
        result = {"error": "invalid_configuration"}
    except (httpx.HTTPError, OSError, sqlite3.Error, ImportError):
        result = {"error": "unavailable"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
