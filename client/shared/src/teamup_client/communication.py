"""Provider-independent, bound Client operations. See docs/modules/communication.md."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Literal, Protocol

# The evidence a read call declares. Silence is `none`: an adapter that declares
# nothing claims no ordering at all, so page position is never read as evidence.
Order = Literal["contract_newest_first", "timestamp", "none"]


@dataclass(frozen=True)
class TextMessage:
    conversation: str
    request_id: str
    text: str = field(repr=False)
    targets: tuple[str, ...] = ()


class MessageSender[Receipt](Protocol):
    async def send_message(self, message: TextMessage) -> Receipt: ...


@dataclass(frozen=True)
class Change[Id]:
    event_id: Id
    kind: Literal["message", "mention", "dm", "room_left", "member_joined"]
    conversation: str | None
    message_id: Id | None = None
    author: str | None = None
    text: str = field(default="", repr=False)
    system: bool = False
    recipient_membership_id: str | None = None
    # An integer number of microseconds, only where the provider guarantees a
    # timestamp. The shared core compares these integers and never parses or
    # compares the opaque provider reference.
    ordered_at: int | None = None
    sender_user: str | None = None
    sender_team: str | None = None
    thread: bool = False
    edited: bool = False


@dataclass(frozen=True)
class FoldEvidence:
    """Only adapter evidence authorizes public writes.

    single_workspace must be known before authorization. If learning it
    requires an API call, change the initial mode check before enabling it.
    """

    tenant: str
    user: str
    channel: str
    single_workspace: bool = False
    unique_order: bool = False
    full_history: bool = False
    editing_disabled: bool = False
    deletion_restricted: bool = False
    settle: float = 0

    @property
    def verified(self) -> bool:
        return bool(self.user and self.tenant and self.channel) and all(
            item is True
            for item in (
                self.single_workspace,
                self.unique_order,
                self.full_history,
                self.editing_disabled,
                self.deletion_restricted,
            )
        )


@dataclass(frozen=True)
class Page[Id, Cursor]:
    changes: tuple[Change[Id], ...]
    continuation: Cursor | None
    # The evidence this read call declares. It defaults to `none`, so every
    # existing constructor call keeps working and claims no ordering.
    order: Order = "none"


class ChangeReader[Id, Cursor](Protocol):
    async def read_changes(self, checkpoint: Cursor | None) -> Page[Id, Cursor]: ...


class Acknowledgments[Id](Protocol):
    async def acknowledge(self, event_ids: list[Id]) -> None: ...


class Signal(Enum):
    CONTACT = auto()
    CHANGED = auto()


class ChangeWatcher(Protocol):
    def watch_changes(self) -> AbstractAsyncContextManager[AsyncIterator[Signal]]: ...


class ProviderError(Exception):
    """A stable error code. Do not expose provider payloads or credentials."""

    channel: str | None = None
    missing_scope: str | None = None

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class HistoryRoom(MessageSender[str], ChangeReader[str, str], Protocol):
    """Bound conversation with newest-first pages and opaque page tokens."""

    @property
    def author_id(self) -> str: ...

    async def authorize(self) -> None: ...
