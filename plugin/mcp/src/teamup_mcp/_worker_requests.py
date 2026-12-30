"""Interactive requests. The native MCP client presents the form, never the agent."""

import asyncio
import json
import re
from itertools import combinations
from uuid import UUID

from mcp.shared.exceptions import McpError
from teamup_client.ipc import (
    ClientError,
    call,
    require_worker_account,
    review_worker_request,
    share_workers,
)

_CHOICES = {
    "Decline / 拒绝": "deny",
    "This task only / 仅本次": "once",
    "Until expiry / 授权期内允许": "allow",
}


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        return False


async def _check_peer(socket, binding, session, peer):
    status = await call(socket, binding, "binding_status", {}, session)
    require_worker_account(status, peer)


async def request(socket, binding, session, args):
    if set(args) != {"room_id", "receiver_member_id", "harness", "client_task_id", "title", "description"}:
        raise ClientError("invalid_request", "Supply the exact worker request fields")
    room, receiver, kind = args["room_id"], args["receiver_member_id"], args["harness"]
    if not (
        _uuid(room) and _uuid(receiver) and kind in ("codex", "claude-code", "dsh")
        and all(isinstance(args[k], str) and args[k].strip() for k in ("title", "description"))
        and len(args["title"]) <= 140 and len(args["description"]) <= 8000
    ):
        raise ClientError("invalid_request", "Choose a room, receiver, tool, title and goal")
    receiver = receiver.lower()
    await _check_peer(socket, binding, session, receiver)
    title = f"[ask:{kind}@{receiver}] {args['title']}"
    task = await call(socket, binding, "create_task", {
        "room_id": room, "client_task_id": args["client_task_id"],
        "title": title, "description": args["description"],
    }, session)
    task_id = task["task_id"]
    try:
        message = await call(socket, binding, "send_message", {
            "room_id": room, "mention_member_id": receiver, "client_message_id": f"ask-{task_id}",
            "text": (
                f"TeamUp worker request #{task['task_number']} ({kind}). "
                f"To show the local owner the approval form, call teamup_review_worker_request "
                f'with room_id "{room}" and task_id "{task_id}". Only the local form can grant access.'
            ),
        }, session)
    except ClientError as exc:
        raise ClientError(exc.code, f"Task {task_id} created. Retry the same request to confirm the mention.") from None
    return {"state": "requested", "task_id": task_id, "task_number": task["task_number"],
            "message_id": message["message_id"]}


def _quote(value):
    # Keep untrusted labels and goals on one line and neutralize Markdown,
    # control characters and bidirectional formatting in native renderers.
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return re.sub(r"([\\\x60*_[\]<>#|!~])", r"\\\1", json.dumps(text, ensure_ascii=False))


def _message(p):
    # The workspace is owner-selected. Preserve literal underscores in text UIs.
    workspace = json.dumps(p["workspace"], ensure_ascii=False)
    return (
        f"TeamUp · {p['kind']} · #{p['number']}\n"
        f"Requester / 申请账号  {_quote(p['account'])} ({p['requester']})\n"
        f"Room / 房间  {p['room']}\n"
        f"Workspace / 工作目录  {workspace}\n"
        f"Runs as your OS user. Results go to the room. 使用本机用户权限，结果发回房间。\n"
        f"One task includes no follow-ups. 仅本次不含追问。\n"
        f"Until expiry covers the same member and tool in this room. 授权期内限此人、此工具、此房间。\n"
        f"Launches left / 剩余启动次数  {p['remaining']}    Follow-ups per worker / 每个会话追问上限  "
        f"{p['max_followups']}    Auto-invite / 自动邀请  {p['invite']}\n"
        f"Expires / 到期  {p['expires']}\n"
        f"Untrusted task text / 对方提交的任务内容\n{_quote(p['title'])}\n{_quote(p['goal'])}"
    )


def _require_form(context):
    params = context.session.client_params
    caps = getattr(params.capabilities, "elicitation", None) if params else None
    if caps is None or (getattr(caps, "form", None) is None and getattr(caps, "url", None) is not None):
        raise ClientError("unavailable", "This harness must support interactive MCP forms. No approval issued.")


async def _choose(context, message, label, options):
    schema = {
        "type": "object",
        "properties": {"choice": {"type": "string", "title": label, "enum": list(options)}},
        "required": ["choice"],
    }
    elicit = getattr(context.session, "elicit_form", None) or context.session.elicit
    try:
        async with asyncio.timeout(90):
            reply = await elicit(message, schema, related_request_id=context.request_id)
    except (McpError, OSError, ValueError, RuntimeError):
        return None
    if reply.action == "accept" and isinstance(reply.content, dict) and set(reply.content) == {"choice"}:
        value = reply.content["choice"]
        if isinstance(value, str):
            return options.get(value)
    return None


