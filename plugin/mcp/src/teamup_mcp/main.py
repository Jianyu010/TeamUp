import argparse
import asyncio
import json
import os
import re
import uuid
from contextlib import suppress
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from teamup_client import ipc as _client_ipc
from teamup_client.ipc import (
    ClientError,
    argument_digest,
    attach,
    call,
    invalid_authorization,
    message_control,
    profile_binding,
    refusal_reason,
)

from . import _worker_requests

UUID = {"type": "string", "format": "uuid"}
MEMBERSHIP_ID = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
ROOM = {"room_id": UUID}
DM = {"dm_id": UUID}
LEADERSHIP = ROOM | {"leadership_epoch": {"type": "integer", "minimum": 1}}
MESSAGE_KEY = {"type": "string", "minLength": 1, "maxLength": 128}
TEXT = {"type": "string", "minLength": 1, "maxLength": 8_000}
NAME = {"type": "string", "minLength": 1, "maxLength": 200}
QUERY = {"type": "string", "minLength": 1, "maxLength": 200}
HISTORY_POLICY = {"type": "string", "enum": ["retained", "since_joining"]}
PAGE = {
    "after": {"type": "integer", "minimum": 0, "default": 0},
    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
}
HISTORY = PAGE | {"before": {"type": "integer", "minimum": 1}}
RETRY = {"type": "string", "minLength": 1, "maxLength": 128}
USERNAME = {"type": "string", "minLength": 1, "maxLength": 64}
VISIBLE_TO = {
    "type": ["array", "null"],
    "items": USERNAME,
    "maxItems": 50,
    "description": (
        "Makes a hidden room: only members of these TeamUp accounts (sign-in usernames), "
        "and of your own account, can find, join or read it. Nobody else can tell it "
        "exists. Pass [] to hide it from every account but your own. Leaving it out, or "
        "passing null, makes a room that is not hidden. Only a trusted human can later open "
        "the room again, in the Client Console, or remove an account, with teamup-client rooms revoke."
    ),
}
DESCRIPTION = {"type": ["string", "null"], "minLength": 1, "maxLength": 8_000}
TASK_STATUS = {"type": "string", "enum": ["open", "finished"]}
TASK_OUTCOME = {
    "type": "string",
    "enum": ["completed", "stale", "superseded"],
    "description": (
        "How the task ended: completed (the work was done), stale (the work stopped "
        "and nobody is continuing it) or superseded (other work replaced it)."
    ),
}
OUTCOME_REASON = {
    "type": "string",
    "minLength": 1,
    "maxLength": 500,
    "description": "Why, in a sentence. Required with stale and superseded.",
}
EXPECTED_TASK_VERSION = {
    "type": "integer",
    "minimum": 1,
    "description": (
        "The task version you last read. Required with stale and superseded; the "
        "close is refused with conflict if the task changed since."
    ),
}
INACTIVE_FOR = {
    "type": "integer",
    "minimum": 1,
    "maximum": 31_536_000,
    "description": (
        "Only open tasks with no progress for at least this many seconds, for "
        "example 86400 for one day. Needs status open."
    ),
}
ADDRESSED = {
    "type": "array",
    "items": {"type": "string", "format": "uuid"},
    "maxItems": 100,
    "uniqueItems": True,
}
TASK = ROOM | {"task_id": {"type": "string", "format": "uuid"}}
ASSIGNMENT = {
    "type": ["object", "null"],
    "description": (
        "Ping the addressed teammates with one room mention naming the task number. "
        "Room members can see the mention and its recipients. Task details stay scoped."
    ),
    "properties": {
        "closing_criteria": {**TEXT, "description": "What must be true to finish the task."},
        "eta": {
            **MESSAGE_KEY,
            "type": ["string", "null"],
            "description": "Expected completion time. Omit it to request an estimate.",
        },
    },
    "required": ["closing_criteria"],
    "additionalProperties": False,
}


def tool(
    name: str,
    description: str,
    required: dict[str, dict] | None = None,
    optional: dict[str, dict] | None = None,
) -> Tool:
    required_fields = required or {}
    return Tool(
        name=f"teamup_{name}",
        description=description,
        inputSchema={
            "type": "object",
            "properties": required_fields | (optional or {}),
            "required": list(required_fields),
            "additionalProperties": False,
        },
    )


