"""Shared immutable value types and narrow protocols between Client binding and delivery."""

from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

DispatchKey = str | bytes


@dataclass(frozen=True, eq=False)
class Lease:
    """Where a live session can be reached. Secret tokens stay in memory only."""

    kind: str
    address: str
    token: str | None = field(default=None, repr=False)

    @property
    def dispatch_key(self) -> DispatchKey:
        # SQLite distinguishes these BLOB keys from every legacy Codex text key.
        return self.address if self.kind == "codex" else f"{self.kind}:{self.address}".encode()


@dataclass(frozen=True)
class ConfirmedBinding:
    session_id: str
    member_id: str
    token: str = field(repr=False)
    scope: str
    revision: int
    server_profile: str
    account_id: str
    binding_epoch: int = 1
    incarnation: str | None = None
    # Request context only. The live binding itself is still checked on every dispatch.
    chat_kind: str | None = field(default=None, compare=False)
    own_chat: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class WakeTarget:
    """Snapshot of a bound session's current delivery target."""

    identity: tuple[str, str]
    member_id: str | None
    member_token: str = field(repr=False)
    scope: str
    revision: int
    binding_epoch: int
    wake_connected: bool
    lease: Lease | None
    session_kind: str | None


@dataclass(frozen=True)
class DisplacedNotice:
    """One-shot notification payload for a session whose binding was broken remotely."""

    identity: tuple[str, str]
    scope: str
    member_id: str
    member_name: str
    displaced_by_harness: str | None
    displaced_by_session_key: str | None
    lease: Lease | None
    cooldown_remaining_seconds: int = 0


@dataclass(frozen=True)
class BindingTransition:
    """Published lifecycle event from BindingManager to DeliveryManager."""

    kind: str  # "hold" | "verified" | "released" | "displaced" | "wake_changed"
    member_id: str
    scope: str
    binding_epoch: int
    identity: tuple[str, str] | None = None
    previous_lease: Lease | None = None
    displaced: DisplacedNotice | None = None


TransitionListener = Callable[[BindingTransition], None]


class BindingView(Protocol):
    """Narrow read/verify protocol consumed by DeliveryManager without importing _bindings."""

    secure_private: bool

    @property
    def signed_in_console(self) -> bool: ...

    def wake_target(self, identity: tuple[str, str]) -> WakeTarget | None: ...

    def verify_session_member(
        self, identity: tuple[str, str]
    ) -> Awaitable[dict[str, Any]]: ...

    def require_session_binding(
        self, identity: tuple[str, str], revision: int | None = None
    ) -> None: ...

    def wake_allowed(self, identity: tuple[str, str], notice: dict[str, Any]) -> bool: ...

    def wake_policy_key(self, identity: tuple[str, str]) -> tuple: ...

    def grant_room_wake(self, identity: tuple[str, str], room_id: str, event_id: int) -> bool: ...

    def dm_allowed(self, identity: tuple[str, str], notice: dict[str, Any]) -> bool: ...

    def catch_up_permitted(
        self,
        identity: tuple[str, str],
        room_id: str,
        drivers: dict[str, Any],
    ) -> bool: ...

    def record_wake_outcome(self, identity: tuple[str, str], outcome: str) -> None: ...


class DeliverySession(Protocol):
    """Session identity and worker wakeup signals shared with the delivery runtime."""

    @property
    def owner_id(self) -> str | None: ...

    @property
    def identity(self) -> tuple[str, str]: ...

    @property
    def identity_ready(self) -> Event: ...

    @property
    def notices_changed(self) -> Event: ...

    @property
    def harness_changed(self) -> Event: ...
