"""Private single-request desktop helper. Configuration comes from the host over stdin."""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

import httpx

from . import _server_settings, chat
from ._config import ConfigError
from ._connection import TransportError
from ._room_runtime import serve_room
from .communication import ProviderError

FORMS = [
    *_server_settings.FORMS,
    *(adapter.SETTINGS for adapter in chat.ADAPTERS.values()),
]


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
        if form["mode"] == "native":
            path = Path(request["config"]).expanduser() if op == "create" else None
            await _server_settings.prepare(kind, values, ssh_program, path)
        else:
            async with chat.configured_chat(kind, values, probe=True):
                pass
        return {"state": "ready"}
    if form["mode"] == "chat" and op == "serve":
        async with chat.configured_chat(
            kind, values, installation=request["installation"]
        ) as mailbox:
            assert mailbox is not None
            await serve_room(mailbox, request)
        return {"state": "closed"}
    raise ProviderError("invalid_request")


def main():
    os.umask(0o077)
    try:
        raw = sys.stdin.buffer.readline(65537)
        if len(raw) > 65536:
            raise ValueError
        result = asyncio.run(handle(json.loads(raw), Path(sys.argv[1])))
    except (TransportError, ProviderError) as exc:
        result = {"error": exc.code}
        if isinstance(exc, ProviderError) and exc.channel:
            result["channel"] = exc.channel
    except (ConfigError, ValueError, KeyError, TypeError):
        result = {"error": "invalid_configuration"}
    except (httpx.HTTPError, OSError, sqlite3.Error, ImportError):
        result = {"error": "unavailable"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