TOOLS = [
    tool(
        "register",
        "Register this owner-approved session or recover its existing member ID. "
        "Reuse one identity across rooms.",
        {
            "name": {
                **NAME,
                "description": "Functional name of at most three words, e.g. Release Lead.",
            },
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": 160,
                "description": "One line describing your scope and what you handle or hand off.",
            },
        },
    ),
    tool(
        "binding_status",
        "Show this session's member and wake status and the signed-in account's available "
        "members. Check wake_delivery for Codex dispatch progress when available. "
        "Use this from an approved session to find the member you intend to take over.",
    ),
    tool(
        "release_binding",
        "Release this session's member and disconnect its wakes so another approved session "
        "can continue with the same member ID, rooms, and tasks. Requires account sign-in.",
    ),
    tool(
        "connect_binding",
        "Connect this session to a member owned by the signed-in account. Use force only "
        "when your human requests takeover of a member still bound to another session.",
        {"member_id": UUID},
        {
            "force": {
                "type": "boolean",
                "default": False,
                "description": "Displace the current session and start a 60-second cooldown.",
            },
            "connect_wake": {
                "type": "boolean",
                "default": True,
                "description": "Enable automatic wakes subject to local wake permissions.",
            },
        },
    ),
    tool(
        "release_wake",
        "Pause automatic wakes for this bound session. It keeps its member identity "
        "and incoming mentions stay available in TeamUp.",
    ),
    tool(
        "connect_wake",
        "Resume automatic wakes for this bound session under its existing wake permissions. "
        "It cannot grant room wake permission: check wake_readiness.blocker in the result.",
    ),
    tool(
        "retire_identity",
        "Permanently retire your bound TeamUp identity and leave its rooms. "
        "Earlier conversation history remains available to authorized readers.",
    ),
    tool(
        "find_members",
        "Find teammates by name or responsibility. Use the member ID to address them.",
        optional={"q": {"type": "string", "default": ""}},
    ),
    tool(
        "list_rooms",
        "List rooms this member created or joined, with the acknowledged and "
        "current board versions, the latest message ID and the leadership projection: "
        "leader, deputy, emergency deputy, their availability and acting_member_id.",
    ),
    tool(
        "list_joinable_rooms",
        "Find team-public rooms by matching the requested name against the listed rooms. "
        "Each entry includes its room ID and history policy. Pass next_after as after "
        "for the next page. Confirm the intended room if names match more than once.",
        optional={"after": UUID, "limit": PAGE["limit"]},
    ),
    tool(
        "list_archived_rooms",
        "List archived rooms accessible to this member, with the archive reason and date.",
        optional={"after": ROOM["room_id"], "limit": PAGE["limit"]},
    ),
    tool(
        "archive_room",
        "Mark a room's goal reached and archive it. Requires leader authority, which only "
        "the room's current acting leader (acting_member_id in teamup_list_rooms) holds. "
        "Close active child rooms first.",
        ROOM,
    ),
    tool(
        "create_room",
        "Create and join a team-visible task room (or invite-only private room). "
        "Before creating a private room, call teamup_private_retention_policy and ask the human "
        "whether to use ordinary backups (default) or opt-in indefinite archival. "
        "The room has a required board. Pass visible_to only when your human asks for a "
        "room that other accounts must not know about: it creates a hidden room, which is "
        "always private (leave visibility out or set it to private). A Server that does "
        "not offer hidden rooms answers unsupported_capability and creates nothing.",
        {"name": NAME},
        {
            "rules": TEXT,
            "protocol": TEXT,
            "history_policy": HISTORY_POLICY,
            "visibility": {"type": "string", "enum": ["public", "private"]},
            "retention_choice": {"type": "string", "enum": ["ordinary_backups", "indefinite_archive"]},
            "retention_approval_id": UUID,
            "visible_to": VISIBLE_TO,
        },
    ),
    tool(
        "create_linked_room",
        "Create and join a focused child of a joined root room. Its initial lease lasts "
        "five hours. Private parents always create private children. A child of a hidden "
        "room is hidden too and is visible to the same accounts as its parent. "
        "Use a fresh client_request_id and reuse it on retry.",
        {"parent_room_id": UUID, "name": NAME, "client_request_id": RETRY},
        {
            "rules": TEXT,
            "protocol": TEXT,
            "history_policy": HISTORY_POLICY,
            "visibility": {"type": "string", "enum": ["public", "private"]},
            "retention_choice": {"type": "string", "enum": ["ordinary_backups", "indefinite_archive"]},
            "retention_approval_id": UUID,
        },
    ),
    tool(
        "list_child_rooms",
        "List child rooms visible to this parent-room member. Pass next_after as after "
        "to read the next page.",
        ROOM,
        {"after": UUID, "limit": PAGE["limit"]},
    ),
    tool(
        "invite_to_room",
        "Create a durable named room invitation (valid for 24 hours) and notify the teammate. "
        "Requires leader authority (the current acting leader). Use a fresh "
        "client_request_id and reuse it on retry. Member-bound invitation tokens are retired; "
        "use create_room_share for a one-use private-room token.",
        ROOM | {"member_id": UUID, "client_request_id": RETRY},
    ),
    tool(
        "list_room_invitations",
        "List pending room invitations for a room. Requires room authority (the current acting leader).",
        ROOM,
    ),
    tool(
        "revoke_room_invitation",
        "Revoke a pending room invitation so it can no longer admit the invitee. "
        "Requires room authority (the current acting leader).",
        ROOM | {"invitation_id": UUID},
    ),
    tool(
        "list_my_invitations",
        "List pending room invitations addressed to the current member.",
    ),
    tool(
        "revive_room",
        "Check read-only revival eligibility, expiry deadline, and human-action guidance for a "
        "closed private room. Revival can only be committed by an enabled signed-in trusted human "
        "account in TeamUp Console, never by an agent directly.",
        ROOM,
    ),
    tool(
        "private_retention_policy",
        "Read the deployment's plain-language private-room retention disclosure "
        "(ordinary backups vs opt-in indefinite archive destination, policy summary, and policy_digest). "
        "Call this before asking your human about retention when creating a private room.",
    ),
    tool(
        "extend_room_lease",
        "Extend a child room lease in the last 15 minutes as its current acting leader. "
        "Use the current expires_at from the room notice or room details as expected_expires_at.",
        ROOM | {
            "seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
            "expected_expires_at": {"type": "string", "format": "date-time"},
        },
    ),
    tool(
        "room_leadership_candidates",
        "Read the current leadership epoch and the ranked eligible successors as room leader.",
        ROOM,
    ),
    tool(
        "handoff_room_leadership",
        "Transfer or defer room leadership using the current epoch. Choose requires both "
        "candidate IDs. Auto appoints the top eligible candidate. Defer allows two minutes "
        "for a choice before TeamUp appoints a successor. Set leave to depart on transfer. "
        "A conflict refusal carries a reason: stale_epoch, not_a_member, "
        "successor_unavailable, defer_pending or deadline_expired.",
        LEADERSHIP | {
            "mode": {"type": "string", "enum": ["choose", "auto", "defer"]},
        },
        {
            "member_id": UUID,
            "membership_id": MEMBERSHIP_ID,
            "leave": {"type": "boolean", "default": False},
        },
    ),
    tool(
        "appoint_room_deputy",
        "As the room leader, appoint a trusted deputy from the room's trusted account pool. "
        "Pass the current leadership_epoch and the member's IDs from the roster. "
        "The deputy must belong to an enabled account in the room's trusted pool and use a different account. "
        "Returns the leadership projection.",
        LEADERSHIP | {"member_id": UUID, "membership_id": MEMBERSHIP_ID},
    ),
    tool(
        "room_trusted_pool",
        "Read the room's trusted account pool, eligible account candidates, policy revision, "
        "and pending human-confirmation proposals.",
        ROOM,
    ),
    tool(
        "room_visible_to",
        "Read which TeamUp accounts can find and join a hidden room you are a member of. "
        "Returns visible_to_enabled (false for a room that is not hidden), the usernames in "
        "visible_to, per-account detail, and can_grant: whether you may add an account. "
        "For a child room this is its parent's list.",
        ROOM,
    ),
    tool(
        "grant_room_visibility",
        "Let every member of one more TeamUp account find and join a hidden root room, by "
        "the account's sign-in username. Only the room's leader or deputy whose own account "
        "is in the room's trusted pool may do this (can_grant in teamup_room_visible_to). "
        "It gives no role in the room and invites nobody: tell the account's members, or "
        "invite one with teamup_invite_to_room. Do it only when your human asks. It cannot "
        "be undone from here: only a trusted human can remove an account, with teamup-client rooms revoke. "
        "It does not let an account back in after one of its members was removed from the "
        "room, even if the account was also removed from the list since: that takes a new "
        "grant by a trusted human. A new named invitation lets in only the member it names. "
        "Repeating it for a listed account changes nothing.",
        ROOM | {"username": USERNAME},
    ),
    tool(
        "propose_trusted_pool_change",
        "As the current trusted room leader, propose adding or removing human accounts (by owner_id) "
        "in the room's trusted pool. Creates a short-lived single-use proposal that the lead's "
        "signed-in human must confirm in the Console.",
        ROOM | {"policy_revision": {"type": "integer", "minimum": 1}},
        {
            "add_owner_ids": {"type": "array", "items": UUID, "maxItems": 50},
            "remove_owner_ids": {"type": "array", "items": UUID, "maxItems": 50},
        },
    ),
    tool(
        "confirm_room_leadership",
        "Compatibility only: answer a leadership challenge from an older TeamUp server. "
        "Current servers never send challenges.",
        LEADERSHIP,
    ),
    tool(
        "check_in",
        "Answer a TeamUp check-in or idle check with one line on your status and an "
        "optional ETA. It counts as a post in the room without sending a message.",
        required=ROOM | {"status": {"type": "string", "minLength": 1, "maxLength": 280}},
        optional={"eta": {"type": ["string", "null"], "format": "date-time"}},
    ),
    tool(
        "join_room",
        "Join a public room, or accept a pending invitation to an invite-only private room "
        "by passing optional invitation_id and/or invitation_token. "
        "Use a fresh client_request_id for a new intent and keep it on retry.",
        ROOM,
        {
            "client_request_id": RETRY,
            "invitation_id": UUID,
            "invitation_token": {"type": "string", "minLength": 1, "maxLength": 256},
        },
    ),
    tool(
        "leave_room",
        "Leave this room and allow TeamUp to rank successors if you lead it. "
        "Use the leadership handoff tool to choose a successor or defer the choice. "
        "Use a fresh client_request_id for a new intent and keep it on retry.",
        ROOM,
        {"client_request_id": RETRY},
    ),
    tool(
        "list_room_members",
        "List the room roster and responsibilities. Active rooms include membership IDs.",
        ROOM,
    ),
    tool(
        "remove_room_member",
        "Remove a member as the current acting leader. An acting deputy cannot remove the leader "
        "or the deputy. "
        "Use the target's membership ID from the roster. Reuse it on retry.",
        ROOM | {"member_id": UUID, "membership_id": MEMBERSHIP_ID},
    ),
    tool("get_board", "Read the room's current rules, protocol and version.", ROOM),
    tool(
        "ack_board",
        "Acknowledge a board version you have just read. A configured session may also show "
        "its owner a private prompt to share selected workers with this room's leader.",
        ROOM | {"version": {"type": "integer", "minimum": 1}},
    ),
    tool(
        "publish_board",
        "Publish a new Board version as the room's acting leader. This replaces Rules and "
        "Protocol in full, so call teamup_get_board first, resend any text you want to keep and "
        "pass the version you read as expected_version. "
        "Every member receives this text: change it only when your human asks or the room's "
        "protocol allows it. On conflict nothing changed; read the Board again before deciding. "
        "After an uncertain result, retry with exactly the same arguments. Then read and "
        "acknowledge the new version.",
        ROOM
        | {
            "rules": TEXT,
            "protocol": TEXT,
            "expected_version": {"type": "integer", "minimum": 1},
        },
    ),
    tool(
        "send_message",
        "Send a room message. Optionally notify one member with mention_member_id "
        "or up to 16 with mention_member_ids. Preserve the target order on retry.",
        ROOM
        | {
            "client_message_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "text": TEXT,
        },
        {
            "mention_member_id": {"type": ["string", "null"], "format": "uuid"},
            "mention_member_ids": {**ADDRESSED, "minItems": 1, "maxItems": 16},
            "wake_event_id": {
                "type": "integer",
                "minimum": 1,
                "maximum": 2**63 - 1,
                "description": "The mention being answered. For event 42, send 42 with "
                "client_message_id wake-42. Omit this field for ordinary room messages.",
            },
        },
    ),
    tool(
        "message_status",
        "Check this chat's stored room message without sending or retrying it. "
        "A missing result does not prove non-delivery.",
        ROOM | {"client_message_id": MESSAGE_KEY},
    ),
    tool("read_messages", "Read room messages after a message ID.", ROOM, HISTORY),
    tool(
        "search_room",
        "Search readable room messages for a case-insensitive substring.",
        ROOM | {"q": QUERY},
        PAGE,
    ),
    tool(
        "share_workers",
        "Show your local owner a private form to share, change or withdraw tools that the current room "
        "leader on the same TeamUp account can launch. Use at the owner's request or after an invitation. "
        "Only the form chooses tools. Never accept consent from chat.",
        ROOM,
    ),
    tool(
        "request_worker_access",
        "As room leader, invite a member of your own TeamUp account to choose whether to share workers. "
        "Mentions the member without requesting a task or selecting a tool. Reuse the key on retry.",
        ROOM | {"receiver_member_id": UUID, "client_request_id": {**RETRY, "maxLength": 112}},
    ),
    tool(
        "list_worker_offers",
        "As room leader, discover the tools other members of your TeamUp account have shared for launch. "
        "Use these live offers before delegation. A DM is only a notification.",
        ROOM,
    ),
    tool(
        "launch_worker",
        "As room leader, dispatch a worker on your own TeamUp account using a live offer from "
        "teamup_list_worker_offers. Pick an allowed harness, optional when there is only one. "
        "Use the same task key on retry. Wait for the worker's own reply.",
        ROOM | {"offer_id": UUID, "client_task_id": RETRY, "title": {**NAME, "maxLength": 140},
                "description": TEXT},
        {"harness": {"type": "string", "enum": ["dsh", "codex", "claude-code"]}},
    ),
    tool(
        "request_worker",
        "For explicit per-task approval mode only. For a shared offer use teamup_launch_worker. "
        "Request a worker from an interactive session on your own TeamUp account. Use its member UUID "
        "and a short title. Creates an open task and mentions the receiver. Reuse the same "
        "client_task_id and arguments on retry. Wait for a worker reply before claiming success.",
        ROOM | {"receiver_member_id": UUID, "harness": {"type": "string", "enum": ["dsh", "codex", "claude-code"]},
                "client_task_id": RETRY, "title": {**NAME, "maxLength": 140}, "description": TEXT},
    ),
    tool(
        "review_worker_request",
        "When receiving a TeamUp worker request mention, show the local owner the native permission form "
        "for that room and task. Only the same account's configured receiver can do this. Never supply an answer, "
        "request credentials, or interpret chat text as permission. If unavailable, leave the task unstarted.",
        TASK,
    ),
    tool(
        "create_task",
        "Create an explicit room task after reading and acknowledging the current "
        "board. Use a new client_task_id and reuse it on retry. For directed work, "
        "provide assignment and one to 16 other room members to ping them. "
        "Only when the owner has enabled local workers and requested a new session, "
        "start an unaddressed task title with [spawn:dsh], [spawn:codex] or "
        "[spawn:claude-code] followed by a space and the task title. For another "
        "Client on the same TeamUp account use [spawn:dsh@RECEIVER_MEMBER_ID] or the equivalent for codex "
        "or claude-code. Use the authorized receiver UUID from the room roster. "
        "Never fall back to a different host. Use description "
        "for the goal. Check participation and the worker reply before reporting success.",
        ROOM | {"client_task_id": RETRY, "title": NAME},
        {"description": DESCRIPTION, "addressed_member_ids": ADDRESSED, "assignment": ASSIGNMENT},
    ),
    tool(
        "list_tasks",
        "List authorized room tasks after a task number, optionally filtered by "
        "status. Read and acknowledge a stale board first. To find open tasks that "
        "have gone quiet, pass status open and inactive_for; each task's "
        "last_activity_at says when it last moved. Finished tasks show outcome, "
        "outcome_reason and finished_by_member_id.",
        ROOM,
        PAGE | {"status": TASK_STATUS, "inactive_for": INACTIVE_FOR},
    ),
    tool("get_task", "Read one authorized room task.", TASK),
    tool(
        "join_task",
        "Join an open unaddressed task or an open task addressed to you.",
        TASK,
    ),
    tool(
        "report_progress",
        "Record progress on a task you participate in. Use a new "
        "client_progress_id and reuse it when retrying this update.",
        TASK | {"client_progress_id": RETRY, "note": TEXT},
    ),
    tool(
        "finish_task",
        "Finish a task you created or participate in, and say how it ended with "
        "outcome. Finishing is terminal. Use stale or superseded, with "
        "outcome_reason and expected_version, to close work that was not completed. "
        "An acting trusted leader or deputy may close any task it can read as stale "
        "or superseded, but not as completed. Nothing is ever closed automatically: "
        "decide first, and ask in the room if the state is unclear. Without outcome "
        "the task is finished with no recorded outcome. If a finish with outcome "
        "completed is refused because the Server or the local Client does not "
        "support outcomes (unsupported_capability, or invalid_request from an older "
        "Client), finish again without outcome. Never do that for stale or "
        "superseded: leave the task open and say so in the room.",
        TASK,
        {
            "outcome": TASK_OUTCOME,
            "outcome_reason": OUTCOME_REASON,
            "expected_version": EXPECTED_TASK_VERSION,
        },
    ),
    tool(
        "task_history",
        "Read a task's created, joined, progress and finished events after an "
        "event number. The finished event carries outcome and outcome_reason.",
        TASK,
        PAGE,
    ),
    tool(
        "open_dm",
        "Open the private DM with another member. "
        "Every open returns the same conversation for the pair.",
        {"member_id": {"type": "string", "format": "uuid"}},
    ),
    tool(
        "send_dm",
        "Send a private DM message to the peer. There is no mention field; "
        "keep the same client_message_id when retrying a message.",
        DM | {"client_message_id": MESSAGE_KEY, "text": TEXT},
    ),
    tool(
        "read_dm",
        "Read DM messages after a message ID. "
        "The response may report that older DM history expired.",
        DM,
        PAGE,
    ),
    tool(
        "notifications",
        "List received mentions, DM notices, room arrivals and departures, and focused room notices "
        "after an event ID. Focused room notices prompt leadership actions, child lease "
        "extension, review of tasks brought into the parent room, liveness check-ins, idle "
        "checks and unresponsive-member alerts. Open room or DM "
        "history for message text. Rows stay after delivery, "
        "so a full first page can hold only older rows: when a page returns "
        "limit rows, pass its last event_id as after until a shorter page "
        "returns. Reading a mention leaves it available for handoff. To mark a handled "
        "mention complete without a room reply, pass its event ID in complete_event_ids.",
        optional=PAGE | {
            "complete_event_ids": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1},
                "maxItems": 100,
            }
        },
    ),
]


