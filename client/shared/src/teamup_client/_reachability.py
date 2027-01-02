"""Reachability report a binding sends with its presence heartbeat.

See docs/modules/member-liveness.md#reachability. The report describes whether
TeamUp can start a turn in the bound session: the local wake permission, the
attached harness driver and recent wake outcomes. It never carries content.
"""

from collections import deque
from collections.abc import Iterable

from ._protocol import is_uuid

FAILURE_WINDOW_SECONDS = 30 * 60
FAILURE_COUNT = 3
ROOM_LIMIT = 500
FAILED_OUTCOMES = frozenset(("failed", "unknown"))
STATES = ("ready", "disabled", "no_driver", "restricted", "held", "failing", "polling")
# The two states where the harness itself cannot receive a wake, so the Agent polls (#341).
POLLABLE = frozenset(("no_driver", "failing"))
POLL_INTERVAL_SECONDS = 60
POLL_FRESH_SECONDS = 2 * POLL_INTERVAL_SECONDS
POLL_INSTRUCTION = (
    "TeamUp cannot wake this session, so arm a periodic poll in your harness "
    "(a scheduled check, loop or timer). Every 60 seconds: call teamup_notifications, "
    "paging with after while a page is full; treat each mention and room notice as if it "
    "had woken you (TeamUp returns only notices from the rooms in wake_readiness.poll.rooms "
    "when that is a list); read recent room messages before acting; complete each mention by replying in its room with "
    "wake_event_id and client_message_id wake-<event_id>, or with complete_event_ids when "
    "no reply is needed. Every tenth poll, call teamup_binding_status: stop polling as soon "
    "as wake_readiness.poll is null, and adopt its rooms otherwise."
)


class WakeOutcomes:
    """The most recent wake attempt results for one session, held in memory."""

    def __init__(self) -> None:
        self._recent: deque[tuple[float, str]] = deque(maxlen=FAILURE_COUNT)

    def record(self, now: float, outcome: str) -> None:
        self._recent.append((now, outcome))

    def failing(self, now: float, *, sticky: bool = False) -> bool:
        """True when the last three attempts all ended failed or unknown within 30 minutes.

        With ``sticky`` (the Agent is polling) the window does not apply, so failure
        evidence never ages out while the poll fallback is in use; only a successful
        wake clears it (#341 review F2).
        """
        recent = [
            outcome
            for at, outcome in self._recent
            if sticky or now - at <= FAILURE_WINDOW_SECONDS
        ]
        return len(recent) == FAILURE_COUNT and all(
            outcome in FAILED_OUTCOMES for outcome in recent
        )


def _rooms(rooms: Iterable) -> list[str]:
    return sorted({room.lower() for room in rooms if is_uuid(room)})[:ROOM_LIMIT]


def reachability_report(
    *,
    permission: dict | None,
    default_enabled: bool,
    driver_attached: bool,
    failing: bool,
    held: bool = False,
) -> dict:
    """Combine one session's local observations into the heartbeat report.

    ``permission`` is the explicit wake permission (``{"rooms", "senders"}``) or
    None when the session follows the console default. States are checked in the
    order disabled, no_driver, restricted, held, failing so the report names the first
    reason a wake cannot start a turn.
    """
    if permission is None:
        rooms: list[str] | None = None if default_enabled else []
    else:
        rooms = _rooms(permission.get("rooms") or ())
    if rooms == []:
        return {"state": "disabled", "rooms": []}
    if not driver_attached:
        state = "no_driver"
    elif permission is not None and permission.get("senders"):
        state = "restricted"
    elif held:
        state = "held"
    elif failing:
        state = "failing"
    else:
        state = "ready"
    return {"state": state, "rooms": rooms}


_GRANT_ACTION = (
    "Ask your owner to grant wake for this session's rooms in the TeamUp console "
    "or with teamup-client wake --room ROOM_ID. teamup_connect_wake cannot grant it."
)
BLOCKER_ACTIONS = {
    "wake_disconnected": "Call teamup_connect_wake to turn wake back on for this binding.",
    "no_wake_grant": _GRANT_ACTION,
    "no_permitted_rooms": _GRANT_ACTION,
    "no_driver": (
        "No wake driver is attached. If MCP reports an unknown local binding, "
        "fix the launcher configuration first. Otherwise check driver support "
        "and reopen the session to reattach."
    ),
    "restricted": (
        "Ask your owner to remove the sender restriction for the rooms you lead; "
        "TeamUp room notices cannot start a turn while only selected senders are admitted."
    ),
    "deliveries_held": "Check wake_delivery and ask your owner to review the held chat in Workspace.",
    "failing": (
        "The last 3 wake attempts failed. Check that the harness session is running "
        "and can accept input; the next successful wake clears this."
    ),
}


def restricts_senders(permission: dict | None) -> bool:
    """Whether the owner admitted only selected senders: polling would read past that (#341 F1)."""
    return permission is not None and bool(permission.get("senders"))


def with_polling(report: dict, polling: bool) -> dict:
    """The heartbeat report while the Agent follows the poll instruction (member-liveness.md#client-report)."""
    if polling and report["state"] in POLLABLE:
        return {**report, "state": "polling"}
    return report


DSH_BLOCKER_ACTIONS = {
    "driver_unavailable": (
        "Reconnect the binding, then restart the Client."
    ),
    "driver_disabled": (
        "Set a state path in dsh_state, then restart the Client."
    ),
}


def dsh_driver_blocker(kind, driver_attached, dsh_state, *, unusable=None):
    """Name why a DSH session cannot be woken, or None when the driver is usable.

    ``unusable`` is why a DSH driver that exists cannot wake this session now:
    ``"state"`` (the selected state file is not usable at that moment) or
    ``"app"`` (the app refused the connection or does not know the chat). A
    driver whose state file is unusable counts as not attached. ``"app"``
    keeps the plain ``no_driver`` reason, which fits, because the state file
    is usable.
    """
    if kind != "dsh" or (driver_attached and unusable != "state"):
        return None
    return "driver_disabled" if dsh_state == "" else "driver_unavailable"


def wake_readiness(
    report: dict, *, wake_connected: bool, permission: dict | None, polling: bool = False
) -> dict:
    """Name the first reason the heartbeat ``report`` is not ``ready`` (mcp-client-v1.md#wake-readiness).

    ``report`` is the report before polling applies; ``polling`` says whether the Agent
    read its notifications recently enough to count as polling.
    """
    state = report["state"]
    if not wake_connected:
        # Nothing can wake the session, whatever the report says: never `ready` with a blocker.
        state, blocker = "disabled", "wake_disconnected"
    elif state == "ready":
        blocker = None
    elif state == "held":
        blocker = "deliveries_held"
    elif state == "disabled":
        blocker = "no_wake_grant" if permission is None else "no_permitted_rooms"
    else:
        blocker = state
    poll = (
        {
            "interval_seconds": POLL_INTERVAL_SECONDS,
            # The owner's room allowlist still applies to a polling Agent (#341 review F3).
            "rooms": report["rooms"],
            "instruction": POLL_INSTRUCTION,
        }
        if blocker in POLLABLE and not restricts_senders(permission)
        else None
    )
    if poll is not None and polling:
        state = "polling"
    return {
        "state": state,
        "rooms": report["rooms"],
        "blocker": blocker,
        "action": None if blocker is None else BLOCKER_ACTIONS[blocker],
        "poll": poll,
    }
