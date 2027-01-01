"""The public asynchronous TeamUp Client IPC entry point."""

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from os import PathLike
from os.path import expanduser
from pathlib import Path

from ._local import LocalError, open_endpoint, private_file, require_socket_path
from ._protocol import (
    REQUEST_LIMIT,
    RESPONSE_LIMIT,
    decode_json,
    frame,
    is_secret,
    is_uuid,
)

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
    if isinstance(value, str) and value in HANDOFF_REFUSAL_REASONS | HIDDEN_ROOM_REFUSAL_REASONS | {"stale_board_version"}:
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


_COMMAND_REASONS = frozenset({
    "unavailable", "not_sent", "outcome_unknown", "command_pending", "key_mismatch",
    "board_changed", "board_ack_required", "board_read_required", "stale_board_version",
    "server_restored", "left_room", "membership_changed", "access_lost", "capability_lost",
    "legacy_unclassified", "server_conflict", "invalid_mention", "invalid_request",
    "invitation_token_retired", "sync_reset_required", "binding_cooldown", "wake_in_flight",
    "rate_limited", "unsupported_capability", "confirmed", "forbidden", "not_registered",
    "not_found", "unauthorized", "withdrawn", "recovery_stopped",
})


def command_disposition(value) -> dict | None:
    """Copy only public outcome fields. Unknown details cannot authorize a retry."""
    if not isinstance(value, dict):
        return None
    state, reason = value.get("state"), value.get("reason")
    if not isinstance(state, str) or state not in {"temporary", "never_sent", "refused", "unknown", "confirmed"}:
        return None
    if not isinstance(reason, str) or reason not in _COMMAND_REASONS:
        return None
    if not all(isinstance(value.get(key), bool) for key in ("holds_slot", "can_retry")):
        return None
    result = {
        "state": state, "reason": reason, "holds_slot": value["holds_slot"], "can_retry": value["can_retry"],
        "can_withdraw": False, "can_stop_trying": False,
    }
    if (is_uuid(value.get("operation_ref")) and value.get("can_withdraw", False) is False
            and value.get("can_stop_trying", False) is False):
        result["operation_ref"] = value["operation_ref"]
    return result