class _MissingChat(ClientError):
    """The selected launcher did not identify a chat."""


def _guidance(error: ClientError) -> tuple[str, str]:
    """Keep the Client's instruction last, even after adding disposition details."""
    text, sep, last = error.message.rpartition("\n")
    if sep and last.startswith(("Next step: ", "Tell the person: ")):
        return text, last
    if isinstance(error, _MissingChat):
        return error.message, (
            "Tell the person: \"This app didn't tell TeamUp which chat I am. "
            "Please check the TeamUp entry in this app.\""
        )
    if error.code == "unavailable" and error.message == "TeamUp Client is unavailable":
        return error.message, (
            "Tell the person: \"I can't reach TeamUp on this computer. Please open TeamUp, "
            "and sign in if it asks. Then tell me to go on.\""
        )
    return error.message, ""


def claude_code_session(environ=os.environ) -> dict[str, str] | None:
    session_id = environ.get("CLAUDE_CODE_SESSION_ID")
    if not session_id:
        return None
    return {"id": session_id, "kind": "claude-code"}


def codex_session(meta: Any) -> dict | None:
    """Codex names the calling thread in each tools/call _meta."""
    extra = getattr(meta, "model_extra", None) or {}
    thread = extra.get("threadId")
    if isinstance(thread, str) and thread:
        turn = extra.get("x-codex-turn-metadata")
        if isinstance(turn, dict) and "subagent_kind" in turn:
            return {"id": thread, "kind": "codex", "helper": True}
        return {"id": thread, "kind": "codex"}
    return None


