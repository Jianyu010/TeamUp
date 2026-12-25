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
NOT_CREATED = (
    "This TeamUp Server does not offer hidden rooms now (room_visibility). It confirmed that "
    "your earlier request created no room. The Server must be upgraded and run with its "
    "reconciliation ledger; ask the person who runs it."
)
_REASONS = {
    "reconciliation_ledger_required": (
        "This TeamUp Server is running without its reconciliation ledger, so it cannot "
        "change who may see a hidden room, and nothing was changed. The room stays hidden "
        "and readable. Ask the person who runs the Server to start it with its ledger."
    ),
    "account_not_visible": (
        "The account cannot see this hidden room, so it cannot be invited or trusted here. "
        "Let the account see the room first. For a child room, that is done in its parent room."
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
        "This TeamUp Server does not allow private rooms, and a hidden room is a private "
        "room. Nothing was created. Ask the person who runs the Server."
    ),
    "forbidden": "Only a member that belongs to an enabled TeamUp account can create a hidden room. Nothing was created.",
    "invalid_request": (
        "The hidden room was not created. Each name in visible_to must be the sign-in "
        "username of a different enabled account, at most 50, and the room must not be public."
    ),
}
_CREATE_CHILD = {
    "conflict": (
        "The Server refused to create the child room, and nothing new was created. A child "
        "room takes its parent's list, so visible_to can only be empty here, and only under a "
        "hidden root room. The Server also refuses when client_request_id was already used "
        "for a different room, or when it does not allow private rooms."
    ),
    "forbidden": (
        "You cannot create a child room here, and nothing was created. Either this member "
        "belongs to no enabled TeamUp account, or a member of its account was removed from the "
        "hidden room. In that case a signed-in human of the room's trusted pool can let the "
        "account back in."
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
        elif "visible_to" in params and not _asks_for_an_archive(params):
            message = (_CREATE_CHILD if method == "create_linked_room" else _CREATE).get(error.code)
    return error if message is None else ClientError(error.code, message, reason=error.reason)


def _asks_for_an_archive(params: dict) -> bool:
    """An indefinite archive has refusals of its own, with the same codes."""
    return params.get("retention_approval_id") is not None or params.get("retention_choice") == "indefinite_archive"


def unsupported() -> ClientError:
    return ClientError("unsupported_capability", UNSUPPORTED)


def not_created() -> ClientError:
    """The Server refused a repeated creation: it has no receipt, so the first one failed too."""
    return ClientError("unsupported_capability", NOT_CREATED)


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
        raise unsupported()


def hidden_ids(rooms: object) -> set[str]:
    """The rooms the Server marked as hidden, in any list of rooms it answered."""
    return {
        room["room_id"].lower() for room in (rooms if isinstance(rooms, list) else ())
        if isinstance(room, dict) and room.get("visible_to_enabled") is True and is_uuid(room.get("room_id"))
    }


async def look_up(get, room_id: str) -> dict | None:
    """The Server's entry for a room this member is not in; None when it can see it no more.

    ``not_found`` alone does not say so: the Server also answers it to a listed account
    whose member has not joined. The directory lists every open room the account can see.
    """
    number = UUID(room_id).int
    page = await get("/room-directory", {"after": str(UUID(int=max(number - 1, 0))), "limit": 1})
    for room in page["rooms"]:
        if str(room["room_id"]).lower() == room_id:
            return room
    try:
        return await get(f"/rooms/{room_id}", {})  # closed, and still readable for this member
    except ClientError as exc:
        if exc.code == "not_found":
            return None
        raise
