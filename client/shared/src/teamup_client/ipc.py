"""The public asynchronous TeamUp Client IPC entry point."""

import asyncio
from contextlib import asynccontextmanager, suppress
from os import PathLike
from os.path import expanduser
from pathlib import Path

from ._local import LocalError, open_endpoint, require_socket_path
from ._protocol import REQUEST_LIMIT, RESPONSE_LIMIT, decode_json, frame

HANDOFF_REFUSAL_REASONS = frozenset(
    {
        "stale_epoch",
        "not_a_member",
        "successor_unavailable",
        "defer_pending",
        "deadline_expired",
    }
)


# room-visibility.md#callers
HIDDEN_ROOM_REFUSAL_REASONS = frozenset(
    {
        "account_not_visible",
        "reconciliation_ledger_required",
        "creator",
        "trusted",
        "has_members",
        "last_account",
    }
)


def refusal_reason(value) -> str | None:
    """Return a documented refusal reason, or None for anything else."""
    if isinstance(value, str) and value in HANDOFF_REFUSAL_REASONS | HIDDEN_ROOM_REFUSAL_REASONS:
        return value
    return None

_HISTORY_OPERATIONS = frozenset(
    {
        "register",
        "register_session",
        "binding_status",
        "find_members",
        "list_rooms",
        "list_joinable_rooms",
        "list_room_members",
        "send_message",
        "read_messages",
        "notifications",
        "mention_status",
        "turn_settled",
        "search_room",
    }
)

CALL_SECONDS = 15
HISTORY_CALL_SECONDS = 60
TIMED_OUT = "TeamUp Client did not answer in time; the request may still have taken effect"


class ClientError(Exception):
    """A failed TeamUp Client call."""

    def __init__(self, code: str, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason


def _encode(socket_path, binding_key, method, params, session):
    try:
        path = Path(socket_path)
        if not path.is_absolute():
            raise ValueError
        require_socket_path(path)
        envelope = {
            "version": 1,
            "binding_key": binding_key,
            "method": method,
            "params": params,
        }
        if session is not None:
            envelope["session"] = session
        request = frame(envelope)
        if len(request) > REQUEST_LIMIT:
            raise ValueError
    except LocalError as error:
        # No Client can listen there, so callers handle it as an absent one.
        raise ClientError("unavailable", str(error)) from None
    except (TypeError, ValueError, RecursionError):
        raise ClientError(
            "invalid_request", "Invalid IPC request or socket path"
        ) from None
    return path, request


async def _exchange(path, request, *, timeout):
    async with asyncio.timeout(timeout):
        reader, writer = await open_endpoint(path, limit=RESPONSE_LIMIT)
        try:
            writer.write(request)
            await writer.drain()
            response = await reader.readline()
        except BaseException:
            writer.close()
            raise
    return response, reader, writer


async def call(
    socket_path: str | PathLike[str],
    binding_key: str,
    method: str,
    params: dict,
    session: dict | None = None,
) -> dict:
    """Call one TeamUp operation over the local Unix socket.

    ``session`` is ``{"id": ..., "kind": "claude-code" | "codex"}`` when the
    caller runs inside an identifiable harness session.
    """
    path, request = _encode(socket_path, binding_key, method, params, session)
    try:
        history = method in _HISTORY_OPERATIONS
        response, _, writer = await _exchange(
            path, request, timeout=HISTORY_CALL_SECONDS if history else CALL_SECONDS
        )
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
        return _decode(response)
    except TimeoutError:  # An OSError too, so it comes first.
        raise ClientError("unavailable", TIMED_OUT) from None
    except (OSError, LocalError, ValueError, RecursionError):
        raise ClientError("unavailable", "TeamUp Client is unavailable") from None


@asynccontextmanager
async def attach(
    socket_path: str | PathLike[str],
    binding_key: str,
    session: dict,
    address: str,
    token: str,
):
    """Hold a live-session lease for as long as the context stays open.

    Yields an event that is set if the Client closes the connection.
    """
    path, request = _encode(
        socket_path,
        binding_key,
        "attach",
        {"address": address, "token": token},
        session,
    )
    try:
        response, reader, writer = await _exchange(path, request, timeout=CALL_SECONDS)
        try:
            _decode(response)
        except BaseException:
            writer.close()
            raise
    except TimeoutError:  # An OSError too, so it comes first.
        raise ClientError("unavailable", TIMED_OUT) from None
    except (OSError, LocalError, ValueError, RecursionError):
        raise ClientError("unavailable", "TeamUp Client is unavailable") from None
    closed = asyncio.Event()

    async def watch():
        with suppress(OSError):
            await reader.read()
        closed.set()

    watcher = asyncio.create_task(watch())
    try:
        yield closed
    finally:
        watcher.cancel()
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


def _decode(response):
    if len(response) > RESPONSE_LIMIT or not response.endswith(b"\n"):
        raise ValueError
    payload = decode_json(response)
    if isinstance(payload, dict):
        if set(payload) == {"result"} and isinstance(payload["result"], dict):
            return payload["result"]
        if set(payload) == {"error"} and isinstance(payload["error"], dict):
            code, message, reason = (
                payload["error"].get("code"),
                payload["error"].get("message"),
                payload["error"].get("reason"),
            )
            if isinstance(code, str) and isinstance(message, str):
                raise ClientError(code, message, reason=refusal_reason(reason))
    raise ValueError


def _expand_home(value: str) -> Path:
    """Expand a leading ``~`` or ``~name``; an unknown home never raises.

    The result is not proof of a home. With no answer the path stays relative,
    and Windows may guess a sibling of the current user's profile folder that
    does not exist. Callers refuse a path that is not absolute and then check
    the file, so each way of having no home ends in their own failure.
    """
    try:
        return Path(expanduser(value))
    except ValueError:  # A name that the account database cannot be asked for.
        return Path(value)


def profile_binding(filename: str) -> tuple[str, str]:
    """Resolve a user-owned local connection grant without exposing it to MCP tools."""
    import os

    from ._local import private_file
    from ._protocol import is_secret

    path = _expand_home(filename)
    try:
        if not path.is_absolute():
            raise ValueError
        with os.fdopen(private_file(path), "rb") as stream:
            data = decode_json(stream.read(8192))
        if (
            not isinstance(data, dict)
            or set(data) != {"socket_path", "binding_key"}
            or not is_secret(data["binding_key"])
            or data["socket_path"] != str(path.parent / "client.sock")
        ):
            raise ValueError
        return data["socket_path"], data["binding_key"]
    except (ValueError, TypeError, OSError, LocalError):
        raise ClientError(
            "unauthorized", "Cannot open the private TeamUp connection profile."
        ) from None


def argument_digest(arguments: dict) -> str:
    """Digest strict, portable MCP arguments before hook authorization."""
    import hashlib
    import json

    def check(value):
        if value is None or isinstance(value, (str, bool)):
            return
        if type(value) is int and -(2**53) < value < 2**53:
            return
        if isinstance(value, dict) and all(isinstance(k, str) for k in value):
            for item in value.values():
                check(item)
            return
        if isinstance(value, list):
            for item in value:
                check(item)
            return
        raise ValueError("Unsupported argument value")

    if not isinstance(arguments, dict):
        raise TypeError("Expected MCP arguments")
    check(arguments)
    canonical = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def invalid_authorization() -> ClientError:
    return ClientError("invalid_request", "Invalid Antigravity authorization")