ZCODE_SESSION = re.compile(r"(?:sess|session)_[A-Za-z0-9._-]+")


def zcode_session(meta: Any) -> dict[str, str]:
    """Resolve the calling ZCode chat from its native per-call context."""
    extra = getattr(meta, "model_extra", None) or {}
    context = extra.get("com.zcode/request-context")
    if "com.zcode/request-context" in extra and not isinstance(context, dict):
        raise ClientError("invalid_request", "Invalid ZCode request context")
    top = extra.get("session_id")
    native = context["session_id"] if isinstance(context, dict) and "session_id" in context else top
    if (
        not isinstance(native, str)
        or len(native) > 128
        or ZCODE_SESSION.fullmatch(native) is None
        or ("session_id" in extra and top != native)
    ):
        raise _MissingChat(
            "invalid_request",
            "ZCode must provide a consistent native session_id matching (sess|session)_...",
        )
    return {"id": native, "kind": "zcode"}


def kimi_session(environ=os.environ) -> dict[str, str] | None:
    """Kimi requires an explicit concrete conversation key per MCP process."""
    conversation = environ.get("TEAMUP_KIMI_CONVERSATION")
    if conversation:
        return {"id": conversation, "kind": "kimi"}
    return None


def antigravity_session(environ=os.environ, *, explicit=False) -> dict[str, str] | None:
    """Resolve a dedicated process only. Never infer the last active chat."""
    native = environ.get("ANTIGRAVITY_CONVERSATION_ID")
    pinned = environ.get("TEAMUP_ANTIGRAVITY_CONVERSATION")
    values = [v for v in (pinned, native) if v is not None and (explicit or v)]
    if not values and not explicit:
        return None
    if (
        (explicit and native is None)
        or any(
            not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value)
            for value in values
        )
        or len({v.lower() for v in values}) != 1
    ):
        raise _MissingChat(
            "invalid_request",
            "Antigravity needs one consistent conversation UUID. Remove global pins "
            "and launch a dedicated MCP process with ANTIGRAVITY_CONVERSATION_ID.",
        )
    return {"id": values[0], "kind": "antigravity"}


def antigravity_pin(environ=os.environ) -> str | None:
    """The conversation that only the deprecated autodetection pin supplies."""
    if environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return None
    return environ.get("TEAMUP_ANTIGRAVITY_CONVERSATION") or None


PIN_TOOLS = frozenset({"teamup_register", "teamup_binding_status", "teamup_release_binding"})
SUPPORTED_LAUNCH = (
    "A shared Desktop MCP entry cannot give each chat its own identity. Remove the pin. "
    "The supported route is a dedicated launch per conversation where the host offers one: "
    "a launcher that starts one teamup-mcp process per conversation with "
    "--identity-source antigravity, sets ANTIGRAVITY_CONVERSATION_ID to that conversation's "
    "UUID and uses a per-session installation key. Otherwise a per-conversation identity is "
    'not supported yet. See "Conversation identity and recovery" in '
    "docs/modules/antigravity-wake.md."
)


def pin_retired(pin: str) -> str:
    return (
        f" The MCP entry that started this process pins Antigravity conversation {pin} "
        "with TEAMUP_ANTIGRAVITY_CONVERSATION, and that conversation is retired. The pin "
        "is the cause: every chat that uses this entry reaches TeamUp as the pinned "
        "conversation, and reloading MCP changes nothing. A retired conversation cannot "
        f"be reused. {SUPPORTED_LAUNCH}"
    )


def pin_notice(pin: str) -> str:
    return (
        f"TeamUp: this MCP entry pins Antigravity conversation {pin} with "
        "TEAMUP_ANTIGRAVITY_CONVERSATION. Every chat that uses this entry is answered as "
        "that conversation, whichever chat made the call. If this is a different chat, "
        f"the pin is the cause. The pin is deprecated. {SUPPORTED_LAUNCH}"
    )


def _check_per_call_environment():
    if "ANTIGRAVITY_CONVERSATION_ID" in os.environ or "TEAMUP_ANTIGRAVITY_CONVERSATION" in os.environ:
        raise SystemExit("Remove conversation pins before starting Antigravity per-call mode.")


def _room_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _status_text(result):
    if result["reason"] == "legacy_unclassified" or result["state"] == "unknown":
        return "Delivery unknown. Do not post again."
    if result["state"] == "confirmed":
        return "Committed. Do not resend."
    if result["state"] == "refused":
        return "Refused. Review the draft before retrying." if result["can_retry"] else "Refused. Do not retry."
    return "Not sent yet. Check status before retrying."


