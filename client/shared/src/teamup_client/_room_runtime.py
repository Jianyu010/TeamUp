"""Run a configured room for the lifetime of the desktop's private pipe."""

import asyncio
import hashlib
import json
import os
import secrets
import sys
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

from ._console import serve_console
from ._daemon import handle
from ._local import listen, lock_endpoint, private_directory
from ._room_backend import RoomBackend
from .ipc import profile_binding


def _binding(directory):
    path = directory / "agent.json"
    if not path.exists():
        with NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
            json.dump(
                {
                    "binding_key": secrets.token_urlsafe(32),
                    "socket_path": str(directory / "client.sock"),
                },
                stream,
            )
        try:
            os.link(stream.name, path)
        finally:
            os.unlink(stream.name)
    return profile_binding(str(path))


async def serve_room(mailbox, request):
    namespace = json.dumps(
        [request["provider"], request["values"]["workspace"], mailbox.room]
    )
    identity = hashlib.sha256(
        json.dumps([request["installation"], mailbox.scope]).encode()
    ).hexdigest()[:24]
    directory = Path.home() / ".teamup" / "p" / identity
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(directory)
    socket = directory / "client.sock"
    with lock_endpoint(socket, remove_stale_socket=True):
        _, key = _binding(directory)
        backend = RoomBackend(mailbox, key, directory, request["name"], namespace)
        try:
            async with (
                listen(socket, partial(handle, coordinator=backend)),
                serve_console(None, projection=backend.view) as url,
            ):
                print(
                    json.dumps(
                        {"endpoint": url, "profile": str(directory / "agent.json")}
                    ),
                    flush=True,
                )
                await asyncio.to_thread(sys.stdin.buffer.read, 1)
        finally:
            await backend.shutdown()
