"""Private single-request desktop helper. Configuration comes from the host over stdin."""

import asyncio
import json
import os
import signal
import sqlite3
import stat
import sys
from pathlib import Path

import httpx

from . import _server_settings
from ._config import (
    ConfigError,
    ProfileLocationError,
    ProfilePathTooLong,
    read_config,
    require_connection_paths,
    require_profile_location,
)
from ._connection import TransportError
from ._local import LocalError, endpoint_in_use
from .communication import ProviderError
from .ipc import _expand_home

FORMS = _server_settings.FORMS
# The desktop ends a helper that only looks at files after this long, but from
# Windows it can end only wsl.exe, not this process inside WSL. So the helper has
# the same limit.
SUMMARY_SECONDS = 10
READ_ONLY = {"summary", "missing"}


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
    if op == "summary":
        return {"destinations": [_summary(path) for path in request["configs"]]}
    if op == "missing":
        return _missing(request["config"])
    kind = request["provider"]
    form = next((row for row in FORMS if row["id"] == kind), None)
    if not form:
        raise ProviderError("invalid_provider")
    values = request["values"]
    validate(form, values)
    if op == "test" and request.get("first_run") is True:
        # A first-run test (#571) reports what `setup` would refuse at the
        # profile path. It publishes nothing. `config` alone is not enough:
        # desktops up to v0.4.15 send it to re-save an existing profile (#814).
        _refuse_setup(request["config"])
    if op in ("test", "create"):
        path = None
        if op == "create":
            path = _profile_path(request["config"])
            require_connection_paths(path, ssh=kind == "ssh")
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
        except ProfileLocationError:
            # The place changed since the check above, or refused the write in
            # a way that the check cannot see.
            raise ProviderError("profile_location_unusable") from None
        return {"state": "ready"}
    raise ProviderError("invalid_request")


def _summary(config) -> dict | None:
    """Display-safe destination of a saved profile, for the SSH offer (#572).

    Read-only: no lock, no key or certificate file, no network. Null stands for
    a profile that is absent, unreadable or invalid.
    """
    try:
        return read_config(_profile_path(config), load_trust=False).destination
    except (ConfigError, ProviderError, OSError, ValueError, TypeError):
        return None


def _missing(config) -> dict:
    """Whether the profile file of a named connection is proven to be gone (#763).

    Read-only. "Not found" is no proof by itself: a disk that is not connected
    gives the same answer, so the `profiles` folder must answer with content.
    """
    try:
        path = _profile_path(config)
        # The folder first: looking at the file would follow a linked folder,
        # which the Client refuses. Links higher up are followed.
        folder, client = _lstat(path.parent), "none"
        if folder is None:
            if not _has_folders(path.parent.parent):
                return {"state": "undecided"}
        else:
            # The lstat of a Windows junction says that it is a folder.
            if not stat.S_ISDIR(folder.st_mode) or path.parent.is_junction():
                return {"state": "blocked"}
            entry = _lstat(path)
            if entry is not None:
                return {"state": "present" if stat.S_ISREG(entry.st_mode) else "blocked"}
            try:
                # create_connection_profile puts the socket beside the profile file.
                client = "running" if endpoint_in_use(path.parent / "client.sock") else "none"
            except LocalError:
                client = "not_private"
        # A disk that went away or came back between the looks proves nothing.
        again = _lstat(path.parent)
        if (folder and (folder.st_dev, folder.st_ino)) != (again and (again.st_dev, again.st_ino)):
            return {"state": "undecided"}
        return {"state": "missing", "client": client}
    except NotADirectoryError:
        return {"state": "blocked"}
    except (ProviderError, OSError, ValueError, TypeError):
        raise ProviderError("profile_unconfirmed") from None


def _has_folders(profiles: Path) -> bool:
    """Whether ``profiles`` holds the folder of any connection.

    Files do not count: the system leaves its own, such as .DS_Store, in the
    place where a disk was mounted.
    """
    try:
        with os.scandir(profiles) as entries:
            return any(entry.is_dir(follow_symlinks=False) and not entry.is_junction() for entry in entries)
    except FileNotFoundError:
        return False


def _lstat(path: Path):
    """The entry at ``path``, or None when the system says that there is none.

    Every other failure to look raises.
    """
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _profile_path(config: str) -> Path:
    path = _expand_home(config)
    if not path.is_absolute():
        raise ProviderError("invalid_configuration")
    return path


def _refuse_setup(config: str) -> Path:
    """Refuse what first-run setup cannot publish at ``config``; return the path.

    In order: a path that is not absolute, a profile that exists, a path too long
    for the private sockets (``ProfilePathTooLong``), and a location where the profile or its private sockets cannot be created. What an earlier
    profile at this path left, a running Client included, is no reason to refuse:
    the new profile gets its own private directory (#762).
    """
    path = _profile_path(config)
    if os.path.lexists(path):
        raise ProviderError("profile_exists")
    try:
        require_profile_location(path)
    except ProfilePathTooLong:
        raise
    except (ConfigError, OSError, RuntimeError):
        # A colon in the path, a directory that
        # cannot be created or written, or a loop of links (RuntimeError before
        # Python 3.13).
        raise ProviderError("profile_location_unusable") from None
    return path


def main():
    os.umask(0o077)
    try:
        raw = sys.stdin.buffer.readline(65537)
        if len(raw) > 65536:
            raise ValueError
        request = json.loads(raw)
        limited = request["op"] in READ_ONLY and sys.platform != "win32"
        if limited:
            # The default action ends the process even inside a blocked read.
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.setitimer(signal.ITIMER_REAL, SUMMARY_SECONDS)
        try:
            result = asyncio.run(handle(request, Path(sys.argv[1])))
        finally:
            if limited:
                signal.setitimer(signal.ITIMER_REAL, 0)
    except (TransportError, ProviderError) as exc:
        result = {"error": exc.code}
    except ProfilePathTooLong as exc:
        result = {"error": "profile_path_too_long", "socket": exc.socket, "over": exc.over}
    except (ConfigError, ValueError, KeyError, TypeError):
        result = {"error": "invalid_configuration"}
    except (httpx.HTTPError, OSError, sqlite3.Error, ImportError):
        result = {"error": "unavailable"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
