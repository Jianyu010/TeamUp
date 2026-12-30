"""Owner-only access to the #951 release over the Client's IPC.

A real Client daemon and a temporary Server (``run_with_server``). The release is an owner
action in local Workspace; this file checks the credential boundary, not the procedure, which
``tests/client/shared/src/teamup_client/test_owner_release.py`` covers. Nothing here touches a
real profile, Codex Desktop or a real Server.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

from teamup_client._config import owner_key, read_config
from teamup_client.ipc import ClientError, call
from test_identity_source import run_with_server

# Names proposed on #951; the same block as in test_owner_release.py.
REVIEW, RELEASE = "release_review", "release_chat"
IDENTITY = {
    "harness_instance_id": "codex-sessions",
    "session_key": "00000000-0000-4000-8000-00000000000a",
}


async def answer(socket, key, method, params):
    try:
        return await call(socket, key, method, params)
    except ClientError as error:
        return ("error", error.code, error.message)


async def scenario(developer):
    owner = owner_key(read_config(developer.config_path))
    others = {
        "static binding key": developer.binding_key,
        "enrollment key": developer.enrollment_key,
        "unknown key": "not-a-key" * 4,
    }
    for method, params in ((REVIEW, IDENTITY), (RELEASE, {**IDENTITY, "token": "x" * 43})):
        # Every credential but the owner's is refused; none receives an owner answer.
        for name, key in others.items():
            got = await answer(developer.socket_path, key, method, params)
            assert isinstance(got, tuple) and got[0] == "error", (name, method, got)
        # The owner's call is a known owner method: not "Invalid owner method or parameters".
        got = await answer(developer.socket_path, owner, method, params)
        assert not (
            isinstance(got, tuple) and got[2] == "Invalid owner method or parameters"
        ), got


def test_only_the_owner_credential_reaches_the_release():
    with tempfile.TemporaryDirectory(
        dir=None if sys.platform == "win32" else "/tmp" if Path("/tmp").exists() else None
    ) as tmp:
        asyncio.run(run_with_server(Path(tmp), scenario))
