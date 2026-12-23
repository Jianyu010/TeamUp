"""Process-local member heartbeat observations scoped by Collaboration."""

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
from threading import Lock
from time import monotonic_ns

from .collaboration import Collaboration

_NS_PER_MS = 1_000_000
_LEASE_NS = 45_000 * _NS_PER_MS


@dataclass(frozen=True)
class _Heartbeat:
    received_ns: int
    observed_at: str
    reachability: dict | None = None
    arrival: int = 0  # orders heartbeats inside one step of a coarse clock (16 ms on Windows)


@dataclass(frozen=True)
class _Lease:
    epoch: int
    latest: _Heartbeat
    start: _Heartbeat


class Presence:
    def __init__(self, collaboration: Collaboration):
        self._collaboration = collaboration
        self._leases: dict[str, _Lease] = {}
        self._lock = Lock()
        self._arrivals = count()

    def heartbeat(
        self, token: str, reachability: dict | None = None, *, member: dict | None = None
    ) -> dict:
        """Record a heartbeat; its optional reachability report expires with it.

        ``member`` is the result of ``record_leadership_heartbeat`` for this token, which
        already authorized the heartbeat. Without it the token is authorized here.
        """
        with self._lock:
            receipt = _Heartbeat(
                monotonic_ns(), _utc_now(), reachability, next(self._arrivals)
            )
        if member is None:
            member = self._collaboration.get_member(token, include_binding=True)
        member_id, epoch = member["member_id"], member["binding_epoch"]
        with self._lock:
            previous = self._leases.get(member_id)
            if previous is None or previous.epoch < epoch:
                self._leases[member_id] = _Lease(epoch, receipt, receipt)
            elif previous.epoch == epoch:
                latest = previous.latest
                gap_ns = receipt.received_ns - latest.received_ns
                if gap_ns > 0 or (gap_ns == 0 and receipt.arrival > latest.arrival):
                    start = previous.start if gap_ns < _LEASE_NS else receipt
                    self._leases[member_id] = _Lease(epoch, receipt, start)
        return {"observed_at": receipt.observed_at}

    def snapshot(self, token: str) -> dict:
        scope = self._collaboration.authorized_presence_bindings(token)
        with self._lock:
            now_ns = monotonic_ns()
            as_of = _utc_now()
            members = []
            for member_id, binding in sorted(scope.items()):
                lease = self._leases.get(member_id)
                online_since, online_for_ms, reachability = None, None, None
                if lease is None or lease.epoch != binding.epoch:
                    state, observed_at, age_ms = "unknown", None, None
                else:
                    age_ns = now_ns - lease.latest.received_ns
                    state = "online" if age_ns < _LEASE_NS else "offline"
                    age_ms = (age_ns + _NS_PER_MS - 1) // _NS_PER_MS
                    observed_at = lease.latest.observed_at
                    if state == "online":
                        online_since = lease.start.observed_at
                        online_for_ms = (now_ns - lease.start.received_ns) // _NS_PER_MS
                        reachability = (
                            _scoped(lease.latest.reachability, binding.rooms)
                            if binding.wake_connected else {"state": "disabled", "rooms": []}
                        )
                members.append(
                    {
                        "member_id": member_id,
                        "state": state,
                        "observed_at": observed_at,
                        "age_ms": age_ms,
                        "online_since": online_since,
                        "online_for_ms": online_for_ms,
                        "reachability": reachability,
                    }
                )
        return {"as_of": as_of, "members": members}


def _scoped(reachability: dict | None, shared_rooms: AbstractSet[str]) -> dict | None:
    """Limit a report's room list to rooms the requester shares with the member."""
    if reachability is None or reachability["rooms"] is None:
        return reachability
    shared = {room.lower() for room in shared_rooms}
    return {**reachability, "rooms": [room for room in reachability["rooms"] if room.lower() in shared]}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