async def review(context, socket, binding, session, args):
    _require_form(context)
    if set(args) != {"room_id", "task_id"}:
        raise ClientError("invalid_request", "Only room_id and task_id are accepted")

    async def ask(prompt):
        return await _choose(context, _message(prompt), "Worker permission / 启动权限", _CHOICES)

    return await review_worker_request(socket, binding, session, args["room_id"], args["task_id"], ask)


async def share(context, socket, binding, session, args, *, automatic=False):
    _require_form(context)
    if set(args) != {"room_id"}:
        raise ClientError("invalid_request", "Only room_id is accepted")

    async def ask(p):
        choices = {"Keep current / 保持原授权" if p["current"] else "Skip / 暂不授权": None}
        if p["current"]:
            choices["Stop sharing / 撤销授权"] = []
        for n in range(1, len(p["harnesses"]) + 1):
            for selected in combinations(p["harnesses"], n):
                if list(selected) != p["current"]:
                    choices[" + ".join(selected)] = list(selected)
        message = (
            f"TeamUp · Allow automatic launches / 允许房间 Leader 自动启动\n"
            f"Leader  {_quote(p['account'])} ({p['leader']})\nRoom / 房间  {p['room']}\n"
            f"Workspace / 工作目录  {json.dumps(p['workspace'], ensure_ascii=False)}\n"
            f"Current / 已授权  {', '.join(p['current']) or 'None'}\n"
            f"Launches left / 剩余启动次数  {p['remaining']}    Follow-ups / 追问上限  {p['max_followups']}\n"
            f"Auto-invite / 自动邀请  {p['invite']}    Expires / 到期  {p['expires']}\n"
            "The leader gets your selection privately and can launch without further prompts. "
            "Tools run as your OS user and reply in the room.\n"
            "所选工具将私信告知 Leader，之后可免确认启动。工具以本机用户权限运行，结果发到房间。"
        )
        return await _choose(context, message, "Share with leader / 选择工具", choices)

    return await share_workers(socket, binding, session, args["room_id"], ask, automatic=automatic)


async def invite(socket, binding, session, args):
    if set(args) != {"room_id", "receiver_member_id", "client_request_id"}:
        raise ClientError("invalid_request", "Supply the room, member and retry key")
    room, target, key = args["room_id"], args["receiver_member_id"], args["client_request_id"]
    if not (_uuid(room) and _uuid(target) and isinstance(key, str) and key.strip() and len(key) <= 112):
        raise ClientError("invalid_request", "Invalid invitation fields")
    # A leader-only read verifies the caller before sending a regular mention.
    await call(socket, binding, "list_worker_offers", {"room_id": room}, session)
    await _check_peer(socket, binding, session, target.lower())
    return await call(socket, binding, "send_message", {
        "room_id": room, "mention_member_id": target, "client_message_id": f"ask-access-{key}",
        "text": (f"TeamUp · May I start workers for this room? Please use teamup_share_workers "
                 f'with room_id "{room}" to let your owner choose privately. Skipping is fine.'),
    }, session)


async def launch(socket, binding, session, args):
    fields = {"room_id", "offer_id", "client_task_id", "title", "description"}
    if set(args) not in (fields, fields | {"harness"}) or not _uuid(args.get("offer_id")):
        raise ClientError("invalid_request", "Use a listed offer and a new task key")
    if not all(isinstance(args[k], str) and args[k].strip() for k in ("title", "description")):
        raise ClientError("invalid_request", "Supply the title and goal")
    room = args["room_id"]
    offers = await call(socket, binding, "list_worker_offers", {"room_id": room}, session)
    row = next((o for o in offers["offers"] if o["offer_id"] == args["offer_id"]), None)
    if not row:
        raise ClientError("conflict", "Worker offer expired or unavailable. Check existing tasks first.")
    await _check_peer(socket, binding, session, row.get("receiver_member_id"))
    kinds = row["harnesses"]
    kind = args.get("harness", kinds[0] if len(kinds) == 1 else None)
    if kind not in kinds:
        raise ClientError("invalid_request", "Choose one of the harnesses shared in this offer")
    return await call(socket, binding, "create_task", {
        "room_id": room, "client_task_id": args["client_task_id"],
        "title": f"[auto:{kind}@{row['offer_id']}] {args['title']}", "description": args["description"],
    }, session)
