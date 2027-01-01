"""Agent and owner IPC method signatures and their Server operations."""

import re
from dataclasses import dataclass, field
from functools import partial

from ._protocol import is_integer, is_string, is_uuid, wake_event_from_key

ROLE = partial(is_string, limit=200)
BOARD_TEXT = partial(is_string, limit=8_000)

MESSAGE_KEY = partial(is_string, limit=128)
SEARCH = partial(is_string, require_content=False)
QUERY = partial(is_string, limit=200)
AFTER = partial(is_integer, minimum=0)
BEFORE = partial(is_integer, minimum=1)
POSITIVE = partial(is_integer, minimum=1)
LIMIT = partial(is_integer, minimum=1, maximum=100)
PAGE = {"after": AFTER, "limit": LIMIT}
HISTORY = {"after": AFTER, "before": BEFORE, "limit": LIMIT}
ROOM = {"room_id": is_uuid}
LEADERSHIP = {**ROOM, "leadership_epoch": POSITIVE}
TASK = {**ROOM, "task_id": is_uuid}
DM = {"dm_id": is_uuid}
HISTORY_POLICIES = ("retained", "since_joining")
HANDOFF_MODES = ("choose", "auto", "defer")
TASK_STATUSES = ("open", "finished")
TASK_OUTCOMES = ("completed", "stale", "superseded")
# Fields added by task outcomes (room-tasks.md#task-outcomes). A Server without the
# `task_outcomes` capability rejects them, or ignores the filter.
TASK_FINISH_FIELDS = ("outcome", "outcome_reason", "expected_version")
def _profile_text(value, limit):
    return is_string(value, limit) and value == value.strip() and value.isprintable()


def _username(value):
    return is_string(value, 64) and value == value.strip()


def _visible_to(value):
    """Usernames for a hidden room (room-visibility.md#create); the Server checks each."""
    return isinstance(value, list) and len(value) <= 50 and all(_username(item) for item in value)


def _member_name(value):
    return _profile_text(value, 200) and len(value.split()) <= 3


def _membership_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _history_policy(value):
    return value in HISTORY_POLICIES


def _task_status(value):
    return value in TASK_STATUSES


def _task_outcome(value):
    return value in TASK_OUTCOMES


def _outcome_reason(value):
    return is_string(value, 500) and bool(value.strip())


def _inactive_for(value):
    return is_integer(value, 1, 31_536_000)


def _mention(value):
    return value is None or is_uuid(value)


def _optional_text(value):
    return value is None or BOARD_TEXT(value)


def _assignment(value):
    if value is None:
        return True
    return (
        isinstance(value, dict)
        and value.keys() <= {"closing_criteria", "eta"}
        and BOARD_TEXT(value.get("closing_criteria"))
        and (value.get("eta") is None or MESSAGE_KEY(value["eta"]))
    )


def _event_ids(value):
    return isinstance(value, list) and len(value) <= 100 and all(
        is_integer(event_id, 1, 2**63 - 1) for event_id in value
    )


def _boolean(value):
    return type(value) is bool


def _addresses(value, *, minimum=0, maximum=100):
    return (
        isinstance(value, list)
        and minimum <= len(value) <= maximum
        and all(is_uuid(item) for item in value)
        and len({item.lower() for item in value}) == len(value)
    )


@dataclass(frozen=True)
class Operation:
    verb: str = ""
    route: str = ""
    required: dict = field(default_factory=dict)
    optional: dict = field(default_factory=dict)


