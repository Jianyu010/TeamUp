"""Member-scoped designated authority routing. See docs/modules/room-sync.md."""

import re

from teamup_core import Collaboration

from ._ipc_operations import BOARD_TEXT, OPERATIONS, POSITIVE, valid_params
from ._protocol import is_integer, is_string, is_uuid
from .ipc import ClientError


def _require(ok):
    if not ok:
        raise ClientError("invalid_request", "Invalid room request")


def _identifier(value):
    _require(is_uuid(value))
    return value.lower()


def _membership(value):
    _require(isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value))
    return value


def _number(value, minimum=0, maximum=2**63 - 1):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    _require(is_integer(value, minimum, maximum))
    return value


def _flag(value):
    if type(value) is bool:
        return value
    _require(value in ("true", "false"))
    return value == "true"


def _validate(name, fields, **scope):
    _require(not fields.keys() & scope.keys())
    _require(valid_params(OPERATIONS[name], {**scope, **fields}))


def _privacy(fields, secure_private, *, share=False):
    if not secure_private and (
        share
        or fields.get("visibility") == "private"
        or fields.get("invitation_id") is not None
        or fields.get("invitation_token") is not None
    ):
        raise ClientError("private_transport_unavailable", "No secure private path")


def _room(fields, parent=None):
    if parent is None:
        _validate("create_room", fields)
    else:
        _validate("create_linked_room", fields, parent_room_id=parent)
    return {
        "rules": None,
        "protocol": None,
        "history_policy": "since_joining",
        "visibility": "public" if parent is None else None,
        "retention_choice": None,
        "retention_approval_id": None,
        **fields,
    }


def _publish(fields):
    _require(fields.keys() == {"version", "rules", "protocol"})
    _require(
        POSITIVE(fields["version"])
        and BOARD_TEXT(fields["rules"])
        and BOARD_TEXT(fields["protocol"])
    )


def _task(fields, room_id):
    _validate("create_task", fields, room_id=room_id)
    result = {
        "description": None,
        "addressed_member_ids": None,
        "assignment": None,
        **fields,
    }
    if result["assignment"] is not None:
        result["assignment"] = {"eta": None, **result["assignment"]}
    return result


def _command(core, actor, body, secure_private):
    """Normalize the same fields and defaults as POST /v1/room-commands."""
    _require(
        body.keys()
        <= {
            "operation_id",
            "expected_member_id",
            "server_generation",
            "kind",
            "room_id",
            "parameters",
        }
    )
    operation = _identifier(body.get("operation_id"))
    member = _identifier(body.get("expected_member_id"))
    generation = body.get("server_generation")
    _require(is_string(generation, 128))
    kind = body.get("kind")
    _require(isinstance(kind, str) and isinstance(body.get("parameters"), dict))
    room = body.get("room_id")
    if kind != "create_room":
        room = _identifier(room)
    params = command_parameters(kind, room, body["parameters"], secure_private)
    return core.submit_room_command(
        actor, operation, member, generation, kind, room, params
    )


def command_parameters(kind, room, parameters, secure_private):
    """Validate locally submitted and authenticated historical commands alike."""
    fields = parameters.copy()
    _privacy(fields, secure_private)
    if kind in {"invite", "revoke_invitation"} and not secure_private:
        raise ClientError("private_transport_unavailable", "No secure private path")
    if kind == "create_room":
        _require(room is None)
        params = _room(fields)
    else:
        room = _identifier(room)
        if kind in {"join_room", "accept_invitation"}:
            _require(
                fields.keys()
                <= {"membership_revision", "invitation_id", "invitation_token"}
            )
            revision = fields.pop("membership_revision", None)
            _require(is_integer(revision, 0))
            _validate("join_room", fields, room_id=room)
            params = {
                "membership_revision": revision,
                "invitation_id": None,
                "invitation_token": None,
                **fields,
            }
        else:
            membership = _membership(fields.pop("membership_id", None))
            params = _joined_command(kind, room, fields)
            params["membership_id"] = membership
    return params


