"""Canonical v1 operation rows. Authentication and command rules belong to callers."""

import base64
import json
import re
from uuid import UUID

PREFIX = "teamup-op v1 "
MAX_ARGS_DEPTH = 64
SLACK_TEXT_CHARS = 40_000
# Conservative decimal KB, including the request wrapper.
FEISHU_REQUEST_BYTES = 150_000
MAX_CHARS = min(SLACK_TEXT_CHARS, FEISHU_REQUEST_BYTES)  # The wire is ASCII.
KINDS = frozenset(
    {
        "create_room",
        "join_room",
        "leave_room",
        "remove_member",
        "publish_board",
        "acknowledge_board",
        "send_message",
        "create_task",
        "join_task",
        "record_task_progress",
        "finish_task",
        "handoff_leadership",
        "confirm_room_leadership",
        "invite",
        "accept_invitation",
        "revoke_invitation",
        "create_share",
        "redeem_share",
        "revoke_share",
    }
)
_FIELDS = {"op_id", "member_key", "kind", "args", "prev"}
_SECRET_FIELDS = {"token", "secret", "password", "credential"}


class EnvelopeError(ValueError):
    """A writer rejection. Never include arguments or the source row in this error."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def check_size(text: str, *, feishu_request_bytes: int | None = None) -> None:
    """Writers can also check the complete Feishu body once they add metadata."""
    if len(text) > MAX_CHARS or (
        feishu_request_bytes is not None and feishu_request_bytes > FEISHU_REQUEST_BYTES
    ):
        raise EnvelopeError("too_large")


def _uuid(value: object) -> bool:
    if type(value) is not str or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _key(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _within_depth(raw: bytes) -> bool:
    """Bound parser recursion before json.loads. It checks syntax afterwards."""
    depth = 0
    quoted = escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                quoted = False
        elif byte == ord('"'):
            quoted = True
        elif byte in b"[{":
            depth += 1
            if depth > MAX_ARGS_DEPTH + 1:  # Include the envelope object.
                return False
        elif byte in b"]}":
            depth -= 1
            if depth < 0:
                return False
    return True


def _json_value(root: dict) -> bool:
    pending: list[tuple[object, int]] = [(root, 1)]
    while pending:
        value, depth = pending.pop()
        if type(value) in (dict, list) and depth > MAX_ARGS_DEPTH:
            return False
        if type(value) is dict:
            for key, item in value.items():
                if type(key) is not str:
                    return False
                name = key.casefold()
                if name in _SECRET_FIELDS or name.endswith(("_token", "_secret")):
                    return False
                pending.append((item, depth + 1))
        elif type(value) is list:
            pending.extend((item, depth + 1) for item in value)
        elif type(value) is int:
            if abs(value) > 2**53:
                return False
        elif value is not None and type(value) not in (str, bool):
            return False
    return True


def _valid_args(kind: str, args: dict) -> bool:
    if not _json_value(args):
        return False
    if kind == "create_share":
        digest = args.get("token_hash")
        return (
            args.keys() <= {"token_hash", "restricted_account"}
            and type(digest) is str
            and re.fullmatch("[0-9a-f]{64}", digest) is not None
            and ("restricted_account" not in args or _key(args["restricted_account"]))
        )
    if kind == "redeem_share":
        return (
            args.keys() == {"share_id", "redeemer_account", "redeemer_member_key"}
            and _uuid(args["share_id"])
            and _key(args["redeemer_account"])
            and _key(args["redeemer_member_key"])
        )
    if kind == "revoke_share":
        return args.keys() == {"share_id"} and _uuid(args["share_id"])
    return True


def _serialize(operation: dict, *, payload: bool) -> bytes:
    try:
        if (
            type(operation) is not dict
            or operation.keys() != _FIELDS
            or not _uuid(operation["op_id"])
            or not _key(operation["member_key"])
            or type(operation["kind"]) is not str
            or operation["kind"] not in KINDS
            or (operation["prev"] is not None and not _uuid(operation["prev"]))
            or type(operation["args"]) is not dict
            or not _valid_args(operation["kind"], operation["args"])
        ):
            raise EnvelopeError("invalid_request")
        data = (
            [operation["kind"], operation["args"], operation["prev"]]
            if payload
            else operation
        )
        return json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    except (UnicodeError, RecursionError):
        raise EnvelopeError("invalid_request") from None


def canonical_payload(operation: dict) -> bytes:
    """Compare intent within the caller's (room, account, member_key, op_id) scope."""
    return _serialize(operation, payload=True)


def encode(operation: dict) -> str:
    raw = _serialize(operation, payload=False)
    text = PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    check_size(text)
    return text


def decode(text: str) -> dict | None:
    """Ignore non-operations and accept exactly one representation of each operation."""
    if type(text) is not str or len(text) > MAX_CHARS or not text.startswith(PREFIX):
        return None
    body = text[len(PREFIX) :]
    try:
        raw = base64.b64decode(
            body + "=" * (-len(body) % 4), altchars=b"-_", validate=True
        )
        if not _within_depth(raw):
            return None
        operation = json.loads(raw.decode("utf-8"))
        # This also rejects duplicate keys, padded or non-url-safe base64,
        # alternate escapes, redundant whitespace and unsorted object keys.
        if encode(operation) == text:
            return operation
    except (ValueError, RecursionError):
        pass
    return None