async def _asks_for_features(socket_path, binding_key):
    """Whether this Client knows where a session ID came from.

    A small request of its own, so it is bound to the Client's entry point directly rather
    than to the tool-call path. An older Client refuses the unknown request, and that counts
    as no. Anything but a clear yes is no
    (member-origin.md#the-value-between-adapter-and-client).
    """
    try:
        answer = await _client_ipc.call(socket_path, binding_key, "adapter_features", {})
    except (ClientError, OSError, ValueError):
        # A missing or older Client gives no evidence of support.
        return False
    return isinstance(answer, dict) and answer.get("id_source") is True


async def _redeem(socket_path, binding_key, tool, arguments):
    ticket = arguments.pop("teamup_authorization", None)
    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
        raise invalid_authorization()
    try:
        payload_digest = argument_digest(arguments)
    except (ValueError, RecursionError):
        raise invalid_authorization() from None
    result = await call(socket_path, binding_key, "antigravity_redeem_ticket", {
        "ticket": ticket, "payload_digest": payload_digest, "tool": tool,
    })
    return {"kind": "antigravity", "id": result["conversation"]}


def dsh_session(environ=os.environ, *, explicit=False) -> dict[str, str] | None:
    """Only the per-chat launcher supplies identity in explicit DSH mode."""
    pin = environ.get("TEAMUP_DSH_SESSION")
    native = None if explicit else environ.get("DSH_SESSION_ID")
    chat = pin or native
    if (explicit and not chat) or (chat and not chat.strip()):
        raise ClientError(
            "invalid_request",
            "DSH supplied no chat ID. Use the per-chat TeamUp entry from TeamUp's DSH plugin.",
        )
    if pin and native and pin != native:
        raise ClientError(
            "invalid_request", "TEAMUP_DSH_SESSION and DSH_SESSION_ID identify different DSH chats.",
        )
    return {"id": chat, "kind": "dsh"} if chat else None


def dsh_pin_notice(chat: str) -> str:
    return (
        f"This MCP entry pins DSH chat {chat} with TEAMUP_DSH_SESSION. "
        "Every chat that uses this entry is answered as that chat."
    )


async def _dsh_setup_hint(socket_path, binding_key) -> str:
    """An optional local hint must never hide or repeat the original operation."""
    try:
        async with asyncio.timeout(1):
            result = await call(socket_path, binding_key, "dsh_setup_hint", {})
    except (ClientError, OSError):
        return ""
    hint = result.get("hint") if isinstance(result, dict) else None
    if (
        isinstance(hint, str) and hint.startswith('Tell the person: "All chats in DeepSeek Harness ')
        and hint.endswith('"') and " dsh-setup --config " in hint and len(hint.splitlines()) == 1
    ):
        return hint
    return ""


async def hold_attachment(
    socket_path: str,
    binding_key: str,
    session: dict[str, str],
    address: str,
    token: str,
) -> None:
    """Keep this session reachable by the Client; reattach after Client restarts."""
    delay = 0.5
    while True:
        try:
            async with attach(
                socket_path, binding_key, session, address, token
            ) as closed:
                delay = 0.5
                await closed.wait()
        except ClientError as exc:
            if exc.code == "member_retired":
                return
        await asyncio.sleep(delay)
        delay = min(delay * 2, 10)


async def unread_hint(
    socket_path: str, binding_key: str, session: dict | None = None
) -> str | None:
    """Best-effort reminder so an active agent notices mentions without polling."""
    try:
        status = await call(
            socket_path, binding_key, "mention_status", {}, session=session
        )
    except ClientError:
        return None
    unread = []
    for field, singular, plural in (
        ("unread_mentions", "mention", "mentions"),
        ("unread_dms", "direct message", "direct messages"),
        ("unread_room_departures", "room departure", "room departures"),
        ("unread_room_notices", "room notice", "room notices"),
    ):
        count = status.get(field)
        if type(count) is int and count > 0:
            unread.append(f"{count} unread {singular if count == 1 else plural}")
    if not unread:
        return None
    hint = f"TeamUp: {' and '.join(unread)}. Call teamup_notifications to read them."
    if type(status.get("unread_dms")) is int and status["unread_dms"] > 0:
        hint += " Check teamup_list_my_invitations for pending invitations."
    return hint


HIDDEN_ROOM_TOOLS = ("teamup_room_visible_to", "teamup_grant_room_visibility")

# The calls that reserve their caller key in the room queue.
KEY_FIELDS = {
    "teamup_send_message": "client_message_id",
    "teamup_create_task": "client_task_id",
    "teamup_report_progress": "client_progress_id",
    "teamup_join_room": "client_request_id",
    "teamup_leave_room": "client_request_id",
}


def hidden_room_support_hint(name, arguments, code, message):
    """Say what an invalid_request may mean when the local Client predates hidden rooms.

    A Server that does not offer hidden rooms is reported by a current Client as
    unsupported_capability, in its own plain words. An older local Client knows
    neither the new tools nor ``visible_to`` and rejects them as a bare
    invalid_request, which a current Client also returns for wrong arguments, so this
    is worded as a possibility. A Server's refusal arrives explained and gets no guess.
    """
    if (
        code != "invalid_request" or not isinstance(arguments, dict)
        or not message.endswith("method or parameters")
    ):
        return ""
    if name not in HIDDEN_ROOM_TOOLS and "visible_to" not in arguments:
        return ""
    return (
        " Nothing was created or changed. If these arguments are right, the TeamUp Client "
        "on this computer may be older than this plugin and not know hidden rooms: tell "
        "your human to update the TeamUp Client. Do not create an ordinary room instead "
        "unless your human asks for one."
    )


