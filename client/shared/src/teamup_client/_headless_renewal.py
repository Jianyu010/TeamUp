"""Owner-only terminal renewal storage and the headless renewal lifecycle."""

import asyncio
import logging
import os
from asyncio import sleep
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from pathlib import Path

from ._config import ClientConfig, ConfigError, canonical_profile_path
from ._local import LocalError, private_directory, private_file
from ._protocol import is_secret
from ._upstream import WorkspaceRenewal
from .ipc import ClientError


def require_storage(path: Path, config: ClientConfig) -> None:
    if os.name != "posix" or config.remember_scope is None:
        raise ConfigError(
            "Renewable login requires POSIX private storage and HTTPS or a private Unix forward"
        )
    private_directory(path.parent)


def _location(path: Path, config: ClientConfig) -> Path | None:
    if not config.account_token or not config.remember_scope or os.name != "posix":
        return None
    identity = b"\0".join((
        os.fsencode(path), config.remember_scope.encode(), config.account_token.encode(),
    ))
    return path.with_name(".teamup-renew-" + sha256(identity).hexdigest())


def load_secret(path: Path, config: ClientConfig) -> str | None:
    location = _location(path, config)
    if location is None:
        return None
    try:
        location.lstat()
    except FileNotFoundError:
        return None
    require_storage(path, config)
    with os.fdopen(private_file(location), "rb") as stream:
        secret = stream.read(44)
    if not secret.isascii() or not is_secret(secret.decode("ascii")):
        raise ConfigError("Invalid headless renewal credential. Sign in again")
    return secret.decode("ascii")


def save_secret(path: Path, config: ClientConfig, secret: str) -> Path:
    require_storage(path, config)
    location = _location(path, config)
    if location is None or not is_secret(secret) or secret == config.account_token:
        raise ConfigError("Invalid headless renewal credential")
    fd = os.open(location, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(secret.encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        location.unlink(missing_ok=True)
        raise
    return location


def discard_previous(path: Path, config: ClientConfig, new_token: str) -> None:
    """The profile replacement already committed, so cleanup cannot fail the login."""
    if config.account_token is None or new_token == config.account_token:
        return
    with suppress(ConfigError, LocalError, OSError):
        path = canonical_profile_path(path)
        location = _location(path, config)
        if location is not None and load_secret(path, config) is not None:
            location.unlink()


async def _run(renewal: WorkspaceRenewal) -> None:
    delay = 5
    while True:
        try:
            await renewal.check()
        except Exception as exc:  # noqa: BLE001 - terminal boundary for this background task
            # Only transport failures and explicit retryable statuses can retry.
            # Never log upstream exceptions, which can include credential data.
            transient = isinstance(exc, OSError) or (
                isinstance(exc, ClientError) and exc.code in ("unavailable", "rate_limited")
            )
            if not transient:
                logging.getLogger(__name__).warning(
                    "Headless renewal stopped. Sign in again with teamup-client login --renewable."
                )
                return
            await sleep(delay)
            delay = min(delay * 2, 300)
        else:
            delay = 5
            await sleep(60)


@asynccontextmanager
async def renewing(renewal: WorkspaceRenewal):
    worker = asyncio.create_task(_run(renewal))
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