class ClientError(Exception):
    """A failed TeamUp Client call."""

    def __init__(self, code: str, message: str, *, reason: str | None = None, disposition: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
        self.disposition = command_disposition(disposition)
        self.http_status: int | None = None
        self.stored_operation: str | None = None  # Internal only. Never put this ID on the wire.
        # Whether the Client sent a disposition at all. One this version does not understand
        # stays None above, so a caller can still tell it from an older Client that sent none.
        self.disposition_reported = disposition is not None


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


async def message_control(invoke, socket_path, key, method, params, session=None):
    """Negotiate on every invocation. Never retry a call or fall back to a send."""
    async def request(operation, fields):
        extra = {} if session is None else {"session": session}
        try:
            return await invoke(socket_path, key, operation, fields, **extra)
        except ClientError as error:
            if operation == "message_controls" and error.code == "invalid_request":
                return {"methods": []}
            # Never echo an upstream message, request key or reference.
            messages = {
                "invalid_request": "Invalid message status request.",
                "not_found": "No matching local message.",
                "unauthorized": "This caller cannot read local messages.",
                "unsupported_capability": "Update the Client to check local messages.",
            }
            if error.code in messages:
                raise ClientError(error.code, messages[error.code]) from None
            raise ClientError("unavailable", "Local status unavailable. Check message status again.") from None

    probe = await request("message_controls", {})
    methods = probe.get("methods") if isinstance(probe, dict) else None
    if not isinstance(methods, list) or not all(isinstance(name, str) for name in methods):
        raise ClientError("unavailable", "Incomplete local reply. Check message status again.")
    if method not in methods:
        raise ClientError("unsupported_capability", "Update the Client to check local messages.")
    result = await request(method, params)
    if method == "message_status":
        status = command_disposition(result)
        if status and "operation_ref" in status:
            return status
    elif method == "messages" and isinstance(result, dict) and isinstance(result.get("messages"), list):
        return {"messages": [_owner_message(row) for row in result["messages"]]}
    raise ClientError("unavailable", "Incomplete local reply. Check message status again.")


def _utc_timestamp(value):
    if not isinstance(value, str) or not value.endswith("Z") or value[10:11] != "T":
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _owner_message(row):
    status = command_disposition(row)
    if (not status or not {"binding_epoch", "created_at"} <= row.keys() or not is_uuid(row.get("room_id")) or not is_uuid(row.get("member_id"))
            or type(row.get("origin_known")) is not bool or row.get("can_withdraw", False) is not False
            or row.get("can_stop_trying", False) is not False
            or (row.get("binding_epoch") is not None and type(row["binding_epoch"]) is not int)
            or (row.get("created_at") is not None and not _utc_timestamp(row["created_at"]))
            or (row.get("operation_ref") is not None and "operation_ref" not in status)):
        raise ClientError("unavailable", "Incomplete local message list.")
    return {
        **status, "operation_ref": status.get("operation_ref"), "can_withdraw": False, "can_stop_trying": False,
        "room_id": row["room_id"], "member_id": row["member_id"],
        "binding_epoch": row.get("binding_epoch"), "created_at": row.get("created_at"),
        "origin_known": row["origin_known"],
    }


def require_worker_account(status, *peers):
    """Check a fresh binding_status against the Server's account-scoped member IDs."""
    member = status.get("bound_member")
    rows = status.get("account_members")
    if (
        status.get("state") != "bound" or not isinstance(member, dict)
        or status.get("account_members_status") != "ready" or not isinstance(rows, list)
    ):
        raise ClientError("unauthorized", "Sign in to verify the TeamUp account before remote launch")
    # GET /account/members is scoped by the authenticated owner ID. A room
    # roster, even with a matching username, cannot establish this relationship.
    owned = set()
    for row in rows:
        if not isinstance(row, dict) or not is_uuid(row.get("member_id")) or row["member_id"] in owned:
            raise ClientError("unauthorized", "Invalid account member list")
        owned.add(row["member_id"])
    if not all(is_uuid(mid) and mid in owned for mid in (member.get("member_id"), *peers)):
        raise ClientError("unauthorized", "Remote workers require members of the same TeamUp account")


def _prompt_proof(socket_path):
    path = Path(socket_path)
    try:
        with os.fdopen(private_file(path.with_name(path.name + ".worker-prompts")), "rb") as stream:
            proof = stream.read(44).decode("ascii")
        if is_secret(proof):
            return proof
    except (OSError, LocalError, ValueError):
        pass
    raise ClientError("unavailable", "Enable interactive requests on the receiving Client first")


async def share_workers(socket_path, binding_key, session, room_id, ask, *, automatic):
    """Only the native adapter can return a selection from the current local prompt."""
    if not session or not is_uuid(room_id):
        raise ClientError("invalid_request", "Use the configured interactive session")
    params = {"room_id": room_id, "proof": _prompt_proof(socket_path)}
    prompt = await call(socket_path, binding_key, "worker_share_prompt",
                        {**params, "automatic": automatic}, session)
    if prompt.get("state") == "unchanged":
        return {"state": "unchanged"}
    challenge = prompt.pop("challenge")
    selected = await ask(prompt)
    try:
        return await call(socket_path, binding_key, "worker_share_answer",
                          {**params, "challenge": challenge, "harnesses": selected}, session)
    except ClientError:
        if automatic and selected:
            return {"state": "unconfirmed"}
        raise


async def review_worker_request(socket_path, binding_key, session, room_id, task_id, ask):
    """Trusted local adapter only. Never return the prompt or proof to a tool."""
    if not session or not is_uuid(room_id) or not is_uuid(task_id):
        raise ClientError("invalid_request", "Use the configured native receiver for this room and task")
    path = Path(socket_path)
    params = {"room_id": room_id, "task_id": task_id, "proof": _prompt_proof(path)}
    prompt = await call(path, binding_key, "worker_prompt", params, session)
    if prompt.get("state") == "already_reserved":
        return {"state": "already_reserved"}
    challenge = prompt.pop("challenge")
    decision = await ask(prompt)
    if decision not in ("once", "allow"):
        decision = "deny"
    result = await call(path, binding_key, "worker_answer", {
        **params, "challenge": challenge, "decision": decision,
    }, session)
    return {"state": result["state"]}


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
                raise ClientError(code, message, reason=refusal_reason(reason),
                                  disposition=payload["error"].get("disposition"))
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