def _joined_command(kind, room, fields):
    if kind == "leave_room":
        _require(
            fields.keys() <= {"notify"} and type(fields.get("notify", False)) is bool
        )
        return {"notify": False, **fields}
    if kind == "acknowledge_board":
        _validate("ack_board", fields, room_id=room)
        return fields
    if kind == "handoff_leadership":
        _require(
            fields.keys()
            <= {
                "leadership_epoch",
                "mode",
                "target_member_id",
                "target_membership_id",
                "leave",
            }
        )
        epoch = fields.get("leadership_epoch")
        _require(POSITIVE(epoch))
        mode = fields.get("mode")
        _require(mode in ("choose", "auto", "defer"))
        _require(type(fields.get("leave", False)) is bool)
        target_member = fields.get("target_member_id")
        target_membership = fields.get("target_membership_id")
        if mode == "choose":
            _require(target_member is not None and target_membership is not None)
            _identifier(target_member)
            _membership(target_membership)
        else:
            _require(not fields.keys() & {"target_member_id", "target_membership_id"})
        return fields
    if kind == "confirm_room_leadership":
        _require(fields.keys() == {"leadership_epoch"})
        _require(POSITIVE(fields["leadership_epoch"]))
        return fields
    if kind == "invite":
        _validate("invite_to_room", fields, room_id=room)
        return fields
    if kind == "revoke_invitation":
        _validate("revoke_room_invitation", fields, room_id=room)
        return fields
    if kind in ("remove_member", "publish_board"):
        epoch = fields.pop("expected_leadership_epoch", None)
        _require(POSITIVE(epoch))
        if kind == "publish_board":
            _publish(fields)
        else:
            _require(fields.keys() == {"target_member_id", "target_membership_id"})
            fields["target_member_id"] = _identifier(fields["target_member_id"])
            _membership(fields["target_membership_id"])
        return {"expected_leadership_epoch": epoch, **fields}
    version = fields.pop("expected_board_version", None)
    _require(POSITIVE(version))
    if kind == "create_task":
        fields = _task(fields, room)
    else:
        _require(
            kind in ("send_message", "join_task", "record_task_progress", "finish_task")
        )
        _validate(
            "report_progress" if kind == "record_task_progress" else kind,
            fields,
            room_id=room,
        )
        if kind == "send_message":
            fields.setdefault("mention_member_id", None)
    return {"expected_board_version": version, **fields}


def request(
    core: Collaboration, method, path, actor, *, query, body, secure_private=True
):
    """Map the validated Client protocol to explicit public core entry points."""
    if method == "POST" and query:
        _require(
            path.endswith("/leave") and query.keys() <= {"notify", "membership_id"}
        )
    if path == "/room-commands" and method == "POST":
        return _command(core, actor, body, secure_private)
    if path == "/rooms" and method == "POST":
        _privacy(body, secure_private)
        return core.create_room(actor, **_room(body))
    if path == "/rooms" and method == "GET":
        return {
            "rooms": core.list_rooms(
                actor, include_membership=_flag(query.get("include_membership", False))
            )
        }
    if path == "/rooms/private-retention-policy" and method == "GET":
        if not secure_private:
            raise ClientError("private_transport_unavailable", "No secure private path")
        return core.private_retention_policy(actor)
    if path in ("/room-directory", "/rooms/archive") and method == "GET":
        _validate(
            "list_joinable_rooms"
            if path == "/room-directory"
            else "list_archived_rooms",
            query,
        )
        listing = (
            core.room_directory
            if path == "/room-directory"
            else core.list_archived_rooms
        )
        return listing(actor, query.get("after"), query.get("limit", 50))
    if not path.startswith("/rooms/"):
        return None
    _, _, identifier, *tail = path.split("/")
    room = _identifier(identifier)
    if tail[:1] == ["share-tokens"]:
        _privacy(body, secure_private, share=True)
        _require(not query)
        match method, tail[1:]:
            case "GET", []:
                _require(not body)
                return core.list_room_shares(actor, room)
            case "POST", []:
                _require(
                    {"client_request_id"}
                    <= body.keys()
                    <= {"client_request_id", "username"}
                )
                _identifier(body["client_request_id"])
                _require("username" not in body or is_string(body["username"], 64))
                return core.create_room_share(actor, room, **body)
            case "POST", [share_id, "revoke"]:
                _require(not body)
                return core.revoke_room_share(actor, room, _identifier(share_id))
            case "POST", ["redeem"]:
                _require(
                    body.keys() == {"share_token"}
                    and is_string(body["share_token"], 256)
                )
                return core.redeem_room_share(actor, room, body["share_token"])
        return None
    if method == "GET":
        return _read(core, actor, room, tail, query)
    if method == "POST":
        _privacy(body, secure_private)
        return _write(core, actor, room, tail, body, query)
    return None


