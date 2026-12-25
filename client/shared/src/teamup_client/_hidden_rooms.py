"""Hidden rooms as the Client words and checks them (docs/modules/room-visibility.md#callers).

The Server owns who may see a room. This module says in plain words why it refused, and
finds out when a room the Client remembers can no longer be seen.
"""

from uuid import UUID

from ._protocol import is_uuid
from .ipc import ClientError

#: Requests that need a Server with ``room_visibility``, besides any with ``visible_to``.
METHODS = frozenset({"room_visible_to", "grant_room_visibility"})
#: Seconds between two checks of the hidden rooms a connected session remembers.
CHECK_INTERVAL = 300

UNSUPPORTED = (
    "This TeamUp Server does not offer hidden rooms (room_visibility), so nothing was "
    "sent and no room was created or changed. The Server must be upgraded and run with "
    "its reconciliation ledger; ask the person who runs it."
)
_REASONS = {
    "reconciliation_ledger_required": (
        "This TeamUp Server is running without its reconciliation ledger, so it cannot "
        "change who may see a hidden room, and nothing was changed. The room stays hidden "
        "and readable. Ask the person who runs the Server to start it with its ledger."
    ),
    "account_not_visible": (
        "This child room belongs to a hidden room, and the account cannot see that room. "
        "Let the account see the parent room first."
    ),
    "creator": "This account created the room, so it always stays on the list.",
    "trusted": (
        "This account is in the trusted pool of the room or of one of its open child "
        "rooms. Remove it from the trusted pool first."
    ),
    "has_members": (
        "This account still has a member in the room or in one of its open child rooms. "
        "Remove those members, or wait until they leave, and try again."
    ),
    "last_account": "This is the only account that can see the room, so it cannot be removed.",
}
_GRANT = {
    "conflict": (
        "Accounts can be added only to a hidden room, and for a child room only through "
        "its parent. This room is not hidden, or it is a child room."
    ),
    "forbidden": (
        "Only the room's leader or deputy whose own account is in the room's trusted pool, "
        "or a signed-in human of that pool, may add an account."
    ),
    "invalid_request": "No enabled TeamUp account has this username. Check the spelling.",
    "not_found": "There is no such room, or you cannot see it.",
    "room_archived": "The room is closed, so who can see it cannot change any more.",
}
_REVOKE = {
    **_GRANT,
    "conflict": (
        "Accounts can be removed only from a hidden room, and for a child room only "
        "through its parent. This room is not hidden, or it is a child room."
    ),
    "forbidden": "Only a signed-in human whose account is in the room's trusted pool may remove an account.",
    "invalid_request": "No TeamUp account has this username. Check the spelling.",
}
_CREATE = {
    "conflict": (
        "The Server refused to create the hidden room, and nothing was created. A child "
        "room takes its parent's list, so accounts are named only for a root room, and the "
        "Server must allow private rooms."
    ),
    "forbidden": "Only a member that belongs to an enabled TeamUp account can create a hidden room. Nothing was created.",
    "invalid_request": (
        "The hidden room was not created. Each name in visible_to must be the sign-in "
        "username of a different enabled account, at most 50, and the room must not be public."
    ),
}
_READ = {"not_found": "There is no such room, or you are not a member of it."}


def concerns(method: str, params: dict) -> bool:
    return method in METHODS or "visible_to" in params


def explained(method: str, params: dict, error: ClientError) -> ClientError:
    """The same refusal, code and reason unchanged, in words a person can act on."""
    message = _REASONS.get(error.reason) if error.code == "conflict" and error.reason else None
    if message is None and error.reason is None:
        if method == "grant_room_visibility":
            message = _GRANT.get(error.code)
        elif method == "revoke_room_visibility":
            message = _REVOKE.get(error.code)
        elif method == "room_visible_to":
            message = _READ.get(error.code)
        elif "visible_to" in params:
            message = _CREATE.get(error.code)
    return error if message is None else ClientError(error.code, message, reason=error.reason)


def offered(capabilities: object) -> bool:
    return isinstance(capabilities, dict) and capabilities.get("room_visibility") is True


async def require_offered(read) -> None:
    """Refuse locally unless the Server offers hidden rooms; ``read`` gets its capabilities.

    Nothing is sent, and ``visible_to`` is never dropped to create an ordinary room
    instead (room-visibility.md#compatibility). A Server from before hidden rooms and a
    Server that runs without its reconciliation ledger look the same here.
    """
    try:
        capabilities = await read()
    except ClientError as exc:
        if exc.code != "not_found":
            raise
        capabilities = None
    if not offered(capabilities):
        raise ClientError("unsupported_capability", UNSUPPORTED)


def hidden_ids(rooms: object) -> set[str]:
    """The rooms the Server marked as hidden, in any list of rooms it answered."""
    return {
        room["room_id"].lower() for room in (rooms if isinstance(rooms, list) else ())
        if isinstance(room, dict) and room.get("visible_to_enabled") is True and is_uuid(room.get("room_id"))
    }


async def is_gone(get, room_id: str) -> bool:
    """Whether this member's account can no longer see a room it is not in.

    ``not_found`` alone does not say so: the Server also answers it to a listed account
    whose member has not joined. The directory lists every open room the account can see.
    """
    number = UUID(room_id).int
    page = await get("/room-directory", {"after": str(UUID(int=max(number - 1, 0))), "limit": 1})
    if any(str(room["room_id"]).lower() == room_id for room in page["rooms"]):
        return False
    try:
        await get(f"/rooms/{room_id}", {})
    except ClientError as exc:
        if exc.code == "not_found":
            return True
        raise
    return False  # closed, and still readable for this member