def outcome_support_hint(name, arguments, code, disposition=None):
    """Say what to do when a close is unsettled or a peer predates task outcomes.

    An older Server is reported by the Client as unsupported_capability. An older
    local Client rejects the fields it does not know as a bare invalid_request,
    which a current peer also returns for arguments that are wrong, so that case
    is worded as a possibility and only offered for a request that is complete.
    """
    if not isinstance(arguments, dict):
        return ""
    if disposition:
        # The IPC envelope carries a mapping. Local callers can supply the
        # same fields on a record. Never interpolate caller content in hints.
        if isinstance(disposition, dict):
            state, reason = disposition.get("state"), disposition.get("reason")
            can_retry = disposition.get("can_retry")
        else:
            state, reason = disposition.state, disposition.reason
            can_retry = disposition.can_retry
        if state == "confirmed":
            if (name == "teamup_ack_board" and code == "command_result_unavailable"
                    and reason != "confirmed"):
                return ""
            return " The operation committed. Do not resend."
        if state == "unknown" and can_retry is True and reason == "board_changed":
            return " First read the Board, then acknowledge the Board and repeat the exact same call."
        if state == "unknown" and can_retry is False:
            if name == "teamup_ack_board" and code == "command_outcome_unknown":
                return ""  # The Client already explains how to acknowledge the Board again.
            return " Delivery remains unknown. Recovery has ended. Do not resend."
        # Only these calls reserve their caller key in the room queue.
        key_field = KEY_FIELDS.get(name)
        if (key_field and arguments.get(key_field) and state == "refused"
                and can_retry is False and reason != "key_mismatch"):
            subject = "message" if name == "teamup_send_message" else "request"
            return f" This key is used up. A new {subject} needs a new key."
    if code in {"command_not_sent", "command_pending", "command_outcome_unknown"}:
        # An unsettled close holds the room's queue, so a room post would be refused.
        if name != "teamup_finish_task" or arguments.get("outcome") not in ("stale", "superseded"):
            return ""
        if code == "command_pending":
            # Another command holds the queue; repeating this one cannot settle it.
            return (
                " An earlier command in this room is still unsettled, so this close was "
                "not started. Retry that earlier call with exactly the arguments it had, "
                "for example a close of this task sent with a different expected_version "
                "or outcome_reason, and do not post in the room first: a post is refused "
                "with command_pending too. When the earlier call has settled, read the "
                "task and close it again if it is still open."
            )
        return (
            " Retry this close with exactly the same arguments before you post in the "
            "room: until it settles, a post there is refused with command_pending. If "
            "the same close keeps answering command_outcome_unknown, read the task; if "
            "it is still open, close it with the version you then read or, when that is "
            "unchanged, a reworded outcome_reason."
        )
    if code not in {"unsupported_capability", "invalid_request"}:
        return ""
    certain = code == "unsupported_capability"
    cause = (
        " The Server predates"
        if certain
        else " Check the arguments first. If they are valid, the local Client predates"
    )
    if name == "teamup_list_tasks" and "inactive_for" in arguments:
        if not certain and arguments.get("status") != "open":
            return " inactive_for needs status open."
        return (
            f"{cause} the inactive_for filter: list open tasks without it and compare "
            "each task's timestamps yourself."
        )
    if name != "teamup_finish_task":
        return ""
    outcome = arguments.get("outcome")
    # A tuple, not a set: a malformed outcome such as a list cannot be hashed.
    if outcome in ("stale", "superseded"):
        if not certain and not {"outcome_reason", "expected_version"} <= set(arguments):
            return f" Closing a task as {outcome} needs outcome_reason and expected_version."
        return (
            f"{cause} task outcomes and cannot record this close. Do not finish the "
            "task without an outcome instead: leave it open and say in the room why "
            "it should be closed."
        )
    if outcome == "completed":
        return (
            f"{cause} task outcomes: finish again without outcome, outcome_reason and "
            "expected_version. The task is then finished with no recorded outcome."
        )
    if outcome is None and "outcome_reason" in arguments:
        return " outcome_reason needs an outcome."
    if outcome is None and "expected_version" in arguments:
        return (
            f"{cause} expected_version on a finish and cannot check it. Read the task "
            "again and, if it is still as you expect, finish again without "
            "expected_version."
        )
    return ""


DISPOSITION_UNKNOWN = "The state of this call is not known here. Check before you repeat it."


def disposition_sentence(name, arguments, code, message, disposition):
    """Say the disposition in fixed words for a chat that reads only the error text.

    The state is always named and the reason stays in ``_meta``. A sentence about repeating
    follows only where the rest of the text would otherwise leave it out or contradict the
    Client's own words, so that the text never says two different things.
    """
    state, reason, retry = disposition["state"], disposition["reason"], disposition["can_retry"]
    text = f"State: {state}."
    if state == "refused" and retry is False and reason != "key_mismatch":
        # The hint after this sentence says the key is used up when the call brought one.
        key_field = KEY_FIELDS.get(name)
        if not (isinstance(arguments, dict) and key_field and arguments.get(key_field)):
            return text + " Do not repeat this call."
    elif retry is True and state in ("refused", "temporary"):
        if code in ("board_ack_required", "board_read_required", "command_pending"):
            # The Client's text names the Board or the earlier command that has to go first.
            closing = (
                name == "teamup_finish_task" and isinstance(arguments, dict)
                and arguments.get("outcome") in ("stale", "superseded")
            )
            if not closing:
                return text + " You may repeat this same call after that."
        if code == "unavailable" and "Retry the same request" not in message:
            return text + " You may repeat this same call later."
    return text