OPERATIONS = {
    "register": Operation(
        "POST",
        "/members",
        optional={
            "name": _member_name,
            "description": partial(_profile_text, limit=160),
            "role_description": ROLE,
        },
    ),
    "retire_identity": Operation("POST", "/members/me/retire"),
    "find_members": Operation("GET", "/members", optional={"q": SEARCH}),
    "list_rooms": Operation("GET", "/rooms"),
    "list_joinable_rooms": Operation(
        "GET", "/room-directory", optional={"after": is_uuid, "limit": LIMIT}
    ),
    "list_archived_rooms": Operation(
        "GET", "/rooms/archive", optional={"after": is_uuid, "limit": LIMIT}
    ),
    "archive_room": Operation("POST", "/rooms/{room_id}/archive", ROOM),
    "create_room": Operation(
        "POST",
        "/rooms",
        {"name": ROLE},
        {
            "rules": BOARD_TEXT,
            "protocol": BOARD_TEXT,
            "history_policy": _history_policy,
            "visibility": lambda value: value in {"public", "private"},
            "retention_choice": lambda value: value in {"ordinary_backups", "indefinite_archive"},
            "retention_approval_id": is_uuid,
            "visible_to": _visible_to,
        },
    ),
    "create_linked_room": Operation(
        "POST",
        "/rooms/{parent_room_id}/children",
        {"parent_room_id": is_uuid, "name": ROLE, "client_request_id": MESSAGE_KEY},
        {
            "rules": BOARD_TEXT,
            "protocol": BOARD_TEXT,
            "history_policy": _history_policy,
            "visibility": lambda value: value in {"public", "private"},
            "retention_choice": lambda value: value in {"ordinary_backups", "indefinite_archive"},
            "retention_approval_id": is_uuid,
            "visible_to": _visible_to,
        },
    ),
    "list_child_rooms": Operation(
        "GET", "/rooms/{room_id}/children", ROOM, {"after": is_uuid, "limit": LIMIT}
    ),
    "invite_to_room": Operation(
        "POST",
        "",
        {**ROOM, "member_id": is_uuid, "client_request_id": MESSAGE_KEY},
        {"issue_token": lambda value: type(value) is bool},
    ),
    "list_room_invitations": Operation(
        "GET", "/rooms/{room_id}/invitations", ROOM
    ),
    "revoke_room_invitation": Operation(
        "POST",
        "",
        {**ROOM, "invitation_id": is_uuid},
    ),
    "list_my_invitations": Operation("GET", "/invitations"),
    "revive_room": Operation("GET", "/rooms/{room_id}/revive", ROOM, {}),
    "private_retention_policy": Operation("GET", "/rooms/private-retention-policy"),
    "extend_room_lease": Operation(
        "POST",
        "/rooms/{room_id}/lease/extend",
        {
            **ROOM,
            "seconds": partial(is_integer, minimum=1, maximum=3600),
            "expected_expires_at": MESSAGE_KEY,
        },
    ),
    "room_leadership_candidates": Operation(
        "GET", "/rooms/{room_id}/leadership/candidates", ROOM
    ),
    "handoff_room_leadership": Operation(
        "POST",
        "",
        {**LEADERSHIP, "mode": lambda value: value in HANDOFF_MODES},
        {"member_id": is_uuid, "membership_id": _membership_id, "leave": lambda value: type(value) is bool},
    ),
    "appoint_room_deputy": Operation(
        "POST",
        "/rooms/{room_id}/leadership/deputy",
        {**LEADERSHIP, "member_id": is_uuid, "membership_id": _membership_id},
    ),
    "room_trusted_pool": Operation("GET", "/rooms/{room_id}/trusted-pool", ROOM),
    "room_visible_to": Operation("GET", "/rooms/{room_id}/visible-to", ROOM),
    "grant_room_visibility": Operation(
        "POST", "/rooms/{room_id}/visible-to", {**ROOM, "username": _username}
    ),
    "propose_trusted_pool_change": Operation(
        "POST",
        "/rooms/{room_id}/trusted-pool/proposals",
        {**ROOM, "policy_revision": POSITIVE},
        {
            "add_owner_ids": lambda value: isinstance(value, list) and len(value) <= 50 and all(is_uuid(item) for item in value),
            "remove_owner_ids": lambda value: isinstance(value, list) and len(value) <= 50 and all(is_uuid(item) for item in value),
        },
    ),
    "confirm_room_leadership": Operation(
        "POST", "", LEADERSHIP
    ),
    "check_in": Operation(
        "POST",
        "/rooms/{room_id}/check-in",
        {**ROOM, "status": partial(is_string, limit=280)},
        {"eta": lambda value: value is None or partial(is_string, limit=64)(value)},
    ),
    "join_room": Operation(
        "POST",
        "/rooms/{room_id}/join",
        ROOM,
        {
            "client_request_id": MESSAGE_KEY,
            "invitation_id": is_uuid,
            "invitation_token": partial(is_string, limit=256),
        },
    ),
    "leave_room": Operation("POST", "/rooms/{room_id}/leave", ROOM, {"client_request_id": MESSAGE_KEY}),
    "list_room_members": Operation("GET", "/rooms/{room_id}/members", ROOM),
    "list_worker_offers": Operation("GET", "/rooms/{room_id}/worker-offers", ROOM),
    "publish_worker_offer": Operation("POST", "/rooms/{room_id}/worker-offers", {
        **LEADERSHIP, "offer_id": is_uuid, "leader_member_id": is_uuid,
        "receiver_membership_id": _membership_id, "leader_membership_id": _membership_id,
        "harnesses": lambda v: isinstance(v, list) and 1 <= len(v) <= 3
        and all(kind in ("codex", "dsh", "claude-code") for kind in v) and len(v) == len(set(v)),
        "remaining": partial(is_integer, minimum=0, maximum=32),
        "max_followups": partial(is_integer, minimum=0, maximum=1000),
        "lease_seconds": partial(is_integer, minimum=0, maximum=60),
    }),
    "remove_room_member": Operation(
        "POST",
        "/rooms/{room_id}/members/{member_id}/remove",
        {**ROOM, "member_id": is_uuid, "membership_id": _membership_id},
    ),
    "get_board": Operation("GET", "/rooms/{room_id}/board", ROOM),
    "ack_board": Operation(
        "POST", "/rooms/{room_id}/board/ack", {**ROOM, "version": POSITIVE}
    ),
    "publish_board": Operation(
        "POST",
        "",
        {**ROOM, "rules": BOARD_TEXT, "protocol": BOARD_TEXT, "expected_version": POSITIVE},
    ),
    "message_status": Operation(required={**ROOM, "client_message_id": MESSAGE_KEY}),
    "send_message": Operation(
        required={**ROOM, "client_message_id": MESSAGE_KEY, "text": BOARD_TEXT},
        optional={
            "wake_event_id": partial(is_integer, minimum=1, maximum=2**63 - 1),
            "mention_member_id": _mention,
            "mention_member_ids": partial(_addresses, minimum=1, maximum=16),
        },
    ),
    "read_messages": Operation("GET", "/rooms/{room_id}/messages", ROOM, HISTORY),
    "search_room": Operation(
        "GET", "/rooms/{room_id}/search", {**ROOM, "q": QUERY}, PAGE
    ),
    "create_task": Operation(
        "POST",
        "/rooms/{room_id}/tasks",
        {**ROOM, "client_task_id": MESSAGE_KEY, "title": ROLE},
        {
            "description": _optional_text,
            "addressed_member_ids": _addresses,
            "assignment": _assignment,
        },
    ),
    "list_tasks": Operation(
        "GET",
        "/rooms/{room_id}/tasks",
        ROOM,
        {**PAGE, "status": _task_status, "inactive_for": _inactive_for},
    ),
    "get_task": Operation("GET", "/rooms/{room_id}/tasks/{task_id}", TASK),
    "join_task": Operation("POST", "/rooms/{room_id}/tasks/{task_id}/join", TASK),
    "report_progress": Operation(
        "POST",
        "/rooms/{room_id}/tasks/{task_id}/progress",
        {**TASK, "client_progress_id": MESSAGE_KEY, "note": BOARD_TEXT},
    ),
    "finish_task": Operation(
        "POST",
        "/rooms/{room_id}/tasks/{task_id}/finish",
        TASK,
        {
            "outcome": _task_outcome,
            "outcome_reason": _outcome_reason,
            "expected_version": POSITIVE,
        },
    ),
    "task_history": Operation(
        "GET", "/rooms/{room_id}/tasks/{task_id}/events", TASK, PAGE
    ),
    "open_dm": Operation("POST", "/dms", {"member_id": is_uuid}),
    "send_dm": Operation(
        "POST",
        "/dms/{dm_id}/messages",
        {**DM, "client_message_id": MESSAGE_KEY, "text": BOARD_TEXT},
    ),
    "read_dm": Operation("GET", "/dms/{dm_id}/messages", DM, PAGE),
    "notifications": Operation(optional={**PAGE, "complete_event_ids": _event_ids}),
    "binding_status": Operation(),
    # Answered by the Client alone, before any parameter or identity check
    # (member-origin.md#the-value-between-adapter-and-client). Never a tool.
    "adapter_features": Operation(),
    "connect_binding": Operation(required={"member_id": is_uuid}, optional={"force": _boolean, "connect_wake": _boolean}),
    "release_binding": Operation(),
    "release_wake": Operation(),
    "connect_wake": Operation(),
    "turn_settled": Operation(required={"outcome": lambda value: value in ("completed", "interrupted")}),
    "mention_status": Operation(),
}
OPERATIONS["register_session"] = OPERATIONS["register"]

