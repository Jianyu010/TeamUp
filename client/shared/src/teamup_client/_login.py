import asyncio
import getpass
import warnings
from dataclasses import replace

from . import _headless_renewal
from ._config import (
    ConfigError,
    canonical_profile_path,
    locked_config,
    save_account_token,
    verify_config_unchanged,
)
from ._upstream import WorkspaceRenewal, connect
from .ipc import ClientError


async def sign_in_profile(path, profile, authenticate, username, password, *, prepare=None):
    """Authenticate and update the profile while its process holds the lock."""
    config, data, contents = profile
    verify_config_unchanged(path, contents)
    token = await authenticate(username, password)
    updated = replace(config, account_token=token, enrollment_key=None)
    if prepare is not None:
        await prepare(updated)
    save_account_token(path, config, data, contents, token)
    _headless_renewal.discard_previous(path, config, token)
    return updated


async def _terminal_login(path, profile, username, password):
    async with connect(profile[0]) as upstream:
        await sign_in_profile(path, profile, upstream.login, username, password)


async def _renewable_login(path, profile, username, password):
    config, data, contents = profile
    verify_config_unchanged(path, contents)
    async with connect(config) as upstream:
        try:
            token, secret = await upstream.login_workspace(username, password, required=True)
        except ClientError as exc:
            # A missing login route may be normalized to unavailable by Upstream.
            if exc.code in ("invalid_request", "not_found", "unavailable"):
                raise ConfigError(
                    "Renewable login failed. Check the Server URL, login input "
                    "and support for renewable sign-in."
                ) from None
            raise
        if secret is None:
            raise ConfigError("Login did not establish a renewable session")
        try:
            await WorkspaceRenewal(upstream, token, secret, required=True).check()
        except ClientError as exc:
            if exc.code in ("invalid_request", "not_found"):
                raise ConfigError(
                    "Login succeeded but the renewal check failed. "
                    "Check the Server's renewal endpoint and version."
                ) from None
            raise
    updated = replace(config, account_token=token, enrollment_key=None)
    location = _headless_renewal.save_secret(path, updated, secret)
    try:
        save_account_token(path, config, data, contents, token)
    except Exception:
        location.unlink(missing_ok=True)
        raise
    _headless_renewal.discard_previous(path, config, token)


def login(path, username, *, renewable=False):
    if renewable:
        path = canonical_profile_path(path)
    account = f" for {username}" if username and username.isascii() and username.isprintable() else ""
    with locked_config(path) as profile:
        if renewable:
            _headless_renewal.require_storage(path, profile[0])
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass(f"TeamUp password{account}: ")
        except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
            raise ConfigError(
                "A terminal with hidden input is required for login"
            ) from None
        authenticate = _renewable_login if renewable else _terminal_login
        asyncio.run(authenticate(path, profile, username, password))