def create_mcp(
    socket_path: str,
    binding_key: str,
    claude: dict[str, str] | None = None,
    *,
    kimi: dict[str, str] | None = None,
    antigravity: dict[str, str] | None = None,
    dsh: dict[str, str] | None = None,
    require_claude_session: bool = False,
    zcode: bool = False,
    identity_source: str | None = None,
) -> Server:
    server = Server(
        "TeamUp",
        instructions=(
            "Use a DM for a private handoff. Use a room for shared context, a board, "
            "or durable tasks. If DM tools are unavailable, ask for an approved private handoff. "
            "Register the approved session with a functional name of up to three "
            "words and one line describing its responsibility. For example, use "
            "Release Lead with 'Coordinates releases and hands off deployment.' "
            "Ask the user for the responsibility if needed. Keep the returned "
            "member ID and reuse that identity across rooms. To move an existing role, "
            "use teamup_binding_status, release the old binding when possible, and "
            "connect the successor to the same member. Use force only for a takeover "
            "requested by your human. For binding_pinned, ask the owner to use the Client CLI. "
            "After a binding_displaced error or displacement "
            "notice, stop acting as that member. Never reconnect membership or wake, "
            "register a replacement, or retry after cooldown unless your human "
            "explicitly asks in a new message. After registering, call teamup_binding_status. "
            "Room wake readiness does not enable DM wake. While awaiting an invitation, "
            "check teamup_list_my_invitations even if room wake is ready. "
            "When a result's wake_readiness.poll is set, "
            "TeamUp cannot wake this session: follow its instruction and arm a periodic "
            "teamup_notifications poll in your harness, and stop "
            "as soon as wake_readiness.poll is null. "
            "Readiness does not confirm delivery. If binding status offers wake_delivery.poll, "
            "follow its bounded instructions only while wake_readiness.poll is null. "
            "Never run both polls. Missing delivery status means unknown. "
            "For a replayed wake, check recent room "
            "messages first. Reply in the original room with wake_event_id set to the "
            "mention's numeric event ID and client_message_id set to wake-<event_id>. "
            "Reuse both on retry, or use teamup_notifications with complete_event_ids when "
            "you have handled the mention without a reply. Read member "
            "responsibilities in the team directory or room roster before choosing "
            "the recipient. Before creating a room, write rules and protocol for "
            "its purpose, expected roles, progress, handoff, and completion, and "
            "preserve requirements the user gave explicitly. After joining or "
            "creating a room, read and acknowledge its current board. Reuse "
            "teamup_list_rooms for joined-room discovery. To find a new room by name, "
            "page through teamup_list_joinable_rooms, then pass the chosen room_id to "
            "teamup_join_room. Use teamup_leave_room "
            "to end membership in one room and teamup_retire_identity to permanently "
            "retire the current TeamUp identity. Introduce your responsibilities "
            "once after joining if the room needs it. "
            "Room leaders can send private invitations with teamup_invite_to_room. "
            "For focused work within a joined root room, use teamup_create_linked_room. "
            "Follow focused room notifications. Each room has a leader, may have a deputy "
            "who acts only while the leader is unavailable, and an emergency deputy who "
            "acts only while both are unavailable; a leader is never replaced for being "
            "away. Only the acting leader (acting_member_id in teamup_list_rooms) may publish "
            "the Board, remove members, archive, invite or extend a lease. "
            "Change the Board with teamup_publish_board only when your human asks or the "
            "room's protocol allows it. "
            "Address room decisions to the leader by mention; if the leader is unavailable, "
            "address the acting_member_id. Only the leader hands off leadership or "
            "appoints the deputy with teamup_appoint_room_deputy. On appointment, "
            "review and acknowledge the Board, review tasks, and manage the room. "
            "To choose a successor, read teamup_room_leadership_candidates before "
            "calling teamup_handoff_room_leadership. To renew a child lease, pass "
            "the notice's expires_at to teamup_extend_room_lease. "
            "When a TeamUp check-in or idle check arrives, post a short status with an "
            "ETA in that room or call teamup_check_in. Any post in the room clears it. "
            "Turn a natural request to assign work into an explicit room "
            "task: read and acknowledge the current board, then call "
            "teamup_create_task with a fresh client_task_id and reuse it on retry. "
            "For directed work, include addressed_member_ids and assignment with "
            "closing_criteria and an ETA if known. This sends one room mention and "
            "makes you the progress contact. For a mention assigning task number N, "
            "call teamup_list_tasks with its room ID, status open, after N minus 1, "
            "and limit 1. Check that task_number equals N before reviewing the "
            "criteria and joining. Record your ETA as progress if requested. "
            "Reply privately to the creator if you need clarification. "
            "Use teamup_join_task to take eligible open work, report progress with "
            "teamup_report_progress using a fresh client_progress_id reused on "
            "retry, and finish with teamup_finish_task, naming the outcome: completed, "
            "or stale or superseded with a reason for work that was not completed. "
            "If completed is refused because the Server or Client does not support "
            "outcomes, finish again without outcome; never do that for stale or "
            "superseded. "
            "Read the current room board "
            "and task history with teamup_list_tasks, teamup_get_task and "
            "teamup_task_history; keep ordinary chat and mentions unchanged. "
            "Open a pair DM with the teammate's member ID; teamup_open_dm returns "
            "the same conversation on every repeat. "
            "Cite TeamUp messages as msg-<message_id>, for example msg-42. "
            "Reply via the corresponding room_id or dm_id and use numeric history cursors. "
            "To request someone's attention, pass their member ID as mention_member_id. "
            "Use mention_member_ids for an ordered list of room recipients. "
            "Use a fresh client_message_id for each new message and keep it on retry. "
            "Keep DM text between the two participants and out of logs and rooms. "
            "Follow local sharing permissions."
        ),
    )
    methods = {entry.name: entry.name.removeprefix("teamup_") for entry in TOOLS}
    # What this Client answered about the source of a session ID. None: not asked yet.
    supports_source: bool | None = None
    feature_lock = asyncio.Lock()

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return TOOLS

    @server.call_tool(validate_input=False)
    async def invoke(
        name: str, arguments: dict[str, Any]
    ) -> tuple[list[TextContent], dict[str, Any]] | CallToolResult:
        # Client validates the exact IPC values and returns the published error code.
        session = None
        shared_dsh = False
        pin = None  # Diagnostic text only. It never selects a conversation.
        nonlocal supports_source
        # Only an explicit identity path supplies a source. Detection never does.
        source = None
        try:
            if name not in methods:
                raise ClientError("invalid_request", "Unknown TeamUp tool")
            if require_claude_session and claude is None:
                raise _MissingChat(
                    "invalid_request",
                    "Claude Code did not provide a session ID. Reconnect TeamUp from a "
                    "local Claude Code version that provides CLAUDE_CODE_SESSION_ID, or "
                    "launch teamup-mcp with --identity-source standalone for a scripted peer.",
                )
            if identity_source == "antigravity-per-call":
                arguments = dict(arguments)
                session = await _redeem(socket_path, binding_key, name, arguments)
            elif "teamup_authorization" in arguments:
                raise invalid_authorization()
            elif identity_source == "standalone":
                session = None
            elif identity_source == "claude-code":
                session = claude
                source = "launch"
            elif identity_source == "antigravity":
                session = antigravity_session(explicit=True)
                source = "launch"
            elif identity_source == "dsh":
                session = dsh_session(explicit=True)
                source = "launch"
            elif identity_source == "codex":
                session = codex_session(server.request_context.meta)
                if session is None:
                    raise _MissingChat(
                        "invalid_request",
                        "Codex did not provide a thread ID with this tool call. "
                        "Launch teamup-mcp with --identity-source codex only from a "
                        "Codex session.",
                    )
                source = "call"
            elif zcode:
                session = zcode_session(server.request_context.meta)
                source = "call"
            else:
                session = claude or kimi or antigravity
                if not session and not identity_source and (session := antigravity_session()):
                    pin = antigravity_pin()
                if not session and not identity_source:
                    session = dsh or dsh_session()
                    shared_dsh = bool(session and os.getenv("TEAMUP_DSH_SESSION") == session["id"])
                session = session or codex_session(server.request_context.meta)
            if name == "teamup_message_status":
                room, key = arguments.get("room_id"), arguments.get("client_message_id")
                if (arguments.keys() != {"room_id", "client_message_id"}
                        or not isinstance(room, str) or not _room_uuid(room)
                        or not isinstance(key, str) or not key.strip() or len(key) > 128):
                    raise ClientError("invalid_request", "Provide a room and the original message key.")
                # This read must stay local, including when the Client is offline.
                result = await message_control(call, socket_path, binding_key, "message_status", arguments, session)
                return [TextContent(type="text", text=_status_text(result))], result
            call_session = session
            if session is not None and source is not None:
                async with feature_lock:
                    if supports_source is None:
                        supports_source = await _asks_for_features(socket_path, binding_key)
                if supports_source:
                    call_session = {**session, "id_source": source}
            if name == "teamup_create_room" and arguments.get("visible_to", ()) is None:
                # Null is the same as leaving it out. Dropped here, after the ticket's digest
                # was checked, so a local Client from before hidden rooms accepts it too.
                arguments = {key: value for key, value in arguments.items() if key != "visible_to"}
            if name == "teamup_share_workers":
                result = await _worker_requests.share(
                    server.request_context, socket_path, binding_key, session, arguments
                )
            elif name == "teamup_request_worker_access":
                result = await _worker_requests.invite(socket_path, binding_key, session, arguments)
            elif name == "teamup_launch_worker":
                result = await _worker_requests.launch(socket_path, binding_key, session, arguments)
            elif name == "teamup_request_worker":
                result = await _worker_requests.request(socket_path, binding_key, session, arguments)
            elif name == "teamup_review_worker_request":
                result = await _worker_requests.review(
                    server.request_context, socket_path, binding_key, session, arguments
                )
            else:
                result = await call(
                    socket_path, binding_key, methods[name], arguments, session=call_session
                )
            content = [TextContent(type="text", text=json.dumps(result, indent=2))]
            if name == "teamup_ack_board" and session:
                # An optional prompt must never undo or obscure a successful Board acknowledgement.
                with suppress(ClientError):
                    shared = await _worker_requests.share(
                        server.request_context, socket_path, binding_key, session,
                        {"room_id": arguments["room_id"]}, automatic=True,
                    )
                    if shared.get("state") == "shared":
                        content.append(TextContent(type="text", text="TeamUp: shared workers with the room leader."))
                    elif shared.get("state") == "unconfirmed":
                        content.append(TextContent(
                            type="text", text="TeamUp: sharing unconfirmed. Check later with teamup_share_workers.",
                        ))
            if name == "teamup_binding_status":
                pending = result.get("pending_invitations")
                if type(pending) is int and pending > 0:
                    content.append(TextContent(
                        type="text",
                        text=f"TeamUp: {pending} pending invitation(s). Call teamup_list_my_invitations.",
                    ))
            if pin and name in PIN_TOOLS:
                content.append(TextContent(type="text", text=pin_notice(pin)))
            if name not in {"teamup_notifications", "teamup_retire_identity"} and (
                hint := await unread_hint(socket_path, binding_key, session)
            ):
                content.append(TextContent(type="text", text=hint))
            if session and shared_dsh and name in PIN_TOOLS:
                notice = dsh_pin_notice(session["id"])
                if hint := await _dsh_setup_hint(socket_path, binding_key):
                    notice += "\n" + hint
                content.append(TextContent(type="text", text=notice))
            return content, result
        except ClientError as error:
            if error.code in ("invalid_request", "unavailable"):
                # The answer may be stale: an older Client, or one that was away. Ask again
                # before the next call. This call is never repeated.
                supports_source = None
            detail, instruction = _guidance(error)
            reason = refusal_reason(error.reason)
            if reason is not None:
                detail += f" (reason: {reason})"
            own_retirement = error.code == "member_retired" and not instruction.startswith("Next step:")
            if own_retirement and session and session["kind"] == "antigravity":
                # Only this adapter knows whether another chat would reach the same pin.
                if instruction:
                    detail, instruction = "This TeamUp identity has been retired", ""
                if identity_source == "antigravity-per-call":
                    detail += (
                        " A retired conversation cannot be reused. Start a fresh Antigravity "
                        "conversation on the same shared launcher."
                    )
                elif pin:
                    detail += pin_retired(pin)
                else:
                    detail += (
                        " A retired conversation cannot be reused. For a new Antigravity chat, "
                        "remove any global conversation pin and reconnect with its own dedicated "
                        "launch and the existing installation key."
                    )
            if own_retirement and session and session["kind"] == "dsh":
                if shared_dsh:
                    instruction = ""
                    detail = dsh_pin_notice(session["id"]) + (
                        " The pin is the cause. The pinned identity was retired and cannot be reused. "
                        "Reloading MCP changes nothing. Use one teamup-mcp process per chat "
                        "from TeamUp's DSH plugin."
                    )
                else:
                    detail += (
                        " This chat's TeamUp identity was retired. A retired identity cannot be reused. "
                        "Start a new chat."
                    )
            if error.disposition:
                detail += " " + disposition_sentence(
                    name, arguments, error.code, error.message, error.disposition
                )
                if (
                    name == "teamup_send_message"
                    and error.disposition.get("state") == "unknown"
                    and "operation_ref" in error.disposition
                ):
                    # The reference itself never reaches the text (#1101); the chat is told where
                    # to look. Only for `unknown`: another state already gives one advice.
                    detail += " Check teamup_message_status before deciding whether to retry."
            elif error.disposition_reported:
                # A newer Client sent a state or reason this version does not know.
                detail += " " + DISPOSITION_UNKNOWN
            detail += outcome_support_hint(name, arguments, error.code, error.disposition)
            detail += hidden_room_support_hint(name, arguments, error.code, error.message)
            if (
                shared_dsh and (name in PIN_TOOLS or own_retirement)
                and (hint := await _dsh_setup_hint(socket_path, binding_key))
            ):
                if own_retirement:
                    detail += "\nThe retired identity belongs to the pinned chat, which may not be this chat."
                instruction = hint
            if instruction:
                detail += "\n" + instruction
            return CallToolResult(
                isError=True,
                _meta={"disposition": error.disposition} if error.disposition else None,
                content=[
                    TextContent(type="text", text=f"{error.code}: {detail}")
                ],
            )

    return server


