"""Report local harness lifecycle events to the Client."""

import asyncio
import hashlib
from contextlib import suppress
from pathlib import Path

from ._config import ConfigError, read_config
from ._ipc_operations import MCP_TOOL_NAMES
from ._protocol import RESPONSE_LIMIT, decode_json, is_string, is_uuid
from .ipc import ClientError, call

HARNESS_NAMES = {
    "codex": "Codex",
    "claude-code": "Claude",
    "antigravity": "Antigravity",
    "dsh": "DSH",
}
DENIAL = "TeamUp could not authorize this call."
RESTART_HINT = "If TeamUp was updated or its profile changed, restart the TeamUp Client."


def _workspace_contains(workspace: Path | None, cwd: object) -> bool:
    if workspace is None or not workspace.is_absolute() or not isinstance(cwd, str):
        return False
    directory = Path(cwd)
    if not directory.is_absolute():
        return False
    try:
        root = workspace.resolve(strict=True)
        directory = directory.resolve(strict=True)
        return (
            root.is_dir()
            and directory.is_dir()
            and any(root.samefile(parent) for parent in (directory, *directory.parents))
        )
    except (OSError, RuntimeError, ValueError):
        return False


async def register_session(config_path, harness_instance_id, stdin, *, kind, workspace):
    try:
        data = stdin.read(RESPONSE_LIMIT + 1)
        if len(data) > RESPONSE_LIMIT:
            return
        event = decode_json(data)
    except (OSError, ValueError, RecursionError):
        return
    hook_name = event.get("hook_event_name") if isinstance(event, dict) else None
    native = kind == "antigravity" and isinstance(event, dict) and "hookEventName" in event
    if native:
        if hook_name is not None and hook_name != event["hookEventName"]:
            return
        hook_name = event["hookEventName"]
    if hook_name not in (
        "SessionStart",
        "UserPromptSubmit",
        "Stop",
        "Interrupt",
        "stop",
        "interrupt",
    ):
        return
    if native:
        paths = event.get("workspacePaths")
        if not isinstance(paths, list) or not paths or not all(
            _workspace_contains(workspace, path) for path in paths
        ):
            return
    elif not _workspace_contains(workspace, event.get("cwd")):
        return
    session_id = event.get("session_id")
    if kind == "antigravity":
        keys = ("session_id", "conversation_id", "conversationId")
        ids = [event[key] for key in keys if event.get(key) is not None]
        if (native and not is_uuid(event.get("conversationId"))) or not all(map(is_uuid, ids)):
            return
        if len({value.lower() for value in ids}) != 1:
            return
        session_id = ids[0]
    if is_uuid(session_id):
        suffix = session_id[-8:].lower()
    elif kind == "claude-code" and is_string(session_id, limit=128):
        suffix = hashlib.sha256(session_id.encode()).hexdigest()[:8]
    else:
        return

    name = HARNESS_NAMES[kind]
    config = read_config(config_path)
    install = next(
        (
            item
            for item in config.installs
            if item.harness_instance_id == harness_instance_id
        ),
        None,
    )
    if install is None:
        raise ConfigError(f"The {name} hook needs a configured TeamUp installation")
    if hook_name.lower() in {"stop", "interrupt"}:
        # The Client rechecks its outstanding event. A hook by itself carries no
        # information about which input the completed/interrupted turn handled.
        method = "turn_settled"
        params = {
            "outcome": "interrupted"
            if hook_name.lower() == "interrupt"
            else "completed"
        }
    else:
        method = "register_session"
        params = {
            "name": f"{name} {suffix}",
            "description": f"Available for TeamUp collaboration from a local {name} session.",
        }
    session = {"kind": kind, "id": session_id}
    if method == "register_session":
        session["folder"] = paths[0] if native else event["cwd"]
    with suppress(ClientError, TimeoutError):
        async with asyncio.timeout(5):
            await call(
                config.socket_path,
                install.binding_key,
                method,
                params,
                session=session,
            )


async def authorize_antigravity(config_path, install, server, workspace, stdin):
    """Use the native pre-tool event only. Never echo input or IPC error details."""
    from ._config import ticket_grant
    from ._local import LocalError
    from .ipc import argument_digest

    try:
        data = stdin.read(RESPONSE_LIMIT + 1)
        if len(data) > RESPONSE_LIMIT or not server:
            raise ValueError
        event = decode_json(data)
        proposed = event["toolCall"]
        name = proposed["name"]
        args = proposed["args"]
        lazy = name == "call_mcp_tool"
        prefix = f"mcp_{server}_"
        if lazy:
            if args.get("ServerName") != server:
                return {}
            tool = args["ToolName"]
        elif name.startswith(prefix):
            tool = name[len(prefix):]
        else:
            return {}
        if not isinstance(tool, str) or tool not in MCP_TOOL_NAMES:
            return {}
        if lazy:
            args = args["Arguments"]
        elif isinstance(args, dict) and "toolSummary" in args:
            # Desktop drops this outer eager-only metadata before MCP dispatch.
            if not isinstance(args["toolSummary"], str):
                raise ValueError
            args = {key: value for key, value in args.items() if key != "toolSummary"}

        paths = event["workspacePaths"]
        if (
            event["hookEventName"] != "PreToolUse"
            or not isinstance(paths, list)
            or not paths
            or not all(_workspace_contains(workspace, path) for path in paths)
            or not is_uuid(event["conversationId"])
            or not is_string(proposed["id"], limit=256)
            or not isinstance(args, dict)
            or "teamup_authorization" in args
        ):
            raise ValueError
        params = {
            "conversation": event["conversationId"],
            "tool": tool,
            "payload_digest": argument_digest(args),
            "tool_call_id": proposed["id"],
        }
        config = read_config(config_path)
        credential = ticket_grant(config, install)
        if not credential:
            raise ValueError
        try:
            async with asyncio.timeout(5):
                response = await call(
                    config.socket_path, credential, "antigravity_mint_ticket", params
                )
        except ClientError as error:
            if error.code != "invalid_request":
                raise
            # A Client started before an upgrade or a profile change does not know
            # this grant. The hook validated the request itself, so say what helps.
            return {"decision": "deny", "reason": f"{DENIAL} {RESTART_HINT}"}
        patch = {"teamup_authorization": response["ticket"]}
        return {"overwrite": {"Arguments": {**args, **patch}} if lazy else patch}
    except (
        AttributeError, ClientError, ConfigError, KeyError, LocalError, OSError,
        RecursionError, TypeError, ValueError,
    ):
        # Antigravity otherwise fails open on malformed hook output or nonzero exit.
        return {"decision": "deny", "reason": DENIAL}
