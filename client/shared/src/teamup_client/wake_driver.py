"""Public local boundary between the Client's Wake core and its adapters."""

import os
import stat
import sys
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Literal, NamedTuple, Protocol

from ._protocol import is_uuid

__all__ = [
    "HARNESS_KINDS",
    "BatchWakeDriver",
    "EditableBatchWakeDriver",
    "OneShotBatchWakeDriver",
    "QueueInspector",
    "StartupWakeDriver",
    "TrackedWakeDriver",
    "TurnInspector",
    "WakeDriver",
    "WakeObservation",
    "is_uuid",
    "owned_socket",
    "wake_input_digest",
]

HARNESS_KINDS = ("claude-code", "codex", "kimi", "antigravity", "dsh", "zcode")


class WakeDriver(Protocol):
    async def __call__(
        self, address: str, token: str | None, text: str, *,
        permitted: Callable[[], bool] | None = None,
    ) -> bool | None:
        """Return accepted, definitively failed, or unknown after submission."""
        ...


class StartupWakeDriver(WakeDriver, Protocol):
    """Only a refusal before any prompt reached the harness can return starting."""

    async def submit_with_startup(
        self, address: str, token: str | None, text: str, *, permitted: Callable[[], bool],
    ) -> bool | None | Literal["starting"]: ...


class OneShotBatchWakeDriver(WakeDriver, Protocol):
    """An opt-in, unobservable one-shot submission with an exact transport limit."""

    @property
    def one_shot_batch_available(self) -> bool: ...

    def batch_fits(self, address: str, text: str) -> bool: ...


class QueueInspector(Protocol):
    """Optional read-only capability. Partial reads never establish queue state."""

    async def inspect_queue(self, address: str) -> Literal["empty", "pending", "unknown"]: ...


class TurnInspector(Protocol):
    """Optional owner-release observation, separate from ordinary wake settlement."""

    async def inspect_turn(
        self, address: str, marker: str, submission_id: str | None,
    ) -> Literal["active", "ended", "interrupted", "not_found", "unknown"]: ...


class TrackedWakeDriver(WakeDriver, Protocol):
    """A queue driver correlates one TeamUp input by marker and submission ID."""

    delivery_mode: str

    async def submit_tracked(
        self, address: str, marker: str, text: str, *,
        permitted: Callable[[], bool] | None = None,
        fallback_text: str | None = None,
        begin_fallback_write: Callable[[], bool] | None = None,
    ) -> Mapping[str, str | None]:
        """Submit privately, or fence an untracked transport before sending its safe reference."""
        ...

    async def inspect_in_flight(
        self, address: str, marker: str, submission_id: str | None, *,
        retract: bool = False, control_digest: str | None = None,
    ) -> str: ...


class WakeObservation(NamedTuple):
    status: str
    digest: str | None = None
    submission_id: str | None = None
    digest_without_final_lf: str | None = None


class BatchWakeDriver(TrackedWakeDriver, Protocol):
    """A queue driver that can correlate the exact text of a batched input."""

    @property
    def batch_tracking_available(self) -> bool: ...

    async def submit_batch(
        self, address: str, marker: str, text: str, *, permitted: Callable[[], bool]
    ) -> Mapping[str, str | None]: ...

    async def inspect_batch(
        self, address: str, marker: str, submission_id: str | None, *, retract: bool = False
    ) -> WakeObservation: ...


class EditableBatchWakeDriver(BatchWakeDriver, Protocol):
    @property
    def batch_updates_available(self) -> bool: ...

    async def update_batch(
        self, address: str, marker: str, submission_id: str, text: str,
        *, permitted: Callable[[], bool],
    ) -> str: ...


def wake_input_digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def owned_socket(address: object) -> bool:
    """True when address is an absolute socket path owned by this OS user."""
    if sys.platform == "win32" or not isinstance(address, (str, Path)):
        return False
    try:
        path = Path(address)
        if not path.is_absolute():
            return False
        info = path.lstat()
    except (OSError, ValueError):
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
