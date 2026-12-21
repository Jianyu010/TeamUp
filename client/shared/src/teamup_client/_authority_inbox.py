"""Local member-token routes for the Client's existing inbox and private APIs."""

from teamup_core import Collaboration, CollaborationError

from ._ipc_operations import OPERATIONS, valid_params
from ._protocol import is_integer, is_uuid


def _require(condition):
    if not condition:
        raise CollaborationError("invalid_request")


def _flag(value):
    _require(type(value) is bool or value in ("true", "false"))
    return value is True or value == "true"


def _page(query) -> tuple[int, int]:
    after, limit = query.get("after", 0), query.get("limit", 50)
    _require(is_integer(after, 0) and is_integer(limit, 1, 100))
    return after, limit


def _number(value):
    _require(value.isascii() and value.isdecimal() and 0 < int(value) < 2**63)
    return int(value)


def _private(core, actor, method, parts, query, body):
    def validate(operation, **route):
        params = query if method == "GET" else body
        _require(route.keys().isdisjoint(params))
        _require(valid_params(OPERATIONS[operation], {**route, **params}))

    match method, parts:
        case "GET", ["invitations"]:
            validate("list_my_invitations")
            return core.list_my_invitations(actor)
        case "GET", ["rooms", room, "invitations"]:
            validate("list_room_invitations", room_id=room)
            return core.list_room_invitations(actor, room.lower())
        case "POST", ["rooms", room, "invitations"]:
            validate("invite_to_room", room_id=room)
            return core.invite_to_room(
                actor,
                room.lower(),
                body["member_id"].lower(),
                body["client_request_id"],
                issue_token=body.get("issue_token", False),
            )
        case "POST", ["rooms", room, "invitations", invitation, "revoke"]:
            validate("revoke_room_invitation", room_id=room, invitation_id=invitation)
            return core.revoke_room_invitation(actor, room.lower(), invitation.lower())
        case "GET", ["dms"]:
            _require(query.keys() <= {"after", "limit"})
            after, limit = query.get("after"), query.get("limit", 50)
            _require(("after" not in query or is_uuid(after)) and is_integer(limit, 1, 100))
            return core.list_dms(actor, after.lower() if after else None, limit)
        case "POST", ["dms"]:
            validate("open_dm")
            return core.open_dm(actor, body["member_id"].lower())
        case "GET", ["dms", dm, "messages"]:
            validate("read_dm", dm_id=dm)
            return core.dm_history(actor, dm.lower(), *_page(query))
        case "POST", ["dms", dm, "messages"]:
            validate("send_dm", dm_id=dm)
            return core.send_dm(actor, dm.lower(), body["client_message_id"], body["text"])
    return None


def request(core: Collaboration, method: str, path: str, actor: str, *,
            query: dict, body: dict, secure_private: bool = True) -> dict | None:
    """Dispatch only recognized routes. Authority transactions verify the member token."""
    parts = path.removeprefix("/").split("/")
    if parts[0] in ("dms", "invitations") or (
        parts[0] == "rooms" and parts[2:3] == ["invitations"]
    ):
        if secure_private is not True:
            raise CollaborationError("private_transport_unavailable")
        _require(not (query if method == "POST" else body))
        return _private(core, actor, method, parts, query, body)
    if parts[0] not in ("inbox", "room-notices", "task-reminders"):
        return None
    _require(not (query if method == "POST" else body))
    match method, parts:
        case "GET", ["inbox"]:
            _require(query.keys() <= {"after", "limit", "kinds", "unprocessed"})
            kinds = query.get("kinds", "message,mention")
            _require(isinstance(kinds, str))
            selected = set(kinds.split(","))
            _require(selected <= {"message", "mention", "dm", "room_left", "member_joined"})
            if secure_private is not True:
                selected.discard("dm")
                if not selected:
                    raise CollaborationError("private_transport_unavailable")
            unprocessed = _flag(query.get("unprocessed", False))
            _require(not unprocessed or "mention" in selected)
            events = core.inbox(actor, *_page(query), selected, unprocessed=unprocessed)
            return {"events": events}
        case "POST", ["inbox", "ack"]:
            _require(body.keys() == {"event_ids"} and isinstance(body["event_ids"], list))
            core.acknowledge_room_messages(actor, body["event_ids"])
            return {"event_ids": body["event_ids"]}
        case "POST", ["inbox", "wake-batch"]:
            fields = {"binding_epoch", "batch_number", "revision", "action"}
            _require(fields <= body.keys() <= fields | {"event_ids"})
            batch, revision = body["batch_number"], body["revision"]
            events = body.get("event_ids", [])
            _require(isinstance(events, list))
            core.wake_batch(
                actor, binding_epoch=body["binding_epoch"], batch_number=batch,
                revision=revision, action=body["action"], event_ids=events,
            )
            return {"batch_number": batch, "revision": revision}
        case "POST", ["inbox", event, action]:
            event_id = _number(event)
            if action == "wake-attempt":
                _require(body.keys() == {"binding_epoch", "attempt", "action"})
                _require(is_integer(body["binding_epoch"], 1, 2**63 - 1))
                core.wake_attempt(actor, event_id, body["binding_epoch"], body["action"], body["attempt"])
            elif action == "ack":
                _require(not body)
                core.acknowledge_event(actor, event_id)
            elif action == "complete":
                _require(not body)
                core.complete_event(actor, event_id)
            else:
                return None
            return {"event_id": event_id}
        case "GET", ["inbox", event, "completion"]:
            _require(not query)
            return core.mention_completion(actor, _number(event))
        case "GET", ["room-notices"]:
            _require(query.keys() <= {"after", "limit", "include_grants"})
            return core.room_notices(
                actor, *_page(query), include_grants=_flag(query.get("include_grants", False))
            )
        case "POST", ["room-notices", notice, "ack"]:
            _require(not body)
            return core.ack_room_notice(actor, _number(notice))
        case "GET", ["task-reminders"]:
            _require(query.keys() <= {"after", "limit"})
            return {"reminders": core.task_reminders(actor, *_page(query))}
        case "POST", ["task-reminders", reminder, "claim"]:
            _require(not body)
            return core.claim_task_reminder(actor, _number(reminder))
    return None