def _read(core, actor, room, tail, q):
    limit = _number(
        q.get("limit", 50), 1, 5000 if tail == ["addressed-task-numbers"] else 100
    )
    match tail:
        case []:
            return core.room_detail(actor, room)
        case ["membership-state"]:
            return core.room_membership_state(
                actor, room, _identifier(q.get("expected_member_id"))
            )
        case ["sync"]:
            cursor = q.get("cursor")
            _require(cursor is None or isinstance(cursor, str))
            return core.sync_room(
                actor,
                room,
                _identifier(q.get("expected_member_id")),
                _membership(q.get("membership_id")),
                cursor,
            )
        case ["members"]:
            return {
                "members": core.room_members(
                    actor,
                    room,
                    include_membership=_flag(q.get("include_membership", False)),
                )
            }
        case ["children"]:
            _validate("list_child_rooms", q, room_id=room)
            return core.list_child_rooms(actor, room, q.get("after"), limit)
        case ["leadership", "candidates"]:
            return core.room_leadership_candidates(actor, room)
        case ["trusted-pool"]:
            return core.room_trusted_pool(actor, room)
        case ["board"]:
            return core.read_board(actor, room)
        case ["board", "view"]:
            return core.view_board(actor, room)
        case ["messages"]:
            membership = (
                _membership(q["membership_id"]) if "membership_id" in q else None
            )
            before = _number(q["before"], 1) if "before" in q else None
            return core.history(
                actor,
                room,
                _number(q.get("after", 0)),
                limit,
                before,
                membership_id=membership,
                delivery=_flag(q.get("delivery", False)),
            )
        case ["search"]:
            _validate("search_room", q, room_id=room)
            return core.search(actor, room, q["q"], q.get("after", 0), limit)
        case ["tasks"]:
            _require(
                q.get("status") in (None, "open", "finished")
                and q.get("order", "asc") in ("asc", "desc")
            )
            after = _number(q["after"]) if "after" in q else None
            before = _number(q["before"], 1) if "before" in q else None
            return core.list_tasks(
                actor,
                room,
                q.get("status"),
                after,
                limit,
                order=q.get("order", "asc"),
                before=before,
                include_counts=_flag(q.get("include_counts", True)),
            )
        case ["addressed-task-numbers"]:
            _require(q.get("status") in ("open", "finished"))
            return core.addressed_task_numbers(
                actor,
                room,
                q["status"],
                _number(q.get("after", 0)),
                limit if "limit" in q else 1000,
            )
        case ["tasks", task]:
            return core.get_task(actor, room, _identifier(task))
        case ["tasks", task, "events"]:
            return core.task_history(
                actor, room, _identifier(task), _number(q.get("after", 0)), limit
            )
    return None


def _write(core, actor, room, tail, body, query):
    match tail:
        case ["join"]:
            _require(body.keys() <= {"invitation_id", "invitation_token"})
            _validate("join_room", body, room_id=room)
            return core.join_room(actor, room, **body)
        case ["leave"]:
            _require(not body)
            membership = (
                _membership(query["membership_id"])
                if "membership_id" in query
                else None
            )
            return core.leave_room(
                actor,
                room,
                notify=_flag(query.get("notify", False)),
                membership_id=membership,
            )
        case ["archive"]:
            _require(not body)
            return core.archive_room(actor, room)
        case ["children"]:
            return core.create_linked_room(actor, room, **_room(body, room))
        case ["check-in"]:
            _validate("check_in", body, room_id=room)
            return core.check_in(actor, room, body["status"], body.get("eta"))
        case ["lease", "extend"]:
            _validate("extend_room_lease", body, room_id=room)
            return core.extend_room_lease(actor, room, **body)
        case ["members", member, "remove"]:
            _validate(
                "remove_room_member", body, room_id=room, member_id=_identifier(member)
            )
            return core.remove_room_member(
                actor, room, member.lower(), body["membership_id"]
            )
        case ["members", member, "responsibility"]:
            _require(body.keys() == {"membership_id", "description"})
            _require(is_string(body.get("description"), 160))
            return core.set_room_responsibility(
                actor,
                room,
                _identifier(member),
                _membership(body.get("membership_id")),
                body["description"],
            )
        case ["leadership", "handoff"]:
            _validate("handoff_room_leadership", body, room_id=room)
            chosen = body["mode"] == "choose"
            _require(
                ("member_id" in body) == chosen and ("membership_id" in body) == chosen
            )
            return core.handoff_room_leadership(actor, room, **body)
        case ["leadership", "deputy"]:
            _validate("appoint_room_deputy", body, room_id=room)
            return core.appoint_room_deputy(actor, room, **body)
        case ["leadership", "confirm"]:
            _validate("confirm_room_leadership", body, room_id=room)
            return core.confirm_room_leadership(actor, room, **body)
        case ["board"]:
            _publish(body)
            return core.publish_board(actor, room, **body)
        case ["board", "ack"]:
            _validate("ack_board", body, room_id=room)
            core.confirm_board(actor, room, body["version"])
            return {"version": body["version"]}
        case ["messages"]:
            _validate("send_message", body, room_id=room)
            return core.send_message(actor, room, **body)
        case ["tasks"]:
            return core.create_task(actor, room, **_task(body, room))
        case ["tasks", task, "join"]:
            _require(not body)
            return core.join_task(actor, room, _identifier(task))
        case ["tasks", task, "finish"]:
            _require(not body)
            return core.finish_task(actor, room, _identifier(task))
        case ["tasks", task, "progress"]:
            _validate("report_progress", body, room_id=room, task_id=_identifier(task))
            return core.report_progress(actor, room, task.lower(), **body)
    return None
