"""Private single-request desktop helper. Configuration comes from the host over stdin."""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import httpx

from . import _server_settings
from ._config import ConfigError, private_socket_directory
from ._connection import TransportError
from ._local import LocalError, endpoint_in_use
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
    if op == "test" and request.get("first_run"):
        # A first-run test (#571) reports what `setup` would refuse at the
        # profile path. It publishes nothing. `config` alone is not enough:
        # desktops up to v0.4.15 send it to re-save an existing profile (#814).
        _refuse_setup(request["config"])
    if op in ("test", "create"):
        path = Path(request["config"]).expanduser() if op == "create" else None
        await _server_settings.prepare(kind, values, ssh_program, path)
        return {"state": "ready"}
    if op == "setup":
        # First run (#571): publish the original profile. The checks that need
        # no network come first, so a refusal never costs a probe.
        path = _refuse_setup(request["config"])
        try:
            await _server_settings.prepare(kind, values, ssh_program, path, original=True)
        except FileExistsError:
            raise ProviderError("profile_exists") from None
        return {"state": "ready"}
    raise ProviderError("invalid_request")


def _refuse_setup(config: str) -> Path:
    """Refuse what first-run setup cannot publish at ``config``; return the path.

    In order: a path that is not absolute, a profile that exists, a location
    that cannot hold the profile's private sockets, and an earlier Client that
    still holds the lock of the Client socket this profile would name.
    """
    path = Path(config).expanduser()
    if not path.is_absolute():
        raise ProviderError("invalid_configuration")
    if os.path.lexists(path):
        raise ProviderError("profile_exists")
    try:
        running = endpoint_in_use(private_socket_directory(path) / "client.sock")
    except (ConfigError, LocalError, OSError):
        # Too long for a socket path, a colon in the path, or a leftover socket
        # directory or lock file that is not private to this user.
        raise ProviderError("profile_location_unusable") from None
    if running:
        raise ProviderError("client_running")
    return path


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