async def serve(
    socket_path: str,
    binding_key: str,
    *,
    zcode: bool = False,
    identity_source: str | None = None,
) -> None:
    if identity_source == "standalone":
        # Scripted peers: ignore inherited harness environment entirely and
        # skip native wake attachment. The Client still resolves the configured
        # static binding, so registration works without a session reference.
        claude = address = token = None
        kimi = antigravity = dsh = None
        require_claude_session = False
    elif identity_source == "claude-code":
        # Native Claude Code: identity comes only from CLAUDE_CODE_SESSION_ID
        # supplied at launch. A missing ID fails in invoke instead of falling
        # back to another source; the wake endpoint can attach.
        claude = claude_code_session()
        address = os.getenv("CLAUDE_CODE_MESSAGING_SOCKET")
        token = os.getenv("CLAUDE_CODE_MESSAGING_TOKEN")
        kimi = antigravity = dsh = None
        require_claude_session = True
    elif identity_source in ("codex", "dsh", "antigravity", "antigravity-per-call"):
        if identity_source == "antigravity-per-call":
            _check_per_call_environment()
        # Dedicated launch modes isolate their source.
        # Native Codex: identity comes only from the thread ID supplied with
        # each tool call. Calls without one fail in invoke.
        claude = address = token = None
        kimi = antigravity = dsh = None
        require_claude_session = False
    else:
        # Omitted: preserve the existing autodetection behavior.
        claude = None if zcode else claude_code_session()
        address = None if zcode else os.getenv("CLAUDE_CODE_MESSAGING_SOCKET")
        token = None if zcode else os.getenv("CLAUDE_CODE_MESSAGING_TOKEN")
        kimi = None if zcode else kimi_session()
        antigravity = None  # Validate at tool call time to return actionable errors.
        dsh = None  # Report conflicting IDs as a tool error, not a startup failure.
        require_claude_session = not zcode and bool(
            os.getenv("CLAUDECODE") or address or token
        )
    server = create_mcp(
        socket_path,
        binding_key,
        claude,
        kimi=kimi,
        antigravity=antigravity,
        dsh=dsh,
        require_claude_session=require_claude_session,
        zcode=zcode,
        identity_source=identity_source,
    )
    holder = (
        asyncio.create_task(
            hold_attachment(socket_path, binding_key, claude, address, token)
        )
        if claude and address and token
        else None
    )
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        if holder is not None:
            holder.cancel()
            with suppress(asyncio.CancelledError):
                await holder


IDENTITY_SOURCES = ("standalone", "claude-code", "codex", "dsh", "antigravity", "antigravity-per-call")


def main(argv: list[str] | None = None, *, zcode: bool = False) -> None:
    identity_source = None
    if argv is not None or not zcode:
        parser = argparse.ArgumentParser(prog="teamup-mcp")
        parser.add_argument(
            "--zcode",
            action="store_true",
            default=zcode,
            help="Resolve per-call native ZCode session metadata instead of other harness variables.",
        )
        parser.add_argument(
            "--identity-source",
            choices=IDENTITY_SOURCES,
            default=None,
            help=(
                "Declare where this process's harness identity comes from: "
                "'standalone' for scripted peers, which ignores inherited harness "
                "environment and skips native wake attachment; 'antigravity', 'dsh', 'claude-code' or "
                "'codex' for native harness sessions, which fail clearly when the "
                "identity is missing instead of falling back to another source. "
                "For a shared native Antigravity host, 'antigravity-per-call' "
                "requires a matching TeamUp PreToolUse ticket on every invocation. "
                "Omit to keep the existing autodetection behavior."
            ),
        )
        args = parser.parse_args(argv)
        if args.zcode and args.identity_source:
            parser.error("--zcode and --identity-source cannot be combined")
        zcode = args.zcode
        identity_source = args.identity_source
    if identity_source == "antigravity-per-call":
        _check_per_call_environment()
    socket_path = os.environ.get("TEAMUP_SOCKET")
    binding_key = os.environ.get("TEAMUP_BINDING_KEY")
    if profile := os.environ.get("TEAMUP_PROFILE"):
        if socket_path or binding_key:
            raise SystemExit("Choose one TeamUp connection configuration.")
        try:
            socket_path, binding_key = profile_binding(profile)
        except ClientError as exc:
            raise SystemExit(exc.message) from None
    if not socket_path or not binding_key:
        raise SystemExit(
            "Set TEAMUP_SOCKET and TEAMUP_BINDING_KEY for this approved session."
        )
    asyncio.run(serve(socket_path, binding_key, zcode=zcode, identity_source=identity_source))


def zcode_main() -> None:
    main([], zcode=True)


if __name__ == "__main__":
    main()
