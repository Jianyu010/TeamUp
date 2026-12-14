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
STATES = ("ready", "disabled", "no_driver", "restricted", "failing")


class WakeOutcomes:
    """The most recent wake attempt results for one session, held in memory."""

    def __init__(self) -> None:
        self._recent: deque[tuple[float, str]] = deque(maxlen=FAILURE_COUNT)

    def record(self, now: float, outcome: str) -> None:
        self._recent.append((now, outcome))

    def failing(self, now: float) -> bool:
        """True when the last three attempts all ended failed or unknown within 30 minutes."""
        recent = [
            outcome for at, outcome in self._recent if now - at <= FAILURE_WINDOW_SECONDS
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
) -> dict:
    """Combine one session's local observations into the heartbeat report.

    ``permission`` is the explicit wake permission (``{"rooms", "senders"}``) or
    None when the session follows the console default. States are checked in the
    order disabled, no_driver, restricted, failing so the report names the first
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
        "Reopen or resume this harness session so its TeamUp plugin reattaches; "
        "nothing is attached that TeamUp could wake."
    ),
    "restricted": (
        "Ask your owner to remove the sender restriction for the rooms you lead; "
        "TeamUp room notices cannot start a turn while only selected senders are admitted."
    ),
    "failing": (
        "The last 3 wake attempts failed. Check that the harness session is running "
        "and can accept input; the next successful wake clears this."
    ),
}


def wake_readiness(
    report: dict, *, wake_connected: bool, permission: dict | None
) -> dict:
    """Name the first reason the heartbeat ``report`` is not ``ready`` (mcp-client-v1.md#wake-readiness)."""
    state = report["state"]
    if not wake_connected:
        # Nothing can wake the session, whatever the report says: never `ready` with a blocker.
        state, blocker = "disabled", "wake_disconnected"
    elif state == "ready":
        blocker = None
    elif state == "disabled":
        blocker = "no_wake_grant" if permission is None else "no_permitted_rooms"
    else:
        blocker = state
    return {
        "state": state,
        "rooms": report["rooms"],
        "blocker": blocker,
        "action": None if blocker is None else BLOCKER_ACTIONS[blocker],
    }
