"""Provider-independent, bound Client operations. See docs/modules/communication.md."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Literal, Protocol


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


@dataclass(frozen=True)
class Page[Id, Cursor]:
    changes: tuple[Change[Id], ...]
    continuation: Cursor | None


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

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class HistoryRoom(MessageSender[str], ChangeReader[str, str], Protocol):
    """Bound conversation with newest-first pages and opaque page tokens."""

    @property
    def author_id(self) -> str: ...

    async def authorize(self) -> None: ...