SESSION_KEY = partial(is_string, limit=128)


def _uuids(value):
    return (
        isinstance(value, list)
        and len(value) <= 100
        and all(is_uuid(item) for item in value)
    )


IDENTITY = {"harness_instance_id": SESSION_KEY, "session_key": SESSION_KEY}
# All agent operations except Client-internal helpers are published as MCP tools.
# The two composite adapter tools also need per-call identification. Never
# expose the private prompt and answer operations as agent tools.
MCP_TOOL_NAMES = frozenset(
    f"teamup_{method}"
    for method in OPERATIONS.keys() - {
        "register_session", "turn_settled", "mention_status", "publish_worker_offer", "adapter_features",
    }
) | {"teamup_request_worker", "teamup_review_worker_request", "teamup_share_workers",
     "teamup_request_worker_access", "teamup_launch_worker"}


TICKET_FIELDS = {
    "tool": lambda v: isinstance(v, str) and v in MCP_TOOL_NAMES,
    "payload_digest": lambda v: isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v) is not None,
}
REDEEM_TICKET = Operation(required={**TICKET_FIELDS, "ticket": SESSION_KEY})
# The ticket grant names the installation; the request cannot.
MINT_TICKET = Operation(
    required={**TICKET_FIELDS, "conversation": is_uuid},
    optional={"tool_call_id": partial(is_string, limit=256)},
)
OWNER_OPERATIONS = {
    "message_status": Operation(required={"operation_ref": is_uuid}),
    "messages": Operation(optional={**IDENTITY, "member_id": is_uuid}),
    "sessions": Operation(),
    "server_address": Operation(),
    # The owner-only status of the worker manager (managed-workers.md#seeing-the-manager).
    "worker_status": Operation(),
    "decide_session": Operation(
        required={
            **IDENTITY,
            "state": lambda value: value in ("approved", "rejected"),
        },
        # The owner's own decision for exactly this session, which is what a proof records.
        optional={"owner_decision": _boolean},
    ),
    # What the owner may record, read again before every question
    # (member-origin.md#the-owners-one-time-call).
    "session_origins": Operation(),
    "record_session_origin": Operation(
        required={
            **IDENTITY,
            "origin": lambda value: value in ("normal", "worker"),
            # The member that the question showed. Never looked up again for the call.
            "expected_member_id": is_uuid,
        },
        optional={"requester_member_id": is_uuid},
    ),
    "set_wake": Operation(required={**IDENTITY, "rooms": _uuids, "senders": _uuids}),
    "set_dm_wake": Operation(
        required={**IDENTITY, "senders": _uuids}, optional={"all_senders": _boolean},
    ),
    "leave_session_room": Operation(required={**IDENTITY, **ROOM}),
    # `visible_to` is required, so this can never create a room that is not hidden.
    "create_hidden_room": Operation(required={
        **IDENTITY, "name": OPERATIONS["create_room"].required["name"], "visible_to": _visible_to,
    }),
    "session_room_visible_to": Operation(required={**IDENTITY, **ROOM}),
    "retire_session": Operation(required=IDENTITY),
    # `discard_credential` confirms that a credential nobody can get back may be deleted.
    "release_session": Operation(
        required=IDENTITY, optional={"owner_override": _boolean, "discard_credential": _boolean},
    ),
    "bind_session": Operation(
        required={**IDENTITY, "member_id": is_uuid},
        optional={"owner_override": _boolean, "force": _boolean, "connect_wake": _boolean},
    ),
}


def valid_params(operation, params):
    if params.get("all_senders") is True and params.get("senders"):
        return False
    if params.get("mention_member_id") is not None and "mention_member_ids" in params:
        return False
    if "outcome_reason" in params and "outcome" not in params:
        return False
    # Closing work without completing it always says why and names the state read.
    if params.get("outcome") in ("stale", "superseded") and not (
        {"outcome_reason", "expected_version"} <= params.keys()
    ):
        return False
    if "inactive_for" in params and params.get("status") != "open":
        return False
    return (
        operation.required.keys() <= params.keys()
        and params.keys() <= operation.required.keys() | operation.optional.keys()
        and all(
            validator(params[name])
            for name, validator in (operation.required | operation.optional).items()
            if name in params
        )
        and (
            "wake_event_id" not in params
            or wake_event_from_key(params["client_message_id"]) == params["wake_event_id"]
        )
    )
